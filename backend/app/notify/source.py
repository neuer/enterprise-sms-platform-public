"""短信来源鉴别。只信本事务所读的唯一迁移头和限制列视图，不按渠道或号码猜测。"""

from __future__ import annotations

from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.notify.release import HEAD_QUERY, NEW, unique_revision

ORIGIN_HEAD = text(HEAD_QUERY)
BatchColumn = Literal["b.id", "t.batch_id", "callback_task.batch_id", "sms_batch.id"]


async def has_bridge_schema(connection: AsyncConnection) -> bool:
    """旧头只读现有版本表，异常、缺头和多头均不得回退旧路径。"""
    row = (await connection.execute(ORIGIN_HEAD)).mappings().one()
    return unique_revision(row["cnt"], row["rev"]) == NEW


async def native_only(connection: AsyncConnection, field: BatchColumn = "b.id") -> str:
    """返回静态 SQL 补充条件。分页、分面、行锁、授权和最终回查使用相同来源定义。"""
    if field not in ("b.id", "t.batch_id", "callback_task.batch_id", "sms_batch.id"):
        raise ValueError("invalid batch reference")
    if not await has_bridge_schema(connection):
        return ""
    return (
        " AND NOT EXISTS (SELECT 1 FROM public.v_bridged_sms_batches AS origin_guard "
        f"WHERE origin_guard.sms_batch_id={field})"
    )


async def is_bridged(connection: AsyncConnection, batch_id: int) -> bool:
    """回执和人工处置保留实际结果，但拒绝在旧链创建第二条动作。"""
    if not await has_bridge_schema(connection):
        return False
    result = await connection.execute(
        text("SELECT EXISTS (SELECT 1 FROM public.v_bridged_sms_batches WHERE sms_batch_id=:id)"),
        {"id": batch_id},
    )
    value = result.scalar_one()
    if type(value) is not bool:
        raise RuntimeError("ambiguous SMS origin")
    return value


async def can_invoke(connection: AsyncConnection, batch_id: int) -> bool:
    """仅在分片锁内、每次新增 invoking 前调用。时钟取自数据库，等于截止即过期。"""
    result = await connection.execute(
        text(
            "SELECT NOT EXISTS (SELECT 1 FROM public.v_bridged_sms_batches "
            "WHERE sms_batch_id=:id AND (hard_expires_at>clock_timestamp()) IS NOT TRUE)"
        ),
        {"id": batch_id},
    )
    return result.scalar_one() is True
