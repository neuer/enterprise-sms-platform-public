"""独立短事务执行器。进度由 PostgreSQL 决定，失去提交应答时须新连接重入。"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Callable

from sqlalchemy import Connection
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from .plan import Plan, Step, verified
from .sql import ENTER, LEAVE, transaction

BACKOFF_MS = (250, 500, 1000, 2000)


def apply(
    execute: Callable[[str], object],
    plan: Plan,
    step: Step,
    delay: Callable[[float], None] = time.sleep,
) -> None:
    """只在数据库确认本次事务因锁等待失败时退避，未知结果不得重发。"""
    sql = transaction(plan, step)
    for attempt in range(5):
        try:
            for statement in sql:
                execute(statement)
            return
        except DBAPIError as exc:
            if exc.connection_invalidated:
                raise
            execute("ROLLBACK")
            if getattr(exc.orig, "sqlstate", None) != "55P03" or attempt == 4:
                raise
            delay((BACKOFF_MS[attempt] + secrets.randbelow(101)) / 1000)


def run(connection: Connection) -> None:
    """要求外层使用 AUTOCOMMIT，DDL 的事务边界由每个子步显式控制。"""
    plan = verified()
    if connection.get_execution_options().get("isolation_level") != "AUTOCOMMIT":
        raise RuntimeError("D132 must run outside the Alembic transaction")
    connection.exec_driver_sql(ENTER)
    try:
        for step in plan.steps:
            apply(connection.exec_driver_sql, plan, step)
    finally:
        if not connection.invalidated and not connection.closed:
            connection.exec_driver_sql(LEAVE)


async def main() -> None:
    """迁移专用入口，仅生成 51 份事实，不写 alembic_version。"""
    from app.settings import get_settings

    engine = create_async_engine(
        get_settings().database_owner_url, poolclass=NullPool, isolation_level="AUTOCOMMIT"
    )
    try:
        async with engine.connect() as raw:
            connection = await raw.execution_options(isolation_level="AUTOCOMMIT")
            await connection.run_sync(run)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
