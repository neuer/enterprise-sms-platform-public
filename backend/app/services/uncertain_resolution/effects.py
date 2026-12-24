"""uncertain 双人处置的重发上下文锁定、子批次来源绑定与未受理净释放结算。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING

from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.apikey import (
    APP_SEND_POLICY_COLUMNS,
    ApiAppContext,
    app_context_from_send_policy,
    load_app_send_policy,
)
from app.core.auth.accounts import UncertainEffectPrincipal
from app.notify.source import is_bridged
from app.services.category import SEND_CATEGORIES, is_retired_send
from app.services.usage_subject import (
    UncertainResendContext,
    UsageSubject,
    load_system_uncertain_resend_app,
    require_source_dept,
)

if TYPE_CHECKING:
    from app.services.uncertain_resolution import UncertainResolution

APPROVED_EFFECT_STATES = frozenset(
    {
        "approved",
        "effect_pending",
        "applying",
        "retryable_effect_error",
    }
)


def _conflict(message: str = "") -> RuntimeError:
    from app.services.uncertain_resolution import UncertainResolutionConflict

    return UncertainResolutionConflict(message) if message else UncertainResolutionConflict()


def _not_found() -> LookupError:
    from app.services.uncertain_resolution import UncertainResolutionNotFound

    return UncertainResolutionNotFound()


def _to_row(row: RowMapping | Mapping[str, object]) -> UncertainResolution:
    from app.services.uncertain_resolution import _row

    return _row(row)


def _principal_of(current: UncertainResolution) -> UncertainEffectPrincipal:
    from app.services.uncertain_resolution import _effect_principal

    return _effect_principal(current)


async def _load_resend_context(
    connection: AsyncConnection,
    current: UncertainResolution,
) -> tuple[UncertainResendContext, ApiAppContext]:
    """锁定已批准 resolution 后构造不可伪造的内部重发上下文。"""
    import app.services.uncertain_resolution as _entry

    await _entry._require_active_dual_control(connection, current)
    confirmer_id = current.confirmer_account_id
    if confirmer_id is None:
        raise _conflict("重发缺少确认人")
    source_dept = _resolution_source_dept(current)
    source_channel = str(current.source_channel or "")
    source_category = str(current.source_category or "")
    source_app_id: int | None
    if source_category not in SEND_CATEGORIES:
        raise _conflict("源类别无法恢复")
    if source_channel == "api":
        loaded = await _load_source_api_app(
            connection,
            current.source_app_id,
            source_category,
        )
        app_ctx = ApiAppContext(
            loaded.app_id,
            loaded.name,
            source_dept,
            loaded.allowed_categories,
            # 源请求签名已固化；空签名不得被后来新增的默认签名覆盖。
            None,
            loaded.daily_quota,
            loaded.blacklist_check,
            loaded.freq_override,
            loaded.rate_limit_per_min,
            loaded.allowed_ips,
            loaded.recipient_limit_per_min,
            loaded.segment_limit_per_min,
            loaded.max_in_flight_chunks,
            loaded.ip_allowlist_exempt_until,
            loaded.unlimited_quota_exempt_until,
        )
        usage = UsageSubject(
            kind="api_app",
            app_id=app_ctx.app_id,
            dept=source_dept,
            category=source_category,
            resolution_id=current.id,
            effect_generation=current.effect_generation,
        )
        source_app_id = app_ctx.app_id
    elif source_channel == "web":
        try:
            system_app = await load_system_uncertain_resend_app(connection)
        except LookupError as exc:
            raise _conflict("system usage subject unavailable") from exc
        if source_category not in system_app.allowed_categories:
            raise _conflict("源应用类别权限已收回")
        app_ctx = ApiAppContext(
            system_app.app_id,
            system_app.name,
            source_dept,
            system_app.allowed_categories,
            daily_quota=system_app.daily_quota,
            blacklist_check=system_app.blacklist_check,
            rate_limit_per_min=system_app.rate_limit_per_min,
            max_in_flight_chunks=system_app.max_in_flight_chunks,
        )
        usage = UsageSubject(
            kind="system_effect",
            app_id=system_app.app_id,
            dept=source_dept,
            category=source_category,
            resolution_id=current.id,
            effect_generation=current.effect_generation,
        )
        source_app_id = current.source_app_id
    else:
        raise _conflict("源渠道无法恢复")
    return (
        UncertainResendContext(
            resolution_id=current.id,
            effect_generation=current.effect_generation,
            proposer_account_id=current.proposer_account_id,
            confirmer_account_id=int(confirmer_id),
            source_batch_id=current.batch_id,
            source_chunk_id=current.chunk_id,
            source_channel=source_channel,
            source_app_id=source_app_id,
            source_dept=source_dept,
            source_category=source_category,
            usage_subject=usage,
        ),
        app_ctx,
    )


async def _load_source_api_app(
    connection: AsyncConnection,
    app_id: int | None,
    category: str,
) -> ApiAppContext:
    if app_id is None or app_id < 1:
        raise _conflict("源应用不可用")
    row = (
        (
            await connection.execute(
                text(
                    f"""
                SELECT {APP_SEND_POLICY_COLUMNS}, status
                FROM app
                WHERE id=:id AND usage_subject_kind='api_app'
                """
                ),
                {"id": int(app_id)},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None or int(row["status"]) != 1:
        raise _conflict("源应用不可用")
    try:
        policy = load_app_send_policy(dict(row))
    except (KeyError, TypeError, ValueError) as exc:
        raise _conflict("源应用发送策略不可用") from exc
    context = app_context_from_send_policy(policy)
    if category and category not in context.allowed_categories:
        raise _conflict("源应用类别权限已收回")
    return context


def _resolution_source_dept(current: UncertainResolution) -> str:
    try:
        return require_source_dept(current.source_dept)
    except ValueError as exc:
        raise _conflict(str(exc)) from exc


async def _require_active_dual_control(
    connection: AsyncConnection,
    current: UncertainResolution,
) -> None:
    if current.confirmer_account_id is None:
        raise _conflict("重发缺少确认人")
    rows = (
        await connection.execute(
            text(
                """
                SELECT id,status,role
                FROM user_account
                WHERE id IN (:proposer, :confirmer)
                """
            ),
            {
                "proposer": current.proposer_account_id,
                "confirmer": current.confirmer_account_id,
            },
        )
    ).mappings()
    by_id = {int(row["id"]): row for row in rows}
    for account_id in (current.proposer_account_id, current.confirmer_account_id):
        row = by_id.get(int(account_id))
        if row is None or int(row["status"]) != 1 or str(row["role"]) != "admin":
            raise _conflict("确认人或提案人已失效")


async def _lock_resolution_source(connection: AsyncConnection, resolution_id: int) -> None:
    """所有多表处置路径与报告统一为 chunk→batch→resolution，禁止反向等待。"""
    identity = (
        (
            await connection.execute(
                text("SELECT chunk_id,batch_id FROM sms_uncertain_resolution WHERE id=:id"),
                {"id": resolution_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if identity is None:
        raise _not_found()
    for table, key in (("sms_chunk", "chunk_id"), ("sms_batch", "batch_id")):
        await connection.execute(
            text(f"SELECT id FROM {table} WHERE id=:id FOR UPDATE"),
            {"id": identity[key]},
        )
    await connection.execute(
        text("SELECT id FROM sms_uncertain_resolution WHERE id=:id FOR UPDATE"),
        {"id": resolution_id},
    )
    current = (
        (
            await connection.execute(
                text("SELECT chunk_id,batch_id FROM sms_uncertain_resolution WHERE id=:id"),
                {"id": resolution_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if current is None or dict(current) != dict(identity):
        raise _conflict("重发源上下文已变化")


async def lock_uncertain_resend(
    connection: AsyncConnection,
    principal: UncertainEffectPrincipal,
) -> tuple[UncertainResolution, UncertainResendContext, ApiAppContext]:
    """在创建/恢复事务锁定批准事实及源分片，校验完整来源与当前执行者。"""

    await _lock_resolution_source(connection, principal.resolution_id)
    row = (
        (
            await connection.execute(
                text("""
        SELECT r.*, c.status AS chunk_status, c.batch_id AS chunk_batch_id,
          b.app_id AS actual_app_id, b.dept AS actual_dept,
          b.channel AS actual_channel, b.category AS actual_category, b.is_test
        FROM sms_uncertain_resolution r
        JOIN sms_chunk c ON c.id=r.chunk_id
        JOIN sms_batch b ON b.id=r.batch_id
        WHERE r.id=:id
    """),
                {"id": principal.resolution_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise _conflict("处置单不存在")
    current = _to_row(row)
    if await is_bridged(connection, current.batch_id):
        raise _conflict("该来源仅允许核实结果")
    if current.effect_generation != principal.effect_generation:
        raise _conflict("处置 generation 已变化")
    if (
        current.state not in APPROVED_EFFECT_STATES
        or current.action != "resend_new_batch"
        or current.proposer_account_id != principal.proposer_account_id
        or current.confirmer_account_id != principal.confirmer_account_id
        or current.proposer_account_id == current.confirmer_account_id
        or current.source_dept != principal.dept
        or row["chunk_status"] != "unknown_terminal"
        or int(row["chunk_batch_id"]) != current.batch_id
        or row["actual_app_id"] != current.source_app_id
        or row["actual_dept"] != current.source_dept
        or row["actual_channel"] != current.source_channel
        or row["actual_category"] != current.source_category
        or is_retired_send(str(row["actual_category"]), bool(row["is_test"]))
    ):
        raise _conflict("重发源上下文或批准事实已变化")
    context, app_ctx = await _load_resend_context(connection, current)
    return current, context, app_ctx


async def load_child_relation(
    connection: AsyncConnection,
    resolution_id: int,
) -> RowMapping | None:
    """读取已记录的 uncertain 重发子批次及关联批次上下文。"""

    return (
        (
            await connection.execute(
                text("""
        SELECT c.*, b.app_id,b.dept,b.category,b.channel,b.creator
        FROM sms_uncertain_child c JOIN sms_batch b ON b.id=c.child_batch_id
        WHERE c.resolution_id=:id
    """),
                {"id": resolution_id},
            )
        )
        .mappings()
        .one_or_none()
    )


_child_relation = load_child_relation


def verify_child_context(
    row: RowMapping,
    current: UncertainResolution,
    context: UncertainResendContext,
) -> None:
    """校验已关联子批次的代际、应用、部门、渠道、类别与创建主体一致性。"""

    if int(row["generation"]) != current.effect_generation:
        raise _conflict("处置 generation 已变化")
    if (
        row["app_id"] != context.usage_subject.app_id
        or row["dept"] != current.source_dept
        or row["channel"] != current.source_channel
        or row["category"] != current.source_category
        or row["creator"] != _principal_of(current).actor_name
        or (current.child_batch_id is not None and current.child_batch_id != row["child_batch_id"])
    ):
        raise _conflict("重发子批次来源冲突")


_check_child_context = verify_child_context


async def bind_uncertain_child(
    connection: AsyncConnection,
    current: UncertainResolution,
    child_id: int,
    *,
    recovered: bool,
) -> None:
    """必须与 batch/Outbox 或已证明的历史来源同事务写关系，并核对冲突胜者。"""

    await connection.execute(
        text("""
        INSERT INTO sms_uncertain_child
          (resolution_id,child_batch_id,generation,recovered,provenance_verified)
        VALUES (:id,:child_id,:generation,:recovered,true)
        ON CONFLICT (resolution_id) DO NOTHING
    """),
        {
            "id": current.id,
            "child_id": child_id,
            "generation": current.effect_generation,
            "recovered": recovered,
        },
    )
    winner = await load_child_relation(connection, current.id)
    if (
        winner is None
        or int(winner["child_batch_id"]) != child_id
        or int(winner["generation"]) != current.effect_generation
    ):
        raise _conflict("处置 generation 或 child 已变化")
    await connection.execute(
        text("""
        UPDATE sms_uncertain_child SET provenance_verified=true
        WHERE resolution_id=:id AND child_batch_id=:child_id AND generation=:generation
    """),
        {"id": current.id, "child_id": child_id, "generation": current.effect_generation},
    )
    bound = await connection.execute(
        text("""
        UPDATE sms_uncertain_resolution SET child_batch_id=:child_id
        WHERE id=:id AND effect_generation=:generation
          AND state=ANY(:states) AND (child_batch_id IS NULL OR child_batch_id=:child_id)
        RETURNING id
    """),
        {
            "id": current.id,
            "child_id": child_id,
            "generation": current.effect_generation,
            "states": list(APPROVED_EFFECT_STATES),
        },
    )
    if bound.scalar_one_or_none() is None:
        raise _conflict("处置 generation 或 child 已变化")


async def _legacy_resend_candidates(
    connection: AsyncConnection,
    current: UncertainResolution,
) -> Sequence[RowMapping]:
    """旧命名空间/旧指针只用于发现待核验候选，绝不作为内部创建的证明。"""

    return (
        (
            await connection.execute(
                text("""
        SELECT b.id AS child_batch_id,b.app_id,b.dept,b.category,b.channel,b.creator,
          i.biz_id, COALESCE(c.generation,:generation) AS generation,
          EXISTS (SELECT 1 FROM uncertain_resend_creation_evidence a
            WHERE a.object_id=trim(b.batch_no) AND a.actor=:actor) AS system_audit
        FROM sms_batch b
        LEFT JOIN idempotency_record i ON i.batch_id=b.id
        LEFT JOIN sms_uncertain_child c ON c.child_batch_id=b.id
        WHERE (i.scope_kind='uncertain-resend' AND i.scope_id=:scope_id)
           OR c.resolution_id=:id OR b.id=CAST(:child_id AS bigint)
    """),
                {
                    "id": current.id,
                    "scope_id": str(current.id),
                    "generation": current.effect_generation,
                    "child_id": current.child_batch_id,
                    "actor": _principal_of(current).actor_name,
                },
            )
        )
        .mappings()
        .all()
    )


def _is_retryable_effect_error(
    exc: BaseException,
    conflict_type: type[BaseException] | None = None,
) -> bool:
    if conflict_type is None:
        from app.services.uncertain_resolution import UncertainResolutionConflict

        conflict_cls: type[BaseException] = UncertainResolutionConflict
    else:
        conflict_cls = conflict_type
    if isinstance(exc, conflict_cls):
        return False
    from app.services.pipeline import AllFiltered, SensitiveWord
    from app.services.usage_ledger import UsageReservationConflict

    return not isinstance(
        exc,
        (
            AllFiltered,
            SensitiveWord,
            UsageReservationConflict,
            ValueError,
            LookupError,
        ),
    )


def _manual_effect_error(
    exc: BaseException,
    source_changed_predicate: Callable[[BaseException], bool] | None = None,
) -> str:
    if source_changed_predicate is None:
        from app.services.uncertain_resolution import SourceMessageStateChanged

        is_source_changed = isinstance(exc, SourceMessageStateChanged)
    else:
        is_source_changed = source_changed_predicate(exc)
    if is_source_changed:
        return "source_message_state_changed"
    text_value = str(exc).casefold()
    if "generation" in text_value:
        return "generation_mismatch"
    if "类别" in str(exc) or "category" in text_value:
        return "source_category_invalid"
    if "应用" in str(exc) or "source app" in text_value:
        return "source_app_invalid"
    if "确认人" in str(exc) or "提案" in str(exc) or "失效" in str(exc):
        return "actor_invalid"
    if "usage" in text_value or "subject" in text_value or "dept" in text_value:
        return "usage_subject_invalid"
    return "source_context_invalid"


async def _lock_not_accepted(
    connection: AsyncConnection,
    resolution_id: int,
    chunk_id: int,
    batch_id: int,
    generation: int,
) -> RowMapping:
    """按 chunk→batch→resolution 锁定本次批准，拒绝错配及旧代际。"""
    await _lock_resolution_source(connection, resolution_id)
    row = (
        (
            await connection.execute(
                text("""
        SELECT r.*,c.status chunk_status,c.batch_id chunk_batch_id,
          b.app_id actual_app_id,b.dept actual_dept,b.channel actual_channel,
          b.category actual_category,b.usage_reservation_id,b.segments,
          u.state usage_state,u.app_id usage_app_id,u.dept usage_dept,u.category usage_category
        FROM sms_uncertain_resolution r JOIN sms_chunk c ON c.id=r.chunk_id
        JOIN sms_batch b ON b.id=r.batch_id
        LEFT JOIN usage_reservation u ON u.id=b.usage_reservation_id
        WHERE r.id=:id
    """),
                {"id": resolution_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None or (
        row["effect_generation"] != generation
        or row["chunk_id"] != chunk_id
        or row["batch_id"] != batch_id
        or row["chunk_batch_id"] != batch_id
        or row["action"] != "confirm_not_accepted"
        or row["state"] not in APPROVED_EFFECT_STATES | {"closed", "effect_applied"}
        or row["chunk_status"] != "unknown_terminal"
        or row["approved_at"] is None
        or row["confirmed_at"] is None
        or row["confirmer_account_id"] is None
        or row["confirmer_account_id"] == row["proposer_account_id"]
        or row["source_app_id"] != row["actual_app_id"]
        or row["source_dept"] != row["actual_dept"]
        or row["source_channel"] != row["actual_channel"]
        or row["source_category"] != row["actual_category"]
        or row["usage_reservation_id"] is None
        or row["usage_state"] is None
        or row["usage_dept"] != row["actual_dept"]
        or row["usage_category"] != row["actual_category"]
        or (row["actual_app_id"] is not None and row["usage_app_id"] != row["actual_app_id"])
    ):
        raise _conflict("not_accepted_source_conflict")
    return row


async def _apply_not_accepted(
    connection: AsyncConnection,
    *,
    resolution_id: int,
    chunk_id: int,
    batch_id: int,
    generation: int = 1,
) -> None:
    """确认事实和整批净释放同事务提交；批次锁后只读兄弟片，不反向锁片。"""
    import app.services.uncertain_resolution as _entry

    current = await _entry._lock_not_accepted(
        connection, resolution_id, chunk_id, batch_id, generation
    )
    allocation = (
        (
            await connection.execute(
                text("SELECT * FROM usage_chunk_allocation WHERE chunk_id=:chunk_id"),
                {"chunk_id": chunk_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if allocation is None or (
        allocation["batch_id"] != batch_id
        or allocation["reservation_id"] != current["usage_reservation_id"]
        or allocation["app_id"] != current["actual_app_id"]
    ):
        raise _conflict("not_accepted_allocation_conflict")
    # 不把未知来源的旧行或其他 generation 的事实自动提升为本代批准。
    existing = (
        (
            await connection.execute(
                text("SELECT * FROM usage_chunk_release WHERE resolution_id=:id"),
                {"id": resolution_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    proof = {
        "resolution_id": resolution_id,
        "chunk_id": chunk_id,
        "reservation_id": allocation["reservation_id"],
        "effect_generation": generation,
        "recipient_count": allocation["recipient_count"],
        "segment_count": allocation["segment_count"],
        "request_count": allocation["request_count"],
        "release_event_id": f"resolution:{resolution_id}:not-accepted",
    }
    if existing is not None and any(existing[key] != value for key, value in proof.items()):
        raise _conflict("not_accepted_release_proof_conflict")
    if existing is None:
        await _entry._require_active_dual_control(connection, _to_row(current))
        await connection.execute(
            text("""
            INSERT INTO usage_chunk_release(resolution_id,chunk_id,reservation_id,
              effect_generation,recipient_count,segment_count,request_count,release_event_id)
            VALUES(:resolution_id,:chunk_id,:reservation_id,:effect_generation,
              :recipient_count,:segment_count,:request_count,:release_event_id)
        """),
            proof,
        )
    if not await _entry._all_chunks_not_accepted(connection, batch_id):
        # 历史矛盾只报告，不自动再扣费或改变待发送工作。
        if current["usage_state"] in {"released", "release_requested"}:
            raise _conflict("not_accepted_usage_state_conflict")
        return
    await _entry.request_usage_release_for_batch(
        connection,
        batch_id=batch_id,
        event_id=f"usage:{allocation['reservation_id']}:uncertain-unused",
    )


async def _all_chunks_not_accepted(connection: AsyncConnection, batch_id: int) -> bool:
    """成本补偿只允许解释完整的终止工作；未列入白名单的状态一律暂缓。"""
    from app.services.report_projection import NO_REPORT_EVIDENCE

    # 调用方已按目标 chunk→batch 顺序持锁；这里不锁兄弟 chunk。
    await connection.execute(
        text("SELECT id FROM sms_batch WHERE id=:id FOR UPDATE"),
        {"id": batch_id},
    )
    result = await connection.execute(
        text(f"""
        SELECT EXISTS(SELECT 1 FROM sms_chunk WHERE batch_id=:id)
        AND EXISTS(SELECT 1 FROM sms_message WHERE batch_id=:id)
        AND NOT EXISTS (
          SELECT 1 FROM sms_chunk c JOIN sms_batch b ON b.id=c.batch_id
          LEFT JOIN usage_chunk_allocation a ON a.chunk_id=c.id
          WHERE c.batch_id=:id AND (
            a.chunk_id IS NULL OR a.batch_id<>b.id
            OR a.reservation_id IS DISTINCT FROM b.usage_reservation_id
            OR a.app_id IS DISTINCT FROM b.app_id
            OR a.recipient_count<>(SELECT count(*) FROM sms_message m
                                  WHERE m.chunk_id=c.id AND m.batch_id=b.id)
            OR a.segment_count<>a.recipient_count*b.segments
            OR c.status NOT IN ('failed','unknown_terminal')
            OR (c.status='unknown_terminal' AND NOT EXISTS (
              SELECT 1 FROM usage_chunk_release f JOIN sms_uncertain_resolution r
                ON r.id=f.resolution_id
              WHERE f.chunk_id=c.id AND r.chunk_id=c.id AND r.batch_id=b.id
                AND f.effect_generation=r.effect_generation
                AND f.reservation_id=a.reservation_id
                AND f.recipient_count=a.recipient_count AND f.segment_count=a.segment_count
                AND f.request_count=a.request_count
                AND f.release_event_id=concat('resolution',chr(58),r.id,chr(58),'not-accepted')
                AND r.action='confirm_not_accepted'
                AND r.state IN ('approved','effect_pending','applying','retryable_effect_error',
                                'effect_applied','closed')
                AND r.approved_at IS NOT NULL AND r.confirmed_at IS NOT NULL
                AND r.proposer_account_id<>r.confirmer_account_id
                AND r.source_app_id IS NOT DISTINCT FROM b.app_id
                AND r.source_dept=b.dept AND r.source_channel=b.channel
                AND r.source_category=b.category
            ))
          )
        )
        AND NOT EXISTS (
          SELECT 1 FROM sms_message m LEFT JOIN sms_chunk c ON c.id=m.chunk_id
          WHERE m.batch_id=:id AND (
            c.id IS NULL OR c.batch_id<>m.batch_id
            OR m.status NOT IN ('failed','unknown') OR NOT ({NO_REPORT_EVIDENCE})
            OR (m.status='unknown' AND c.status<>'unknown_terminal')
            OR (m.status='failed' AND c.status<>'failed')
          )
        )
        AND NOT EXISTS (
          SELECT 1 FROM report_event_projection p
          WHERE p.batch_id=:id AND p.projection_changed
        )
    """),
        {"id": batch_id},
    )
    return bool(result.scalar_one())


async def reevaluate_confirmed_unused_batch(connection: AsyncConnection, batch_id: int) -> bool:
    """确定性失败终结后重新结算已有人工确认；调用方已按 chunk→batch 持锁。"""
    import app.services.uncertain_resolution as _entry

    # 只选择仍为 unknown_terminal 的已确认事实，不扩大普通失败批次的退款范围。
    result = await connection.execute(
        text("""
        SELECT b.usage_reservation_id FROM sms_batch b
        WHERE b.id=:id AND b.usage_reservation_id IS NOT NULL AND EXISTS (
          SELECT 1 FROM sms_chunk c JOIN sms_uncertain_resolution r ON r.chunk_id=c.id
          JOIN usage_chunk_release f ON f.resolution_id=r.id
          WHERE c.batch_id=b.id AND c.status='unknown_terminal'
            AND r.action='confirm_not_accepted' AND f.effect_generation=r.effect_generation
        )
    """),
        {"id": batch_id},
    )
    reservation = result.scalar_one_or_none()
    if reservation is None or not await _entry._all_chunks_not_accepted(connection, batch_id):
        return False
    return await _entry.request_usage_release_for_batch(
        connection,
        batch_id=batch_id,
        event_id=f"usage:{reservation}:uncertain-unused",
    )
