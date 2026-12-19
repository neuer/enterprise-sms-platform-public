"""按业务域、键顺序获取 PostgreSQL 事务锁。"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

# 常规 500 个号码的双版本检查仍可逐号并发。大批量写入不能耗尽共享锁表。
_MAX_INDIVIDUAL_LOCKS = 1_024


async def lock_transaction_keys(
    connection: AsyncConnection,
    keys: Iterable[str],
    *,
    namespace: int,
    complete_set: bool,
) -> None:
    """先锁业务域，再按序锁各键。只有事务一次给出该域全部键时才可独占域。

    两个整数的域锁与原有 bigint 键锁分属不同空间。归并等分多次取锁的
    路径必须始终持共享域锁，避免在持有单键锁后尝试升级。
    """

    unique = sorted(set(keys))
    if not unique:
        return
    if complete_set and len(unique) > _MAX_INDIVIDUAL_LOCKS:
        await connection.execute(
            text("SELECT pg_advisory_xact_lock(CAST(:namespace AS integer), 0)"),
            {"namespace": namespace},
        )
        return
    await connection.execute(
        text(
            """
            WITH guard AS MATERIALIZED (
              SELECT pg_advisory_xact_lock_shared(CAST(:namespace AS integer), 0)
            )
            SELECT pg_advisory_xact_lock(hashtextextended(locked.item, CAST(:namespace AS integer)))
            FROM guard CROSS JOIN (
              SELECT unnest(CAST(:keys AS text[])) AS item ORDER BY item
            ) locked
            """
        ),
        {"keys": unique, "namespace": namespace},
    )
