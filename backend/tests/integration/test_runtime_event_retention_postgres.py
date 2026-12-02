"""官方一次性 PostgreSQL 中验证观测事件保留清理、并发、回滚和最小权限。"""

from __future__ import annotations

import asyncio
import base64
import os
import re
import secrets
import shutil
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

import app.settings
from app.services.housekeeping import LifecyclePolicy
from app.services.housekeeping_repository import SqlHousekeepingRepository
from app.services.metrics_repository import (
    SEND_DB_FAILURE_EVENT_TOTALS_SQL,
    WORKER_LEASE_EVENT_TOTALS_SQL,
)

pytestmark = pytest.mark.skipif(
    "OUTBOX_POSTGRES_DSN" not in os.environ,
    reason="requires official isolated migrated PostgreSQL",
)
CUTOFF = datetime(2020, 1, 1, tzinfo=UTC)
ROLES = (
    "sms_auth",
    "sms_accept",
    "sms_send",
    "sms_callback",
    "sms_export",
    "sms_scheduler",
    "sms_metrics",
)
BASELINE_REVISION = "0001_schema_v16"
BACKEND = Path(__file__).resolve().parents[2]


def migration_config(directory: Path) -> Config:
    """复制单一基线迁移与权威 schema.sql，验证真实 Alembic 升级与禁回退合同。"""
    source = BACKEND / "migrations"
    shutil.copytree(source, directory / "migrations", ignore=shutil.ignore_patterns("__pycache__"))
    (directory / "schema.sql").write_text(
        (BACKEND.parent / "schema.sql").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    config = Config()
    config.set_main_option("script_location", str(directory / "migrations"))
    return config


@pytest.fixture
async def migration_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> AsyncIterator[tuple[AsyncEngine, URL]]:
    """只在官方临时集群内创建本测试独占库，结束时不用 FORCE 隐藏连接泄漏。"""
    owner_url = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
    baseline = os.environ.get("SMS_ISOLATED_TEST_DATABASE")
    if (
        not baseline
        or owner_url.host != "127.0.0.1"
        or (
            owner_url.database != baseline
            and re.fullmatch(r"gate_[0-9a-f]{32}", owner_url.database or "") is None
        )
    ):
        raise RuntimeError("retention migration tests require the official isolated database")
    database = f"retention_{uuid4().hex}"
    admin = create_async_engine(owner_url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    async with admin.connect() as connection:
        await connection.execute(text(f'CREATE DATABASE "{database}" TEMPLATE template0'))
    url = owner_url.set(database=database)
    owner = create_async_engine(url)
    key_files = []
    for name in ("data_aes_key", "data_hmac_key"):
        path = tmp_path / name
        path.write_bytes(base64.b64encode(secrets.token_bytes(32)))
        path.chmod(0o600)
        key_files.append(path)
    settings = app.settings.Settings(
        environment="test",
        debug=True,
        auth_mock=True,
        vendor_mock=True,
        db_host="127.0.0.1",
        db_port=owner_url.port or 5432,
        db_name=database,
        db_owner_password_file=Path(os.environ["DB_OWNER_PASSWORD_FILE"]),
        data_aes_key_file=key_files[0],
        data_hmac_key_file=key_files[1],
    )
    monkeypatch.setattr(app.settings, "get_settings", lambda: settings)
    try:
        yield owner, url
    finally:
        await owner.dispose()
        try:
            async with admin.connect() as connection:
                await connection.execute(text(f'DROP DATABASE "{database}"'))
        finally:
            await admin.dispose()


@pytest.fixture
async def engines() -> AsyncIterator[tuple[AsyncEngine, AsyncEngine]]:
    owner = create_async_engine(os.environ["OUTBOX_POSTGRES_DSN"])
    runtime = create_async_engine(os.environ["OUTBOX_POSTGRES_DSN"])

    @event.listens_for(runtime.sync_engine, "connect")
    def runtime_role(connection: Any, _record: Any) -> None:
        cursor = connection.cursor()
        cursor.execute("SET ROLE sms_send")
        cursor.close()

    try:
        yield owner, runtime
    finally:
        await runtime.dispose()
        await owner.dispose()


async def lease_totals(connection: AsyncConnection) -> dict[tuple[str, str], int]:
    result = await connection.execute(text(WORKER_LEASE_EVENT_TOTALS_SQL))
    return {(row["task_kind"], row["event_type"]): int(row["count"]) for row in result.mappings()}


async def failure_totals(connection: AsyncConnection) -> dict[tuple[str, str], int]:
    result = await connection.execute(text(SEND_DB_FAILURE_EVENT_TOTALS_SQL))
    return {(row["phase"], row["reason"]): int(row["count"]) for row in result.mappings()}


async def seed_worker_lease(owner: AsyncEngine, *, old: int, recent: int = 0) -> list[int]:
    ids: list[int] = []
    async with owner.begin() as connection:
        for index in range(old + recent):
            created = CUTOFF - timedelta(days=31 if index < old else 29)
            kind = "callback" if index % 2 == 0 else "export"
            result = await connection.execute(
                text("""
                    INSERT INTO worker_lease_event(task_kind, event_type, task_id, created_at)
                    VALUES(:kind, 'acquired', 1, :created) RETURNING id
                """),
                {"kind": kind, "created": created},
            )
            ids.append(int(result.scalar_one()))
    return ids


async def cleanup_worker_lease(owner: AsyncEngine, ids: list[int]) -> None:
    if not ids:
        return
    async with owner.begin() as connection:
        await connection.execute(
            text("DELETE FROM worker_lease_event WHERE id=ANY(:ids)"),
            {"ids": ids},
        )


def repository(runtime: AsyncEngine) -> SqlHousekeepingRepository:
    repo = SqlHousekeepingRepository(cast(Any, SimpleNamespace(database_url=runtime.url)))
    repo._engine = lambda: runtime  # type: ignore[method-assign]
    return repo


async def test_compaction_is_bounded_and_preserves_recent_worker_lease_events(
    engines: tuple[AsyncEngine, AsyncEngine],
) -> None:
    owner, runtime = engines
    ids = await seed_worker_lease(owner, old=7, recent=2)
    repo = repository(runtime)
    try:
        amounts = []
        for _ in range(5):
            page = await repo.cleanup_page(
                "worker_lease_events",
                LifecyclePolicy(90, 90, 30),
                cutoff=CUTOFF,
                cursor=None,
                limit=3,
            )
            amounts.append(page.affected)
            assert page.counts.runtime_events == page.affected
        assert amounts == [3, 3, 1, 0, 0]
        async with owner.connect() as connection:
            remaining = (
                await connection.execute(
                    text("SELECT id FROM worker_lease_event WHERE id=ANY(:ids)"),
                    {"ids": ids},
                )
            ).scalars().all()
            assert set(remaining) == set(ids[-2:])
    finally:
        await cleanup_worker_lease(owner, ids)


@pytest.mark.concurrency
async def test_concurrent_compactors_skip_locked_rows_and_resume(
    engines: tuple[AsyncEngine, AsyncEngine],
) -> None:
    owner, runtime = engines
    ids = await seed_worker_lease(owner, old=17)
    try:
        async with owner.begin() as locked:
            await locked.execute(
                text("SELECT id FROM worker_lease_event WHERE id=:id FOR UPDATE"),
                {"id": ids[0]},
            )

            async def compact() -> int:
                async with runtime.begin() as connection:
                    return int(
                        (
                            await connection.execute(
                                text("SELECT compact_runtime_events('worker_lease',:cutoff,10)"),
                                {"cutoff": CUTOFF},
                            )
                        ).scalar_one()
                    )

            results = await asyncio.gather(compact(), compact())
            assert sum(results) == 16
        assert await compact() == 1
        assert await compact() == 0
    finally:
        await cleanup_worker_lease(owner, ids)


@pytest.mark.fault_injection
async def test_compaction_rollback_and_lock_timeout_preserve_integrity(
    engines: tuple[AsyncEngine, AsyncEngine],
) -> None:
    owner, runtime = engines
    ids = await seed_worker_lease(owner, old=4)
    repo = repository(runtime)
    try:
        async with owner.connect() as connection:
            before = await lease_totals(connection)
        with pytest.raises(RuntimeError, match="synthetic rollback"):
            async with runtime.begin() as compacting:
                assert (
                    await compacting.execute(
                        text("SELECT compact_runtime_events('worker_lease',:cutoff,4)"),
                        {"cutoff": CUTOFF},
                    )
                ).scalar_one() == 4
                raise RuntimeError("synthetic rollback after compaction")
        async with owner.connect() as connection:
            assert await lease_totals(connection) == before

        assert (
            await repo.cleanup_page(
                "worker_lease_events",
                LifecyclePolicy(90, 90, 30),
                cutoff=CUTOFF,
                cursor=None,
                limit=2,
            )
        ).affected == 2

        async with owner.begin() as locked:
            await locked.execute(text("LOCK TABLE worker_lease_event IN SHARE ROW EXCLUSIVE MODE"))
            with pytest.raises(Exception, match="lock timeout"):
                await repo.cleanup_page(
                    "worker_lease_events",
                    LifecyclePolicy(90, 90, 30),
                    cutoff=CUTOFF,
                    cursor=None,
                    limit=2,
                )
            async with owner.connect() as connection:
                assert (
                    await connection.execute(
                        text("SELECT count(*) FROM worker_lease_event WHERE id=ANY(:ids)"),
                        {"ids": ids},
                    )
                ).scalar_one() == 2

        assert (
            await repo.cleanup_page(
                "worker_lease_events",
                LifecyclePolicy(90, 90, 30),
                cutoff=CUTOFF,
                cursor=None,
                limit=2,
            )
        ).affected == 2
    finally:
        await cleanup_worker_lease(owner, ids)


async def test_compaction_and_failure_counter_reject_invalid_inputs(
    engines: tuple[AsyncEngine, AsyncEngine],
) -> None:
    owner, runtime = engines
    for invalid in ("0", "-1", "366", "broken"):
        async with owner.connect() as connection:
            transaction = await connection.begin()
            try:
                await connection.execute(
                    text(
                        "UPDATE sys_config SET value=:value "
                        "WHERE key='runtime_event_retention_days'"
                    ),
                    {"value": invalid},
                )
                with pytest.raises(Exception, match="invalid runtime event retention policy"):
                    await connection.execute(
                        text("SELECT compact_runtime_events('worker_lease',:cutoff,1)"),
                        {"cutoff": CUTOFF},
                    )
            finally:
                await transaction.rollback()
    for valid in ("1", "365"):
        async with owner.connect() as connection:
            await connection.execute(
                text("UPDATE sys_config SET value=:value WHERE key='runtime_event_retention_days'"),
                {"value": valid},
            )
            assert (
                await connection.execute(
                    text("SELECT compact_runtime_events('worker_lease','1900-01-01+00',1)")
                )
            ).scalar_one() == 0
            await connection.rollback()
    for stream, cutoff, limit in (
        ("other", CUTOFF, 1),
        ("send_db_failure", CUTOFF, 1),
        ("worker_lease", CUTOFF, 0),
        ("worker_lease", CUTOFF, 1001),
        ("worker_lease", datetime.now(UTC) + timedelta(days=1), 1),
    ):
        async with runtime.connect() as connection:
            with pytest.raises(Exception, match="invalid runtime event compaction request"):
                await connection.execute(
                    text("SELECT compact_runtime_events(:stream,:cutoff,:limit)"),
                    {"stream": stream, "cutoff": cutoff, "limit": limit},
                )
    for bad_phase, bad_reason in (("unknown", "cas_lost"), ("claim", "sql_leak")):
        async with runtime.connect() as connection:
            with pytest.raises(Exception, match="invalid send database event"):
                await connection.execute(
                    text("SELECT record_send_db_failure(:phase,:reason)"),
                    {"phase": bad_phase, "reason": bad_reason},
                )


@pytest.mark.authorization
async def test_runtime_roles_cannot_bypass_functions_and_metrics_can_read(
    engines: tuple[AsyncEngine, AsyncEngine],
) -> None:
    owner, runtime = engines
    try:
        async with runtime.begin() as connection:
            await connection.execute(text("SELECT record_send_db_failure('claim','db_timeout')"))
            await connection.execute(text("SELECT record_send_db_failure('claim','db_timeout')"))

        for role in ROLES:
            for table in ("worker_lease_event", "send_db_failure_event", "audit_log"):
                for statement in (f"DELETE FROM {table} WHERE false", f"TRUNCATE {table}"):
                    async with owner.connect() as connection:
                        await connection.execute(text(f"SET ROLE {role}"))
                        with pytest.raises(Exception, match="permission denied"):
                            await connection.execute(text(statement))
            async with owner.connect() as connection:
                await connection.execute(text(f"SET ROLE {role}"))
                with pytest.raises(Exception, match="permission denied"):
                    await connection.execute(
                        text("SELECT key_kind FROM audit_context_signing_key")
                    )
            async with owner.connect() as connection:
                await connection.execute(text(f"SET ROLE {role}"))
                if role == "sms_send":
                    assert (
                        await connection.execute(
                            text(
                                "SELECT compact_lifecycle_ledgers("
                                "'usage_chunk_allocation','1900-01-01+00',1)"
                            )
                        )
                    ).scalar_one() == 0
                else:
                    with pytest.raises(Exception, match="permission denied"):
                        await connection.execute(
                            text(
                                "SELECT compact_lifecycle_ledgers("
                                "'usage_chunk_allocation','1900-01-01+00',1)"
                            )
                        )
            async with owner.connect() as connection:
                await connection.execute(text(f"SET ROLE {role}"))
                if role == "sms_send":
                    assert (
                        await connection.execute(
                            text("SELECT compact_runtime_events('worker_lease','1900-01-01+00',1)")
                        )
                    ).scalar_one() == 0
                else:
                    with pytest.raises(Exception, match="permission denied"):
                        await connection.execute(
                            text("SELECT compact_runtime_events('worker_lease','1900-01-01+00',1)")
                        )
            if role != "sms_send":
                async with owner.connect() as connection:
                    await connection.execute(text(f"SET ROLE {role}"))
                    with pytest.raises(Exception, match="permission denied"):
                        await connection.execute(
                            text("SELECT record_send_db_failure('claim','unexpected')")
                        )
            for statement in (
                "UPDATE worker_lease_event SET event_type=event_type WHERE false",
                "UPDATE send_db_failure_event SET event_count=event_count WHERE false",
                "INSERT INTO send_db_failure_event(phase,reason,event_count) "
                "VALUES('claim','unexpected',1)",
                "UPDATE audit_log SET actor=actor WHERE false",
            ):
                async with owner.connect() as connection:
                    await connection.execute(text(f"SET ROLE {role}"))
                    with pytest.raises(Exception, match="permission denied"):
                        await connection.execute(text(statement))

        async with owner.connect() as connection:
            await connection.execute(text("SET ROLE sms_metrics"))
            await lease_totals(connection)
            assert (await failure_totals(connection))[("claim", "db_timeout")] >= 2
    finally:
        async with owner.begin() as connection:
            await connection.execute(
                text(
                    "DELETE FROM send_db_failure_event "
                    "WHERE phase='claim' AND reason='db_timeout'"
                )
            )


async def test_real_alembic_baseline_creates_runtime_tables_and_rejects_downgrade(
    migration_database: tuple[AsyncEngine, URL], tmp_path: Path,
) -> None:
    owner, _ = migration_database
    config = migration_config(tmp_path)
    await asyncio.to_thread(command.upgrade, config, "head")
    await seed_worker_lease(owner, old=3, recent=2)
    async with owner.begin() as connection:
        assert (
            await connection.execute(
                text("SELECT compact_runtime_events('worker_lease',:cutoff,10)"),
                {"cutoff": CUTOFF},
            )
        ).scalar_one() == 3
        await connection.execute(text("SELECT record_send_db_failure('finalize','db_deadlock')"))
        await connection.execute(text("SELECT record_send_db_failure('finalize','db_deadlock')"))

    async def snapshot() -> dict[str, Any]:
        async with owner.connect() as connection:
            return {
                "version": (
                    await connection.execute(text("SELECT version_num FROM alembic_version"))
                ).scalar_one(),
                "lease_rows": (
                    await connection.execute(text("SELECT count(*) FROM worker_lease_event"))
                ).scalar_one(),
                "lease_totals": await lease_totals(connection),
                "failure_totals": await failure_totals(connection),
            }

    before = await snapshot()
    assert before["version"] == BASELINE_REVISION
    assert before["lease_rows"] == 2
    assert before["failure_totals"] == {("finalize", "db_deadlock"): 2}
    with pytest.raises(RuntimeError, match="baseline downgrade is intentionally disabled"):
        await asyncio.to_thread(command.downgrade, config, "base")
    assert await snapshot() == before
