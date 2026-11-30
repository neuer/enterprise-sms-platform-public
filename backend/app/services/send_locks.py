"""发送事务共用 chunk → batch → attempt 锁序与持锁事实快照。"""

from dataclasses import dataclass
from datetime import datetime
from typing import TypedDict

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


class LockedChunkState(TypedDict):
    id: int
    status: str
    batch_id: int
    route_generation: int | None
    retry_count: int
    vendor_msg: str | None
    next_vendor: str | None
    route_policy_version: int | None
    failover_from_attempt_id: int | None
    retry_not_before: datetime | None
    vendor_attempt_count: int
    category: str | None
    batch_status: str
    batch_policy_version: int | None


class LockedVendorAttempt(TypedDict):
    id: int
    chunk_id: int
    vendor_id: str
    generation: int
    outcome: str
    safe_to_failover: bool
    vendor_code: int | None


@dataclass(frozen=True, slots=True)
class LockedSendContext:
    """只能在调用方事务存活期间使用的已锁定状态。"""

    chunk: LockedChunkState
    attempts: tuple[LockedVendorAttempt, ...]


async def lock_send_context(
    connection: AsyncConnection,
    chunk_id: int,
) -> LockedSendContext | None:
    """按统一次序加锁，batch 字段只从取得锁后的查询结果读取。"""
    chunk = (
        (
            await connection.execute(
                text(
                    "SELECT c.id,c.status,c.batch_id,c.route_generation, "
                    "c.retry_count,c.vendor_msg, "
                    "c.next_vendor,c.route_policy_version,c.failover_from_attempt_id, "
                    "c.retry_not_before,c.vendor_attempt_count "
                    "FROM sms_chunk c WHERE c.id=:id FOR UPDATE OF c"
                ),
                {"id": chunk_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if chunk is None:
        return None
    batch = (
        (
            await connection.execute(
                text(
                    "SELECT id,status,category,route_policy_version FROM sms_batch "
                    "WHERE id=:id FOR UPDATE"
                ),
                {"id": int(chunk["batch_id"])},
            )
        )
        .mappings()
        .one_or_none()
    )
    if batch is None:
        return None
    attempts = (
        (
            await connection.execute(
                text(
                    "SELECT id,chunk_id,vendor_id,generation,outcome,safe_to_failover,vendor_code "
                    "FROM sms_vendor_attempt WHERE chunk_id=:chunk_id "
                    "ORDER BY generation,id FOR UPDATE"
                ),
                {"chunk_id": chunk_id},
            )
        )
        .mappings()
        .all()
    )
    state: LockedChunkState = {
        "id": int(chunk["id"]),
        "status": str(chunk["status"]),
        "batch_id": int(chunk["batch_id"]),
        "route_generation": (
            int(chunk["route_generation"]) if chunk.get("route_generation") is not None else None
        ),
        "retry_count": int(chunk.get("retry_count") or 0),
        "vendor_msg": str(chunk["vendor_msg"]) if chunk.get("vendor_msg") is not None else None,
        "next_vendor": str(chunk["next_vendor"]) if chunk.get("next_vendor") is not None else None,
        "route_policy_version": (
            int(chunk["route_policy_version"])
            if chunk.get("route_policy_version") is not None
            else None
        ),
        "failover_from_attempt_id": (
            int(chunk["failover_from_attempt_id"])
            if chunk.get("failover_from_attempt_id") is not None
            else None
        ),
        "retry_not_before": chunk.get("retry_not_before"),
        "vendor_attempt_count": int(chunk.get("vendor_attempt_count") or 0),
        "category": str(batch["category"]) if batch.get("category") is not None else None,
        "batch_status": str(batch["status"]),
        "batch_policy_version": (
            int(batch["route_policy_version"])
            if batch.get("route_policy_version") is not None
            else None
        ),
    }
    locked_attempts = tuple(
        LockedVendorAttempt(
            id=int(row["id"]),
            chunk_id=int(row.get("chunk_id") or chunk_id),
            vendor_id=str(row.get("vendor_id") or ""),
            generation=int(row["generation"]),
            outcome=str(row["outcome"]),
            safe_to_failover=bool(row.get("safe_to_failover", False)),
            vendor_code=int(row["vendor_code"]) if row.get("vendor_code") is not None else None,
        )
        for row in attempts
    )
    return LockedSendContext(state, locked_attempts)


async def lock_send_chunks(
    connection: AsyncConnection,
    chunk_ids: list[int],
) -> None:
    """批量事务按 chunk、batch、attempt、app balance 顺序预锁完整集合。"""
    if chunk_ids:
        await connection.execute(
            text("SELECT id FROM sms_chunk WHERE id=ANY(:ids) ORDER BY id FOR UPDATE"),
            {"ids": sorted(set(chunk_ids))},
        )
        await connection.execute(
            text(
                "SELECT id FROM sms_batch WHERE id IN "
                "(SELECT batch_id FROM sms_chunk WHERE id=ANY(:ids)) "
                "ORDER BY id FOR UPDATE"
            ),
            {"ids": sorted(set(chunk_ids))},
        )
        await connection.execute(
            text(
                "SELECT id FROM sms_vendor_attempt WHERE chunk_id=ANY(:ids) "
                "ORDER BY chunk_id,generation,id FOR UPDATE"
            ),
            {"ids": sorted(set(chunk_ids))},
        )
        # 不按 chunk 遍历顺序获取多个 app 的余额。缺失余额仍由业务原语失败关闭，
        # 此处只锁已有预留对应的事实行，不为历史无预留批次创造账本。
        await connection.execute(
            text(
                "SELECT app_id FROM send_inflight_balance WHERE app_id IN ("
                "SELECT r.app_id FROM send_inflight_reservation r "
                "JOIN sms_batch b ON r.batch_id=b.id OR r.id=b.send_inflight_reservation_id "
                "JOIN sms_chunk c ON c.batch_id=b.id WHERE c.id=ANY(:ids)) "
                "ORDER BY app_id FOR UPDATE"
            ),
            {"ids": sorted(set(chunk_ids))},
        )
