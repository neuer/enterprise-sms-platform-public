"""用真实 0003 空库验证首步分组、原子回滚和提交失联后的重入。"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy.engine import URL, Connection
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.notify.release import CATALOG_SQL, OLD
from migrations.d132 import plan, sql, steps
from tests.integration.test_runtime_event_retention_postgres import migration_config
from tests.integration.test_runtime_event_retention_postgres import (
    migration_database as migration_database,
)

pytestmark = [
    pytest.mark.skipif("OUTBOX_POSTGRES_DSN" not in os.environ, reason="isolated PostgreSQL only"),
    pytest.mark.asyncio,
    pytest.mark.fault_injection,
]


async def test_foundation_atomicity_and_reentry(
    migration_database: tuple[AsyncEngine, URL], tmp_path: Path
) -> None:
    """中途语句超时或末尾目录不符都不能留半成品。失去提交应答只允许重新核对。"""
    owner, _ = migration_database
    await asyncio.to_thread(command.upgrade, migration_config(tmp_path), OLD)
    p = plan.verified()
    first = p.steps[0]

    async def attempt(fault: str) -> None:
        def apply(db: Connection) -> None:
            def execute(statement: str) -> None:
                if first.receipt in statement and fault == "drift":
                    db.exec_driver_sql("ALTER TABLE public.notify_order ADD COLUMN unexpected int")
                db.exec_driver_sql(statement)
                if (
                    "CREATE TABLE public.notify_migration_substeps (" in statement
                    and fault == "timeout"
                ):
                    assert db.exec_driver_sql("SHOW lock_timeout").scalar_one() == "200ms"
                    assert db.exec_driver_sql("SHOW statement_timeout").scalar_one() == "3s"
                    db.exec_driver_sql("SELECT pg_sleep(4)")
                if statement == "COMMIT" and fault == "lost":
                    raise DBAPIError("COMMIT", {}, OSError("ack lost"), connection_invalidated=True)

            db.exec_driver_sql(sql.ENTER)
            try:
                steps.apply(execute, p, first)
            finally:
                db.exec_driver_sql(sql.LEAVE)

        async with owner.connect() as connection:
            await connection.execution_options(isolation_level="AUTOCOMMIT")
            await connection.run_sync(apply)

    for fault, reason in (("timeout", "statement timeout"), ("drift", "catalog drift after 1")):
        with pytest.raises(DBAPIError, match=reason) as caught:
            await attempt(fault)
        if fault == "timeout":
            assert caught.value.statement == "SELECT pg_sleep(4)"
            assert getattr(caught.value.orig, "sqlstate", None) == "57014"
        async with owner.connect() as db:
            assert (
                await db.exec_driver_sql("SELECT version_num FROM alembic_version")
            ).scalar_one() == OLD
            assert not (
                await db.exec_driver_sql("""
                SELECT 1 FROM pg_catalog.pg_class WHERE relnamespace='public'::regnamespace
                    AND relname LIKE 'notify!_%' ESCAPE '!'
            """)
            ).all()

    async def snapshot() -> tuple[object, ...]:
        async with owner.connect() as db:
            assert (await db.exec_driver_sql(CATALOG_SQL)).scalar_one() == first.catalog
            row = (
                await db.exec_driver_sql("""
                SELECT version_num,step_no,step_name,ddl_sha256,finished_at,
                       'public.notify_order'::regclass::oid
                FROM alembic_version CROSS JOIN public.notify_migration_substeps
            """)
            ).one()
            assert row[:4] == (OLD, 1, first.name, first.digest)
            return tuple(row)

    with pytest.raises(DBAPIError, match="ack lost"):
        await attempt("lost")
    committed = await snapshot()
    await attempt("reenter")
    assert await snapshot() == committed
