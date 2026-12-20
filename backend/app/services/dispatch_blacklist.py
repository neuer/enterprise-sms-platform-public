"""下发前黑名单复核。只剔除尚未调用厂商的号码，并按计费条部分释放。"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, cast
from uuid import UUID

from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.runtime_resources import bind_connection_system_audit
from app.core.transaction_locks import lock_transaction_keys
from app.services.billing import calculate_quota_cost
from app.services.blacklist import BLACKLIST_HITS_SQL
from app.services.category import policy_for_category
from app.services.crypto import CryptoService
from app.services.outbox import OutboxEventSpec
from app.services.outbox_repository import enqueue_outbox
from app.services.usage_ledger.projection import (
    _change_projections,
    _lock_projection_keys,
    _ProjectionChange,
)
from app.settings import Settings

REASON = "BLACKLISTED_BEFORE_SEND"
_AUDIT_ACTOR = "dispatch-blacklist"
_AUDIT_ACTION = "dispatch_excluded"
_PRE_SEND = ("pending", "retrying", "submitting", "failover_pending")
_FROZEN = ("submitted", "uncertain")
_RELEASABLE = ("reserved", "committed")


class DispatchAction(StrEnum):
    SEND = "send"
    EMPTY = "empty"
    FROZEN = "frozen"
    STALE = "stale"


@dataclass(frozen=True, slots=True)
class DispatchDecision:
    """本次授权可以使用的号码。generation 为空表示类别豁免，不再比较策略代际。"""

    eligible_phones: tuple[str, ...]
    excluded_count: int
    generation: int | None
    action: DispatchAction


def notice_blacklist_flag(app_id: object, blacklist_check: object) -> bool:
    """没有应用时 notice 默认检查。类别矩阵仍由 category.py 决定。"""

    if app_id is None or blacklist_check is None:
        return True
    return bool(blacklist_check)


def blacklist_required(category: str, app_id: object, blacklist_check: object) -> bool:
    policy = policy_for_category(
        category,
        {category},
        notice_blacklist=notice_blacklist_flag(app_id, blacklist_check),
    )
    return policy.blacklist_required


class DispatchChunkRef(Protocol):
    @property
    def chunk_id(self) -> int: ...

    @property
    def phones(self) -> Sequence[str]: ...

    @property
    def sign_name(self) -> str: ...

    @property
    def content(self) -> str: ...


class _DispatchEngine(Protocol):
    def connect(self) -> AbstractAsyncContextManager[AsyncConnection]: ...

    def begin(self) -> AbstractAsyncContextManager[AsyncConnection]: ...


class DispatchChunkStore(Protocol):
    settings: Settings

    def _engine(self) -> _DispatchEngine: ...


async def phones_for_invoke(store: object, chunk: DispatchChunkRef) -> DispatchDecision:
    """令牌等待之后复核。代际变化时不把旧号码交给 gateway.send。"""

    method = getattr(store, "eligible_dispatch_phones", None)
    if method is None:
        phones = tuple(str(phone) for phone in chunk.phones)
        action = DispatchAction.SEND if phones else DispatchAction.EMPTY
        return DispatchDecision(phones, 0, None, action)
    last = DispatchDecision((), 0, None, DispatchAction.STALE)
    for _ in range(3):
        decision = await method(chunk)
        if not isinstance(decision, DispatchDecision):
            phones = tuple(str(phone) for phone in decision)
            action = DispatchAction.SEND if phones else DispatchAction.EMPTY
            return DispatchDecision(phones, 0, None, action)
        if decision.action is not DispatchAction.SEND or decision.generation is None:
            return decision
        if await _generation(store) == decision.generation:
            return decision
        last = decision
    return DispatchDecision((), last.excluded_count, last.generation, DispatchAction.STALE)


async def filter_chunk_phones(
    store: DispatchChunkStore,
    chunk: DispatchChunkRef,
) -> DispatchDecision:
    crypto = getattr(store, "crypto", None)
    if not isinstance(crypto, CryptoService):
        crypto = CryptoService.from_settings(store.settings)
    engine = store._engine()
    async with engine.begin() as connection:
        return await decide_dispatch(connection, crypto, chunk)


async def lock_blacklist_subjects(connection: AsyncConnection, digests: list[str]) -> None:
    """按摘要排序锁定号码主体。不在厂商 HTTP 期间持有。"""

    await lock_transaction_keys(
        connection,
        (item.strip() for item in digests if item and item.strip()),
        namespace=91,
        complete_set=True,
    )


async def bump_blacklist_generation(connection: AsyncConnection) -> int:
    value = await connection.scalar(text("SELECT bump_blacklist_policy_generation()"))
    if not isinstance(value, int) or isinstance(value, bool):
        raise RuntimeError("blacklist policy generation unavailable")
    return value


async def decide_dispatch(
    connection: AsyncConnection,
    crypto: CryptoService,
    chunk: DispatchChunkRef,
) -> DispatchDecision:
    """锁定分片。已提交或结果未知的分片不剔除、不退款、不再发送。"""

    header = await connection.execute(
        text(
            """
            SELECT c.status, c.batch_id, trim(b.batch_no) AS batch_no, b.category,
              b.app_id, b.usage_reservation_id, a.blacklist_check
            FROM sms_chunk c
            JOIN sms_batch b ON b.id=c.batch_id
            LEFT JOIN app a ON a.id=b.app_id
            WHERE c.id=:chunk_id
            FOR UPDATE OF c
            """
        ),
        {"chunk_id": chunk.chunk_id},
    )
    row = header.mappings().one_or_none()
    if row is None:
        raise RuntimeError("dispatch chunk unavailable")
    status = str(row["status"])
    if status in _FROZEN or status not in _PRE_SEND:
        return DispatchDecision((), 0, None, DispatchAction.FROZEN)
    pending = await _pending_messages(connection, int(row["batch_id"]), chunk.chunk_id)
    if not pending:
        await _lock_batch_for_exclusion(connection, int(row["batch_id"]))
        await _fail_unchunked(connection, chunk.chunk_id, status)
        await _settle_batch(connection, int(row["batch_id"]))
        return DispatchDecision((), 0, None, DispatchAction.EMPTY)
    loaded = [_Loaded(item, _decrypt(crypto, item)) for item in pending]
    if not blacklist_required(str(row["category"]), row["app_id"], row["blacklist_check"]):
        return DispatchDecision(
            tuple(item.phone for item in loaded),
            0,
            None,
            DispatchAction.SEND,
        )
    # 消息与加黑操作可能分属不同密钥版本。查询必须匹配与加锁相同的候选集，
    # 回补则继续使用原消息的摘要定位受理时的频控事实。
    candidates = [
        (item, {item.hmac, *crypto.hmac_candidates(item.phone).values()}) for item in loaded
    ]
    digests = list({digest for _, indexes in candidates for digest in indexes})
    await lock_blacklist_subjects(connection, digests)
    generation = await _read_generation(connection)
    hits = await connection.execute(text(BLACKLIST_HITS_SQL), {"digests": digests})
    blocked = {str(value).strip() for value in hits.scalars()}
    eligible: list[str] = []
    denied: list[_Loaded] = []
    for item, indexes in candidates:
        if indexes.isdisjoint(blocked):
            eligible.append(item.phone)
        else:
            denied.append(item)
    if not denied:
        return DispatchDecision(tuple(eligible), 0, generation, DispatchAction.SEND)
    batch_id = int(row["batch_id"])
    await _lock_batch_for_exclusion(connection, batch_id)
    removed = await _exclude_pending(connection, denied, batch_id, chunk.chunk_id, generation)
    excluded = len(removed)
    if excluded:
        segments = calculate_quota_cost(
            f"{chunk.sign_name}{chunk.content}", recipient_count=excluded
        )
        released = await _release_excluded(
            connection,
            reservation_id=row["usage_reservation_id"],
            phone_hmacs=removed,
            segments=segments,
        )
        await _audit_exclusion(connection, str(row["batch_no"]), excluded)
        await connection.execute(
            text(
                """
                UPDATE usage_chunk_allocation
                SET recipient_count=GREATEST(recipient_count-:count,0),
                  segment_count=GREATEST(segment_count-:segments,0)
                WHERE chunk_id=:chunk_id AND batch_id=:batch_id
                  AND reservation_id IS NOT DISTINCT FROM :reservation_id
                """
            ),
            {
                "chunk_id": chunk.chunk_id,
                "batch_id": batch_id,
                "reservation_id": row["usage_reservation_id"],
                "count": excluded,
                "segments": segments,
            },
        )
        if released and row["usage_reservation_id"] is not None:
            reservation_id = str(row["usage_reservation_id"])
            await enqueue_outbox(
                connection,
                OutboxEventSpec(
                    event_type="usage.projection",
                    aggregate_type="usage_reservation",
                    aggregate_id=reservation_id,
                    task_name="app.tasks.outbox.publish_usage_projection",
                    queue="realtime",
                    args=(reservation_id,),
                    dedup_key=(
                        f"usage.projection:{reservation_id}:{generation}:{int(chunk.chunk_id)}"
                    ),
                ),
            )
    if not eligible:
        await _fail_unchunked(connection, chunk.chunk_id, status)
    if excluded or not eligible:
        await _settle_batch(connection, batch_id)
    if not eligible:
        return DispatchDecision((), excluded, generation, DispatchAction.EMPTY)
    return DispatchDecision(tuple(eligible), excluded, generation, DispatchAction.SEND)


class _Loaded:
    def __init__(self, row: RowMapping, phone: str) -> None:
        self.message_id = int(row["id"])
        self.created_at = row["created_at"]
        self.hmac = str(row["phone_hmac"])
        self.phone = phone


def _decrypt(crypto: CryptoService, row: RowMapping) -> str:
    phone = crypto.decrypt_phone(
        bytes(row["phone_enc"]),
        int(row["key_version"]),
        str(row["phone_hmac"]),
    )
    if not isinstance(phone, str) or not phone:
        raise RuntimeError("dispatch phone unavailable")
    return phone


async def _pending_messages(
    connection: AsyncConnection, batch_id: int, chunk_id: int
) -> list[RowMapping]:
    """按分片所属批次取数，锁住待下发记录直到该次复核事务结束。"""

    result = await connection.execute(
        text(
            """
            SELECT m.id, m.created_at, m.phone_enc, trim(m.phone_hmac) AS phone_hmac,
              m.key_version
            FROM sms_message m
            WHERE m.batch_id=:batch_id AND m.chunk_id=:chunk_id AND m.status='pending'
            ORDER BY m.id, m.created_at
            FOR NO KEY UPDATE OF m
            """
        ),
        {"batch_id": batch_id, "chunk_id": chunk_id},
    )
    return list(result.mappings())


async def _read_generation(connection: AsyncConnection) -> int:
    value = await connection.scalar(
        text("SELECT generation FROM blacklist_policy_generation WHERE id=1")
    )
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise RuntimeError("blacklist policy generation unavailable")
    return value


async def _generation(store: object) -> int:
    engine = cast(DispatchChunkStore, store)._engine()
    async with engine.connect() as connection:
        return await _read_generation(connection)


async def _lock_batch_for_exclusion(connection: AsyncConnection, batch_id: int) -> None:
    """只在需要改动时串行化同一批次，等到前一个分片提交后再做汇总。"""

    await connection.execute(
        text("SELECT id FROM sms_batch WHERE id=:id FOR NO KEY UPDATE"), {"id": batch_id}
    )


async def _exclude_pending(
    connection: AsyncConnection,
    items: Sequence[_Loaded],
    batch_id: int,
    chunk_id: int,
    generation: int,
) -> list[str]:
    """按消息完整主键批量落剔除事实，只回补首次成功更新的本批号码。"""

    updated = await connection.execute(
        text(
            """
            WITH inserted AS (
              INSERT INTO sms_dispatch_exclusion(
                message_id, message_created_at, batch_id, reason, decision_generation
              )
              SELECT ref.id,ref.created_at,:batch_id,:reason,:generation
              FROM unnest(CAST(:ids AS bigint[]),CAST(:times AS timestamptz[]))
                AS ref(id,created_at)
              ON CONFLICT DO NOTHING
              RETURNING message_id,message_created_at
            )
            UPDATE sms_message m SET status='other'
            FROM inserted i
            WHERE m.batch_id=:batch_id AND m.chunk_id=:chunk_id AND m.status='pending'
              AND m.id=i.message_id AND m.created_at=i.message_created_at
            RETURNING trim(m.phone_hmac)
            """
        ),
        {
            "ids": [item.message_id for item in items],
            "times": [item.created_at for item in items],
            "batch_id": batch_id,
            "chunk_id": chunk_id,
            "reason": REASON,
            "generation": generation,
        },
    )
    return [str(digest) for digest in updated.scalars()]


async def _release_excluded(
    connection: AsyncConnection,
    *,
    reservation_id: object,
    phone_hmacs: list[str],
    segments: int,
) -> bool:
    """每个分片只锁一次预留，按新增剔除的总计费条及原号码摘要部分回补。"""

    if reservation_id is None or segments < 1 or not phone_hmacs:
        return False
    reservation = UUID(str(reservation_id))
    state = await connection.scalar(
        text("SELECT state FROM usage_reservation WHERE id=:id FOR UPDATE"),
        {"id": reservation},
    )
    if state not in _RELEASABLE:
        return False
    changes: list[_ProjectionChange] = []
    quota = await connection.execute(
        text(
            """
            WITH before_update AS MATERIALIZED (
              SELECT dimension_kind, LEAST(amount, CAST(:segments AS integer)) AS applied
              FROM usage_quota_entry
              WHERE reservation_id=:reservation_id AND amount>0
              FOR UPDATE
            )
            UPDATE usage_quota_entry e SET amount=e.amount-b.applied
            FROM before_update b
            WHERE e.reservation_id=:reservation_id AND e.dimension_kind=b.dimension_kind
            RETURNING e.projection_key,e.usage_date,e.expires_at,b.applied
            """
        ),
        {"reservation_id": reservation, "segments": segments},
    )
    for entry in quota.mappings():
        changes.append(
            _ProjectionChange(
                dimension_key=str(entry["projection_key"]),
                kind="quota",
                usage_date=entry["usage_date"],
                window_key=entry["usage_date"].strftime("%Y%m%d"),
                delta=-int(entry["applied"]),
                expires_at=entry["expires_at"],
                reset_on_window_change=False,
            )
        )
    frequency = await connection.execute(
        text(
            """
            UPDATE usage_frequency_entry e
            SET counted=false
            FROM usage_frequency_alias a
            WHERE e.reservation_id=:reservation_id AND e.counted
              AND a.subject_id=e.subject_id AND a.phone_hmac=ANY(CAST(:digests AS char(64)[]))
            RETURNING e.projection_key, e.usage_date, e.window_key, e.expires_at
            """
        ),
        {"reservation_id": reservation, "digests": phone_hmacs},
    )
    for entry in frequency.mappings():
        changes.append(
            _ProjectionChange(
                dimension_key=str(entry["projection_key"]),
                kind="frequency",
                usage_date=entry["usage_date"],
                window_key=str(entry["window_key"]),
                delta=-1,
                expires_at=entry["expires_at"],
                reset_on_window_change=False,
            )
        )
    merged = _unique_changes(changes)
    if not merged:
        return False
    await _lock_projection_keys(
        connection,
        [change.dimension_key for change in merged if change.kind == "frequency"],
        namespace=43,
        complete_set=True,
    )
    await _lock_projection_keys(
        connection,
        [change.dimension_key for change in merged if change.kind == "quota"],
        namespace=47,
    )
    await _change_projections(connection, merged)
    return True


def _unique_changes(changes: list[_ProjectionChange]) -> list[_ProjectionChange]:
    merged: dict[str, _ProjectionChange] = {}
    for change in changes:
        current = merged.get(change.dimension_key)
        if current is None:
            merged[change.dimension_key] = change
            continue
        merged[change.dimension_key] = _ProjectionChange(
            dimension_key=current.dimension_key,
            kind=current.kind,
            usage_date=current.usage_date,
            window_key=current.window_key,
            delta=current.delta + change.delta,
            expires_at=current.expires_at,
            reset_on_window_change=False,
        )
    return list(merged.values())


async def _audit_exclusion(connection: AsyncConnection, batch_no: str, count: int) -> None:
    await bind_connection_system_audit(
        connection,
        actor_name=_AUDIT_ACTOR,
        action=_AUDIT_ACTION,
    )
    await connection.execute(
        text(
            """
            INSERT INTO audit_log(
              actor, actor_subject_kind, role, action, object_type, object_id, after_val
            ) VALUES (
              :actor, 'system', 'system', :action, 'batch',
              CAST(:batch_no AS varchar),
              jsonb_build_object(
                'count', CAST(:count AS integer),
                'reason', CAST(:reason AS text),
                'batch_no', CAST(:batch_no AS varchar)
              )
            )
            """
        ),
        {
            "actor": _AUDIT_ACTOR,
            "action": _AUDIT_ACTION,
            "batch_no": batch_no,
            "count": count,
            "reason": REASON,
        },
    )


async def _fail_unchunked(connection: AsyncConnection, chunk_id: int, status: str) -> None:
    if status == "submitting":
        return
    await connection.execute(
        text(
            """
            UPDATE sms_chunk
            SET status='failed', vendor_msg=:reason, submitting_since=NULL,
              retry_not_before=NULL
            WHERE id=:id AND status=:status
            """
        ),
        {"id": chunk_id, "status": status, "reason": REASON},
    )


async def _settle_batch(connection: AsyncConnection, batch_id: int) -> None:
    updated = await connection.execute(
        text(
            """
            UPDATE sms_batch b SET
              delivered=s.delivered, failed=s.failed, unknown_cnt=s.unknown_cnt,
              active_message_count=s.active,
              active_message_count_token=gen_random_uuid(),
              status=CASE
                WHEN b.status='completed_unknown' THEN 'completed_unknown'
                WHEN s.message_count=0 THEN b.status
                WHEN s.active=0 AND b.status IN ('queued','sending') THEN 'completed'
                ELSE b.status
              END,
              updated_at=now()
            FROM (
              SELECT count(*) message_count,
                count(*) FILTER (WHERE status='delivered') delivered,
                count(*) FILTER (WHERE status='failed') failed,
                count(*) FILTER (WHERE status='unknown') unknown_cnt,
                count(*) FILTER (WHERE status IN ('pending','sent')) active
              FROM sms_message WHERE batch_id=:batch_id
            ) s
            WHERE b.id=:batch_id
            RETURNING b.status
            """
        ),
        {"batch_id": batch_id},
    )
    if str(updated.scalar_one()) != "completed":
        return
    from app.services.callback_batch_event import enqueue_batch_finished
    from app.services.send_inflight import request_inflight_release_for_batch

    await enqueue_batch_finished(connection, batch_id)
    await request_inflight_release_for_batch(
        connection,
        batch_id=batch_id,
        reason="batch-completed",
    )
