"""发送在途预留的漂移对账、模糊提交裁决与守恒恢复。"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import RowMapping, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.services.send_inflight import (
    AcceptCommitResolution,
    _lock_balance,
    apply_inflight_delta,
    bind_in_flight_reservation,
    release_in_flight_reservation,
)


async def reconcile_split_occupancy_drift(
    connection: AsyncConnection,
    *,
    limit: int = 100,
    rows: Sequence[RowMapping] | None = None,
) -> int:
    """把低估的 materialized 预留补到当前占用分片数；只扩不缩。"""

    if rows is None:
        result = await connection.execute(
            text(
                """
                    SELECT r.id, r.generation, r.app_id, r.reserved_chunks, r.batch_id
                    FROM send_inflight_reservation r
                    WHERE r.state='materialized'
                      AND r.batch_id IS NOT NULL
                    ORDER BY r.id
                    LIMIT :limit
                    """
            ),
            {"limit": limit},
        )
        rows = result.mappings().all()
    for app_id in sorted({int(row["app_id"]) for row in rows}):
        await _lock_balance(connection, app_id=app_id, operation="repair", allow_create=True)
    repaired = 0
    for row in rows:
        occupying = (
            await connection.execute(
                text(
                    """
                    SELECT COUNT(*)::integer
                    FROM sms_chunk
                    WHERE batch_id=:batch_id
                      AND status = ANY (send_chunk_occupying_states())
                    """
                ),
                {"batch_id": int(row["batch_id"])},
            )
        ).scalar_one()
        gap = int(occupying) - int(row["reserved_chunks"])
        if gap < 1:
            continue
        await apply_inflight_delta(
            connection,
            operation="repair",
            app_id=int(row["app_id"]),
            delta=gap,
            reservation_id=int(row["id"]),
            generation=int(row["generation"]),
            expected_states=frozenset({"materialized"}),
            next_reserved_chunks=int(row["reserved_chunks"]) + gap,
            materialized_chunks=int(row["reserved_chunks"]) + gap,
        )
        repaired += 1
    return repaired


async def resolve_ambiguous_acceptance_commit(
    connection: AsyncConnection,
    *,
    reservation_id: int,
    generation: int,
    app_id: int,
    scope_kind: str,
    scope_id: str,
    biz_id: str,
    request_hash: str,
) -> AcceptCommitResolution:
    """按 reservation / 批次 / 指纹解析 COMMIT 结果，禁止猜测释放。"""

    try:
        current = (
            (
                await connection.execute(
                    text(
                        """
                    SELECT id, generation, app_id, state, batch_id, release_reason
                    FROM send_inflight_reservation
                    WHERE id=:id
                    FOR UPDATE
                    """
                    ),
                    {"id": reservation_id},
                )
            )
            .mappings()
            .one_or_none()
        )
    except (OperationalError, DBAPIError):
        return AcceptCommitResolution("UNKNOWN")
    if current is None:
        return AcceptCommitResolution("UNKNOWN")
    state = str(current["state"])
    if int(current["app_id"]) != app_id:
        return AcceptCommitResolution(
            "BOUND_TO_CONFLICTING_BATCH",
            reservation_state=state,
        )
    batch_id = current["batch_id"]
    if state == "reserved" and batch_id is None:
        recorded = await _lookup_idempotent_batch(
            connection,
            scope_kind=scope_kind,
            scope_id=scope_id,
            biz_id=biz_id,
        )
        if recorded is None:
            return AcceptCommitResolution("UNBOUND", reservation_state=state)
        if not _same_subject(
            recorded,
            app_id=app_id,
            biz_id=biz_id,
            request_hash=request_hash,
        ):
            return AcceptCommitResolution(
                "BOUND_TO_CONFLICTING_BATCH",
                batch_no=str(recorded["batch_no"]),
                reservation_state=state,
            )
        pointer = recorded.get("send_inflight_reservation_id")
        if pointer is not None and int(pointer) != reservation_id:
            return AcceptCommitResolution(
                "BOUND_TO_CONFLICTING_BATCH",
                batch_no=str(recorded["batch_no"]),
                reservation_state=state,
            )
        return AcceptCommitResolution(
            "BOUND_TO_EXPECTED_BATCH",
            batch_no=str(recorded["batch_no"]),
            reservation_state=state,
        )
    if state in {"batch_bound", "materialized"} or (state == "released" and batch_id is not None):
        if int(current["generation"]) != generation and state != "released":
            return AcceptCommitResolution(
                "BOUND_TO_CONFLICTING_BATCH",
                reservation_state=state,
            )
        bound = await _load_bound_batch(
            connection,
            reservation_id=reservation_id,
            batch_id=None if batch_id is None else int(batch_id),
        )
        if bound is None:
            return AcceptCommitResolution("UNKNOWN", reservation_state=state)
        if not _same_subject(
            bound,
            app_id=app_id,
            biz_id=biz_id,
            request_hash=request_hash,
        ):
            return AcceptCommitResolution(
                "BOUND_TO_CONFLICTING_BATCH",
                batch_no=str(bound["batch_no"]),
                reservation_state=state,
            )
        return AcceptCommitResolution(
            "BOUND_TO_EXPECTED_BATCH",
            batch_no=str(bound["batch_no"]),
            reservation_state=state,
        )
    if state == "released":
        return AcceptCommitResolution("UNBOUND", reservation_state=state)
    return AcceptCommitResolution("UNKNOWN", reservation_state=state)


def _same_subject(
    row: RowMapping,
    *,
    app_id: int,
    biz_id: str,
    request_hash: str,
) -> bool:
    stored_app = row.get("app_id")
    stored_biz = row.get("biz_id")
    stored_hash = row.get("request_hash")
    if stored_app is not None and int(stored_app) != app_id:
        return False
    if stored_biz is not None and str(stored_biz) != biz_id:
        return False
    return stored_hash is not None and str(stored_hash) == request_hash


async def _lookup_idempotent_batch(
    connection: AsyncConnection,
    *,
    scope_kind: str,
    scope_id: str,
    biz_id: str,
) -> RowMapping | None:
    return (
        (
            await connection.execute(
                text(
                    """
                SELECT b.id, trim(b.batch_no) AS batch_no, b.app_id, b.biz_id,
                       b.send_inflight_reservation_id, i.request_hash
                FROM idempotency_record i
                JOIN sms_batch b ON b.id=i.batch_id
                WHERE i.scope_kind=:scope_kind
                  AND i.scope_id=:scope_id
                  AND i.biz_id=:biz_id
                """
                ),
                {
                    "scope_kind": scope_kind,
                    "scope_id": scope_id,
                    "biz_id": biz_id,
                },
            )
        )
        .mappings()
        .one_or_none()
    )


async def _load_bound_batch(
    connection: AsyncConnection,
    *,
    reservation_id: int,
    batch_id: int | None,
) -> RowMapping | None:
    return (
        (
            await connection.execute(
                text(
                    """
                SELECT b.id, trim(b.batch_no) AS batch_no, b.app_id, b.biz_id,
                       b.send_inflight_reservation_id, i.request_hash
                FROM sms_batch b
                LEFT JOIN idempotency_record i ON i.batch_id=b.id
                WHERE (
                    CAST(:batch_id AS BIGINT) IS NOT NULL
                    AND b.id=CAST(:batch_id AS BIGINT)
                  )
                  OR b.send_inflight_reservation_id=:reservation_id
                """
                ),
                {
                    "batch_id": batch_id,
                    "reservation_id": reservation_id,
                },
            )
        )
        .mappings()
        .first()
    )


async def repair_misreleased_bound_reservations(
    connection: AsyncConnection,
    *,
    limit: int = 100,
) -> int:
    """恢复仍活跃批次上被 acceptance-failed 误释放的预留，且禁止双份占用。"""

    rows = (
        (
            await connection.execute(
                text(
                    """
                SELECT r.id, r.generation, r.app_id, r.batch_id, r.reserved_chunks
                FROM send_inflight_reservation r
                JOIN sms_batch b ON b.id=r.batch_id
                WHERE r.state='released'
                  AND r.release_reason='acceptance-failed'
                  AND r.batch_id IS NOT NULL
                  AND b.status NOT IN (
                    'completed','completed_unknown','cancelled','rejected','expired'
                  )
                ORDER BY r.id
                LIMIT :limit
                """
                ),
                {"limit": limit},
            )
        )
        .mappings()
        .all()
    )
    batch_ids = sorted({int(row["batch_id"]) for row in rows})
    if batch_ids:
        await connection.execute(
            text("SELECT id FROM sms_batch WHERE id=ANY(:ids) ORDER BY id FOR UPDATE"),
            {"ids": batch_ids},
        )
    for app_id in sorted({int(row["app_id"]) for row in rows}):
        await _lock_balance(connection, app_id=app_id, operation="repair", allow_create=True)
    repaired = 0
    for row in rows:
        batch_id = int(row["batch_id"])
        status = await connection.scalar(
            text("SELECT status FROM sms_batch WHERE id=:id"), {"id": batch_id}
        )
        if status in {"completed", "completed_unknown", "cancelled", "rejected", "expired"}:
            continue
        replacement = (
            await connection.execute(
                text(
                    """
                    SELECT id
                    FROM send_inflight_reservation
                    WHERE batch_id=:batch_id
                      AND state IN ('reserved','batch_bound','materialized')
                    LIMIT 1
                    """
                ),
                {"batch_id": batch_id},
            )
        ).scalar_one_or_none()
        if replacement is not None:
            continue
        restored = await apply_inflight_delta(
            connection,
            operation="repair",
            app_id=int(row["app_id"]),
            delta=int(row["reserved_chunks"]),
            reservation_id=int(row["id"]),
            generation=int(row["generation"]),
            expected_states=frozenset({"released"}),
            next_state="batch_bound",
            next_reserved_chunks=int(row["reserved_chunks"]),
        )
        if restored:
            repaired += 1
    return repaired


async def bind_reserved_reservation_to_existing_batch(
    connection: AsyncConnection,
    *,
    limit: int = 100,
) -> int:
    """把仍 reserved 但批次指针已指向它的行补绑到同一事务合同。"""

    rows = (
        (
            await connection.execute(
                text(
                    """
                SELECT r.id, r.generation, r.app_id, b.id AS batch_id
                FROM send_inflight_reservation r
                JOIN sms_batch b ON b.send_inflight_reservation_id=r.id
                WHERE r.state='reserved'
                  AND r.batch_id IS NULL
                ORDER BY r.id
                LIMIT :limit
                """
                ),
                {"limit": limit},
            )
        )
        .mappings()
        .all()
    )
    batch_ids = sorted({int(row["batch_id"]) for row in rows})
    if batch_ids:
        await connection.execute(
            text("SELECT id FROM sms_batch WHERE id=ANY(:ids) ORDER BY id FOR UPDATE"),
            {"ids": batch_ids},
        )
    for app_id in sorted({int(row["app_id"]) for row in rows}):
        await _lock_balance(connection, app_id=app_id, operation="repair", allow_create=True)
    repaired = 0
    for row in rows:
        current = await connection.scalar(
            text(
                "SELECT id FROM send_inflight_reservation WHERE id=:id "
                "AND generation=:generation AND state='reserved' AND batch_id IS NULL "
                "AND expires_at > clock_timestamp()"
            ),
            {"id": int(row["id"]), "generation": int(row["generation"])},
        )
        if current is None:
            continue
        await bind_in_flight_reservation(
            connection,
            reservation_id=int(row["id"]),
            generation=int(row["generation"]),
            batch_id=int(row["batch_id"]),
            app_id=int(row["app_id"]),
        )
        repaired += 1
    return repaired


async def reconcile_in_flight_reservations(connection: AsyncConnection, *, limit: int = 100) -> int:
    """释放过期未绑定预留，并回收已终态批次上的活动预留。"""

    orphans = (
        (
            await connection.execute(
                text(
                    """
                SELECT id, generation, app_id
                FROM send_inflight_reservation
                WHERE state='reserved'
                  AND batch_id IS NULL
                  AND expires_at IS NOT NULL
                  AND expires_at < now()
                ORDER BY id
                LIMIT :limit
                """
                ),
                {"limit": limit},
            )
        )
        .mappings()
        .all()
    )
    terminals = (
        (
            await connection.execute(
                text(
                    """
                SELECT r.id, r.generation, r.app_id, b.status
                FROM send_inflight_reservation r
                JOIN sms_batch b ON b.id=r.batch_id
                WHERE r.state <> 'released'
                  AND b.status IN (
                    'completed','completed_unknown','cancelled','rejected','expired'
                  )
                ORDER BY r.id
                LIMIT :limit
                """
                ),
                {"limit": limit},
            )
        )
        .mappings()
        .all()
    )
    drift_rows = (
        (
            await connection.execute(
                text(
                    "SELECT id,generation,app_id,reserved_chunks,batch_id "
                    "FROM send_inflight_reservation "
                    "WHERE state='materialized' AND batch_id IS NOT NULL ORDER BY id LIMIT :limit"
                ),
                {"limit": limit},
            )
        )
        .mappings()
        .all()
    )
    conservation_apps = list(
        (
            await connection.execute(
                text(
                    "SELECT app_id FROM (SELECT app_id FROM send_inflight_balance UNION "
                    "SELECT app_id FROM send_inflight_reservation WHERE state IN "
                    "('reserved','batch_bound','materialized')) apps ORDER BY app_id LIMIT :limit"
                ),
                {"limit": limit},
            )
        ).scalars()
    )
    app_ids = {int(row["app_id"]) for row in [*orphans, *terminals, *drift_rows]}
    app_ids.update(int(app_id) for app_id in conservation_apps)
    for app_id in sorted(app_ids):
        await _lock_balance(connection, app_id=app_id, operation="reconcile", allow_create=True)
    repaired = 0
    for row in orphans:
        if await release_in_flight_reservation(
            connection,
            reservation_id=int(row["id"]),
            generation=int(row["generation"]),
            reason="orphan-expired",
        ):
            repaired += 1
    reasons = {
        "completed": "batch-completed",
        "completed_unknown": "batch-completed-unknown",
        "cancelled": "batch-cancelled",
        "rejected": "batch-rejected",
        "expired": "batch-expired",
    }
    for row in terminals:
        if await release_in_flight_reservation(
            connection,
            reservation_id=int(row["id"]),
            generation=int(row["generation"]),
            reason=reasons[str(row["status"])],
        ):
            repaired += 1
    repaired += await reconcile_split_occupancy_drift(connection, limit=limit, rows=drift_rows)
    repaired += await reconcile_inflight_balance_conservation(
        connection,
        limit=limit,
        apps=conservation_apps,
    )
    return repaired


async def reconcile_inflight_balance_conservation(
    connection: AsyncConnection,
    *,
    limit: int = 100,
    apps: list[int] | None = None,
) -> int:
    """按 app 把 balance 收敛到 SUM(active reservations)，禁止猜测释放。"""

    if apps is None:
        apps = list(
            (
                await connection.execute(
                    text(
                        """
                    SELECT app_id
                    FROM (
                      SELECT app_id FROM send_inflight_balance
                      UNION
                      SELECT app_id FROM send_inflight_reservation
                       WHERE state IN ('reserved','batch_bound','materialized')
                    ) apps
                    ORDER BY app_id
                    LIMIT :limit
                    """
                    ),
                    {"limit": limit},
                )
            ).scalars()
        )
    repaired = 0
    for app_id in sorted(set(apps)):
        outcome = (
            await connection.execute(
                text("SELECT reconcile_send_inflight_app(:app_id)"),
                {"app_id": int(app_id)},
            )
        ).scalar_one()
        if outcome == "repaired":
            repaired += 1
    return repaired
