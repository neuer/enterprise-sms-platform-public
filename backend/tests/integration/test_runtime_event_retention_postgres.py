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
from app.core.correlation import correlation_scope
from app.core.runtime_resources import bind_connection_system_audit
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
HEAD_REVISION = "0004_qingluan_v2_foundation"
BACKEND = Path(__file__).resolve().parents[2]


def migration_config(directory: Path) -> Config:
    """复制完整迁移链与权威 schema.sql，验证真实 Alembic 升级与禁回退合同。"""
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


@pytest.mark.authorization
async def test_daily_retirement_preserves_history_and_only_closes_daily_jobs(
    migration_database: tuple[AsyncEngine, URL], tmp_path: Path,
) -> None:
    """用带有旧配置、审计和未决队列任务的真实 0001 库验证下线。"""
    owner, _ = migration_database
    config = migration_config(tmp_path)
    await asyncio.to_thread(command.upgrade, config, BASELINE_REVISION)
    async with owner.begin() as db:
        await db.execute(text("""
            UPDATE sys_config SET value=CASE key
              WHEN 'security_daily_enabled' THEN 'true' ELSE 'synthetic' END
            WHERE key IN ('security_daily_enabled','security_daily_resend_api_key')
        """))
        old_config = (await db.execute(text("""
            SELECT * FROM sys_config WHERE starts_with(key,'security_daily_') ORDER BY key
        """))).all()
        assert len(old_config) == 9
        await db.execute(text("""
            INSERT INTO security_daily_recipient(position,address)
            VALUES (1,'archived@example.invalid')
        """))
        await db.execute(text("""
            WITH report AS (
              INSERT INTO security_daily_report(report_date,period_start,period_end,status)
              VALUES (current_date,now()-interval '1 day',now(),'normal')
              RETURNING id,report_date
            )
            INSERT INTO security_daily_delivery_request
              (request_id,report_id,report_date,action,dedup_key,requested_by,config_version)
            SELECT gen_random_uuid(),id,report_date,'send','archive-test','test',1 FROM report
        """))
        with correlation_scope():
            await bind_connection_system_audit(
                db, actor_name="security-report-collector",
                action="security_daily_generated", producer_domain="bulk",
            )
            await db.execute(text("""
                INSERT INTO audit_log(actor,actor_subject_kind,action)
                VALUES ('security-report-collector','system','security_daily_generated')
            """))
        await db.execute(text("""
            INSERT INTO outbox_event
              (id,dedup_key,event_type,aggregate_type,aggregate_id,task_name,queue,args,state)
            SELECT gen_random_uuid(),'job.trigger:'||job||':'||gen_random_uuid()::text,
                   'job.trigger','job',job,'app.tasks.outbox.trigger_job','bulk',
                   jsonb_build_array('app.tasks.'||job),state
            FROM (VALUES ('security_daily_generate','pending'),
                         ('security_daily_generate','dead'),
                         ('aggregate_stats','pending')) AS tasks(job,state)
        """))
    await asyncio.to_thread(command.upgrade, config, "head")
    async with owner.begin() as db:
        assert (await db.execute(text(
            "SELECT * FROM security_daily_config_archive ORDER BY key"
        ))).all() == old_config
        assert await db.scalar(text(
            "SELECT count(*) FROM sys_config WHERE starts_with(key,'security_daily_')"
        )) == 0
        assert await db.scalar(text("""
            SELECT count(*) FROM security_daily_report r
            JOIN security_daily_delivery_request d ON d.report_id=r.id
            WHERE d.state='pending'
        """)) == 1
        assert await db.scalar(text("SELECT count(*) FROM security_daily_recipient")) == 1
        assert await db.scalar(text(
            "SELECT count(*) FROM audit_log WHERE action='security_daily_generated'"
        )) == 1
        assert await db.scalar(text("SELECT to_regclass('security_daily_audit_evidence')")) is None
        assert await db.scalar(text("""
            SELECT count(*) FROM outbox_event
            WHERE aggregate_id='security_daily_generate' AND state='completed'
              AND last_error='security_daily_retired' AND completed_at IS NOT NULL
        """)) == 2
        assert await db.scalar(text(
            "SELECT state FROM outbox_event WHERE aggregate_id='aggregate_stats'"
        )) == "pending"
        for role in ROLES:
            assert not await db.scalar(text("""
                SELECT bool_or(has_table_privilege(
                    :role, rel, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'
                ) OR has_any_column_privilege(:role, rel, 'SELECT,INSERT,UPDATE,REFERENCES'))
                FROM unnest(ARRAY['security_daily_report','security_daily_recipient',
                     'security_daily_delivery_request','security_daily_config_archive']) AS t(rel)
            """), {"role": role})
            assert not await db.scalar(text("""
                SELECT has_sequence_privilege(
                    :role,'security_daily_report_id_seq','USAGE,SELECT,UPDATE'
                )
            """), {"role": role})
        await db.execute(text("SET LOCAL ROLE sms_accept"))
        assert await db.scalar(text("SELECT count(*) FROM sys_config WHERE key='vendor_qps'")) == 1


@pytest.mark.authorization
async def test_send_retirement_drains_old_work_preserves_history_and_revokes_import_access(
    migration_database: tuple[AsyncEngine, URL], tmp_path: Path,
) -> None:
    """旧库有未完成工作时整笔回滚，清理后只封存退役配置和调度。"""
    owner, _ = migration_database
    config = migration_config(tmp_path)
    previous = "0002_retire_security_daily"
    await asyncio.to_thread(command.upgrade, config, previous)
    async with owner.begin() as db:
        await db.execute(text("""
            UPDATE sys_config SET value='19' WHERE key='test_send_max'
        """))
        initial = (await db.execute(text("SELECT * FROM sys_config ORDER BY key"))).all()
        await db.execute(text("""
            INSERT INTO sms_batch
              (batch_no,category,is_test,consent_confirmed,channel,dept,
               display_content_enc,send_content_enc,status)
            VALUES (repeat('a',32),'market',false,true,'web','test','x','y','scheduled'),
                   (repeat('b',32),'notice',true,false,'web','test','x','y','queued'),
                   (repeat('c',32),'notice',false,false,'web','test','x','y','scheduled')
        """))
        await db.execute(text("""
            INSERT INTO import_task (creator,filename,expires_at)
            VALUES ('test','upload.csv',now()+interval '24 hours')
        """))
        await db.execute(text("""
            INSERT INTO outbox_event
              (id,dedup_key,event_type,aggregate_type,aggregate_id,task_name,queue,args,state)
            SELECT gen_random_uuid(),'import.parse:'||import_id,'import.ready','import_task',
                   import_id::text,'app.tasks.process_import','bulk',jsonb_build_array(import_id),
                   'dead' FROM import_task
        """))
        await db.execute(text("""
            INSERT INTO outbox_event
              (id,dedup_key,event_type,aggregate_type,aggregate_id,task_name,queue,args)
            SELECT gen_random_uuid(),'job.trigger:'||job||':'||gen_random_uuid()::text,
                   'job.trigger','job',job,'app.tasks.outbox.trigger_job','bulk',
                   jsonb_build_array('app.tasks.'||job)
            FROM (VALUES ('dispatch_imports'),('dispatch_exports')) AS tasks(job)
        """))

    async def blocked(reason: str) -> None:
        with pytest.raises(Exception, match=reason):
            await asyncio.to_thread(command.upgrade, config, "head")
        async with owner.connect() as db:
            assert await db.scalar(text("SELECT version_num FROM alembic_version")) == previous
            remaining = (await db.execute(text("SELECT * FROM sys_config ORDER BY key"))).all()
            assert remaining == initial
            assert await db.scalar(text(
                "SELECT count(*) FROM outbox_event WHERE state='completed'"
            )) == 0

    await blocked("drain import payloads")
    async with owner.begin() as db:
        await db.execute(text("INSERT INTO user_account (display_name) VALUES ('test')"))
        await db.execute(text("""
            UPDATE import_task SET state='consumed',reservation_id=gen_random_uuid(),
              reserved_by_account_id=(SELECT min(id) FROM user_account), reserved_at=now(),
              reservation_expires_at=now(), consumed_at=now(),
              consumed_batch_id=(SELECT id FROM sms_batch WHERE batch_no=repeat('c',32))
        """))
    await blocked("drain import payloads")
    async with owner.begin() as db:
        await db.execute(text("UPDATE import_task SET payload_purged_at=now()"))
    await blocked("resolve pending market or test sends")
    async with owner.begin() as db:
        await db.execute(text("UPDATE sms_batch SET status='cancelled' WHERE category='market'"))
    await blocked("resolve pending market or test sends")
    async with owner.begin() as db:
        await db.execute(text("UPDATE sms_batch SET status='completed_unknown' WHERE is_test"))
        await db.execute(text("""
            INSERT INTO sms_chunk(batch_id,chunk_no,custom_id,phone_count,status,uncertain_since)
            SELECT id,1,repeat('b',32),1,'uncertain',now() FROM sms_batch WHERE is_test
        """))
        await db.execute(text("""
            INSERT INTO sms_uncertain_resolution(chunk_id,batch_id,action,proposer_account_id)
            SELECT id,batch_id,'resend_new_batch',(SELECT min(id) FROM user_account) FROM sms_chunk
        """))
    await blocked("resolve pending market or test resend decisions")
    async with owner.begin() as db:
        await db.execute(text("""
            UPDATE sms_uncertain_resolution SET state='cancelled_before_effect'
        """))
    await asyncio.to_thread(command.upgrade, config, "head")
    async with owner.begin() as db:
        assert await db.scalar(text("SELECT version_num FROM alembic_version")) == HEAD_REVISION
        assert await db.scalar(text("SELECT count(*) FROM retired_send_config_archive")) == 9
        assert await db.scalar(text("""
            SELECT value FROM retired_send_config_archive WHERE key='test_send_max'
        """)) == "19"
        assert (await db.execute(text("""
            SELECT * FROM sys_config UNION ALL SELECT * FROM retired_send_config_archive
            ORDER BY key
        """))).all() == initial
        assert await db.scalar(text("""
            SELECT count(*) FROM import_task t JOIN sms_batch b ON t.consumed_batch_id=b.id
            WHERE b.status='scheduled' AND t.payload_purged_at IS NOT NULL
        """)) == 1
        assert await db.scalar(text("""
            SELECT count(*) FROM sms_batch
            WHERE (category='market' AND consent_confirmed AND status='cancelled')
               OR (is_test AND status='completed_unknown')
        """)) == 2
        assert await db.scalar(text("""
            SELECT count(*) FROM outbox_event WHERE state='completed'
              AND last_error='import_retired' AND completed_at IS NOT NULL
        """)) == 2
        assert await db.scalar(text("""
            SELECT state FROM outbox_event WHERE aggregate_id='dispatch_exports'
        """)) == "pending"
        for role in ROLES:
            assert not await db.scalar(text("""
                SELECT bool_or(has_table_privilege(
                    :role, rel, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'
                ) OR has_any_column_privilege(:role, rel, 'SELECT,INSERT,UPDATE,REFERENCES'))
                FROM unnest(ARRAY['import_task','import_phone','retired_send_config_archive'])
                AS t(rel)
            """), {"role": role})
            assert not await db.scalar(text("""
                SELECT bool_or(has_sequence_privilege(:role, rel, 'USAGE,SELECT,UPDATE'))
                FROM unnest(ARRAY['import_task_id_seq','import_phone_id_seq']) AS t(rel)
            """), {"role": role})
        await db.execute(text("SET LOCAL ROLE sms_accept"))
        for stmt, constraint in (
            ("INSERT INTO sys_config(key,value) VALUES ('test_send_max','1')",
             "ck_sys_config_retired_send"),
            ("UPDATE sms_batch SET status='queued' WHERE is_test",
             "ck_batch_retired_send_terminal"),
            ("UPDATE outbox_event SET state='pending' WHERE aggregate_id='dispatch_imports'",
             "ck_outbox_retired_import_closed"),
        ):
            with pytest.raises(Exception, match=constraint):
                async with db.begin_nested():
                    await db.execute(text(stmt))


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
                "d132_steps": (await connection.execute(text(
                    "SELECT * FROM notify_migration_substeps ORDER BY step_no"
                ))).all(),
                "lease_totals": await lease_totals(connection),
                "failure_totals": await failure_totals(connection),
            }

    before = await snapshot()
    assert before["version"] == HEAD_REVISION
    assert len(before["d132_steps"]) == 51
    assert before["lease_rows"] == 2
    assert before["failure_totals"] == {("finalize", "db_deadlock"): 2}
    with pytest.raises(RuntimeError, match="D132 downgrade forbidden"):
        await asyncio.to_thread(command.downgrade, config, "base")
    assert await snapshot() == before


async def test_outbox_completed_cleanup_uses_partial_index_and_composite_cursor(
    engines: tuple[AsyncEngine, AsyncEngine],
) -> None:
    owner, runtime = engines
    repo = repository(runtime)
    shared_ts = CUTOFF - timedelta(days=40)
    older_ts = CUTOFF - timedelta(days=45)
    recent_ts = CUTOFF - timedelta(days=5)
    ids = sorted(uuid4() for _ in range(5))
    specs = [
        (ids[0], older_ts, "completed"),
        (ids[1], shared_ts, "completed"),
        (ids[2], shared_ts, "completed"),
        (ids[3], recent_ts, "completed"),
        (ids[4], older_ts, "dead"),
    ]
    try:
        async with owner.begin() as connection:
            for event_id, completed_at, state in specs:
                batch_no = event_id.hex
                await connection.execute(
                    text("""
                        INSERT INTO outbox_event(
                          id, dedup_key, event_type, aggregate_type, aggregate_id,
                          task_name, queue, args, state, completed_at, created_at
                        ) VALUES (
                          :id, :dedup_key, 'batch.ready', 'sms_batch', :batch_no,
                          'app.tasks.send.process_batch', 'realtime',
                          CAST(:args AS jsonb),
                          :state, :completed_at, :completed_at
                        )
                    """),
                    {
                        "id": event_id,
                        "dedup_key": f"batch.ready:{batch_no}",
                        "batch_no": batch_no,
                        "args": f'["{batch_no}"]',
                        "state": state,
                        "completed_at": completed_at,
                    },
                )
            await connection.execute(text("SET LOCAL enable_seqscan = off"))
            plan_json = (
                await connection.execute(
                    text("""
                        EXPLAIN (FORMAT JSON)
                        SELECT p.completed_at, p.id
                        FROM outbox_event p
                        WHERE p.state='completed'
                          AND p.completed_at IS NOT NULL
                          AND p.completed_at < CAST(:cutoff AS timestamptz) - interval '30 days'
                        ORDER BY p.completed_at, p.id
                        LIMIT 2
                    """),
                    {"cutoff": CUTOFF},
                )
            ).scalar_one()
            assert "idx_outbox_completed_cleanup" in str(plan_json)

        cursor = None
        removed = 0
        for _ in range(4):
            page = await repo.cleanup_page(
                "outbox",
                LifecyclePolicy(90, 90, 30),
                cutoff=CUTOFF,
                cursor=cursor,
                limit=2,
            )
            removed += page.affected
            cursor = page.cursor
            if page.affected == 0:
                break
        assert removed == 3
        async with owner.connect() as connection:
            remaining = set(
                (
                    await connection.execute(
                        text("SELECT id FROM outbox_event WHERE id=ANY(:ids)"),
                        {"ids": ids},
                    )
                ).scalars()
            )
        assert remaining == {ids[3], ids[4]}
    finally:
        async with owner.begin() as connection:
            await connection.execute(
                text("DELETE FROM outbox_event WHERE id=ANY(:ids)"),
                {"ids": ids},
            )


async def test_usage_chunk_allocation_compacts_completed_unknown_and_null_reservation(
    engines: tuple[AsyncEngine, AsyncEngine],
) -> None:
    owner, runtime = engines
    repo = repository(runtime)
    cutoff = datetime(2026, 7, 1, tzinfo=UTC)
    old_created = cutoff - timedelta(days=95)
    recent_created = cutoff - timedelta(days=10)
    old_date = (cutoff - timedelta(days=95)).date()
    batch_unknown = uuid4().hex
    batch_null_old = uuid4().hex
    batch_null_recent = uuid4().hex
    reservation_id = uuid4()
    created_batches: list[int] = []
    created_users: list[int] = []
    resolution_id: int | None = None
    try:
        async with owner.begin() as connection:
            for idx in range(2):
                uid = (
                    await connection.execute(
                        text("""
                            INSERT INTO user_account(
                              display_name, dept, role, status
                            ) VALUES (:name, '平台部', 'admin', 1)
                            RETURNING id
                        """),
                        {"name": f"u-{uuid4().hex[:8]}-{idx}"},
                    )
                ).scalar_one()
                created_users.append(int(uid))
            b_unk = int(
                (
                    await connection.execute(
                        text("""
                            INSERT INTO sms_batch(
                              batch_no, channel, dept, content, display_content_enc,
                              send_content_enc, status, total, created_at
                            ) VALUES (
                              :no, 'web', '平台部', '[encrypted]', :c, :c,
                              'completed_unknown', 1, :created
                            ) RETURNING id
                        """),
                        {"no": batch_unknown, "c": b"cipher", "created": old_created},
                    )
                ).scalar_one()
            )
            b_null_old = int(
                (
                    await connection.execute(
                        text("""
                            INSERT INTO sms_batch(
                              batch_no, channel, dept, content, display_content_enc,
                              send_content_enc, status, total, created_at
                            ) VALUES (
                              :no, 'web', '平台部', '[encrypted]', :c, :c,
                              'completed', 1, :created
                            ) RETURNING id
                        """),
                        {"no": batch_null_old, "c": b"cipher", "created": old_created},
                    )
                ).scalar_one()
            )
            b_null_recent = int(
                (
                    await connection.execute(
                        text("""
                            INSERT INTO sms_batch(
                              batch_no, channel, dept, content, display_content_enc,
                              send_content_enc, status, total, created_at
                            ) VALUES (
                              :no, 'web', '平台部', '[encrypted]', :c, :c,
                              'completed', 1, :created
                            ) RETURNING id
                        """),
                        {"no": batch_null_recent, "c": b"cipher", "created": recent_created},
                    )
                ).scalar_one()
            )
            created_batches.extend([b_unk, b_null_old, b_null_recent])
            await connection.execute(
                text("""
                    INSERT INTO usage_reservation(
                      id, request_key, app_id, dept, category, usage_date, state,
                      quota_cost, committed_at
                    ) VALUES (
                      :id, :req_key, 0, '平台部', 'notice', :usage_date, 'committed',
                      1, :created
                    )
                """),
                {
                    "id": reservation_id,
                    "req_key": f"legacy:batch:{batch_unknown}",
                    "usage_date": old_date,
                    "created": old_created,
                },
            )
            c_unk = int(
                (
                    await connection.execute(
                        text("""
                            INSERT INTO sms_chunk(
                              batch_id, chunk_no, custom_id, phone_count, status
                            ) VALUES (:b, 1, :cid, 1, 'unknown_terminal') RETURNING id
                        """),
                        {"b": b_unk, "cid": uuid4().hex},
                    )
                ).scalar_one()
            )
            c_null_old = int(
                (
                    await connection.execute(
                        text("""
                            INSERT INTO sms_chunk(
                              batch_id, chunk_no, custom_id, phone_count, status
                            ) VALUES (:b, 1, :cid, 1, 'submitted') RETURNING id
                        """),
                        {"b": b_null_old, "cid": uuid4().hex},
                    )
                ).scalar_one()
            )
            c_null_recent = int(
                (
                    await connection.execute(
                        text("""
                            INSERT INTO sms_chunk(
                              batch_id, chunk_no, custom_id, phone_count, status
                            ) VALUES (:b, 1, :cid, 1, 'submitted') RETURNING id
                        """),
                        {"b": b_null_recent, "cid": uuid4().hex},
                    )
                ).scalar_one()
            )
            await connection.execute(
                text("""
                    INSERT INTO usage_chunk_allocation(
                      chunk_id, batch_id, reservation_id, recipient_count, segment_count
                    ) VALUES
                      (:c_unk, :b_unk, :res, 1, 1),
                      (:c_old, :b_old, NULL, 1, 1),
                      (:c_rec, :b_rec, NULL, 1, 1)
                """),
                {
                    "c_unk": c_unk,
                    "b_unk": b_unk,
                    "res": reservation_id,
                    "c_old": c_null_old,
                    "b_old": b_null_old,
                    "c_rec": c_null_recent,
                    "b_rec": b_null_recent,
                },
            )
            resolution_id = int(
                (
                    await connection.execute(
                        text("""
                            INSERT INTO sms_uncertain_resolution(
                              chunk_id, batch_id, action, state, proposer_account_id
                            ) VALUES (:c, :b, 'keep_unknown', 'proposed', :p)
                            RETURNING id
                        """),
                        {"c": c_unk, "b": b_unk, "p": created_users[0]},
                    )
                ).scalar_one()
            )

        # 未闭环的 completed_unknown 保留；过期的 NULL reservation 分配被清理，近期 NULL 分配保留。
        first_page = await repo.cleanup_page(
            "usage_chunk_allocations",
            LifecyclePolicy(90, 90, 30, 90),
            cutoff=cutoff,
            cursor=None,
            limit=10,
        )
        assert first_page.affected == 1
        async with owner.begin() as connection:
            remaining_chunks = set(
                (
                    await connection.execute(
                        text(
                            "SELECT chunk_id FROM usage_chunk_allocation "
                            "WHERE batch_id=ANY(:batches)"
                        ),
                        {"batches": created_batches},
                    )
                ).scalars()
            )
            assert remaining_chunks == {c_unk, c_null_recent}
            await connection.execute(
                text("""
                    UPDATE sms_uncertain_resolution
                    SET state='closed',
                        confirmer_account_id=:confirmer,
                        confirmed_at=:confirmed_at
                    WHERE id=:id
                """),
                {
                    "confirmer": created_users[1],
                    "confirmed_at": old_created,
                    "id": resolution_id,
                },
            )

        second_page = await repo.cleanup_page(
            "usage_chunk_allocations",
            LifecyclePolicy(90, 90, 30, 90),
            cutoff=cutoff,
            cursor=None,
            limit=10,
        )
        assert second_page.affected == 1
        usage_page = await repo.cleanup_page(
            "usage",
            LifecyclePolicy(90, 90, 30, 90),
            cutoff=cutoff,
            cursor=None,
            limit=10,
        )
        assert usage_page.affected >= 1
        async with owner.connect() as connection:
            assert (
                await connection.execute(
                    text("SELECT count(*) FROM usage_reservation WHERE id=:id"),
                    {"id": reservation_id},
                )
            ).scalar_one() == 0
    finally:
        async with owner.begin() as connection:
            if created_batches:
                await connection.execute(
                    text("DELETE FROM usage_chunk_allocation WHERE batch_id=ANY(:b)"),
                    {"b": created_batches},
                )
                if resolution_id is not None:
                    await connection.execute(
                        text("DELETE FROM sms_uncertain_resolution WHERE id=:id"),
                        {"id": resolution_id},
                    )
                await connection.execute(
                    text("DELETE FROM sms_chunk WHERE batch_id=ANY(:b)"),
                    {"b": created_batches},
                )
                await connection.execute(
                    text("DELETE FROM sms_batch WHERE id=ANY(:b)"),
                    {"b": created_batches},
                )
            await connection.execute(
                text("DELETE FROM usage_reservation WHERE id=:id"),
                {"id": reservation_id},
            )
            if created_users:
                await connection.execute(
                    text("DELETE FROM user_account WHERE id=ANY(:u)"),
                    {"u": created_users},
                )


@pytest.mark.concurrency
async def test_reconcile_send_inflight_app_locks_balance_before_reading_reservations(
    engines: tuple[AsyncEngine, AsyncEngine],
) -> None:
    owner, runtime = engines
    app_id: int | None = None
    try:
        async with owner.begin() as connection:
            app_id = int(
                (
                    await connection.execute(
                        text("""
                            INSERT INTO app(
                              name, api_key_hash, api_key_prefix, dept, created_by
                            ) VALUES (:name, :hash, :prefix, '平台部', 'seed')
                            RETURNING id
                        """),
                        {
                            "name": f"inflight-{uuid4().hex[:10]}",
                            "hash": uuid4().hex * 2,
                            "prefix": uuid4().hex[:8],
                        },
                    )
                ).scalar_one()
            )
            # 无 balance 且无活动预留时返回 matched 且不建多余行。
            assert (
                await connection.execute(
                    text("SELECT reconcile_send_inflight_app(:app_id)"),
                    {"app_id": app_id},
                )
            ).scalar_one() == "matched"
            assert (
                await connection.execute(
                    text("SELECT count(*) FROM send_inflight_balance WHERE app_id=:app_id"),
                    {"app_id": app_id},
                )
            ).scalar_one() == 0

            await connection.execute(
                text("""
                    INSERT INTO send_inflight_balance(app_id, reserved_chunks)
                    VALUES (:app_id, 2)
                """),
                {"app_id": app_id},
            )
            await connection.execute(
                text("""
                    INSERT INTO send_inflight_reservation(
                      app_id, reserved_chunks, state, generation, expires_at
                    ) VALUES (:app_id, 2, 'reserved', 1, now() + interval '10 minutes')
                """),
                {"app_id": app_id},
            )

        reconcile_entered = asyncio.Event()
        reconcile_pid: list[int] = []

        async def run_reconcile() -> str:
            async with runtime.begin() as conn:
                reconcile_pid.append(
                    int((await conn.execute(text("SELECT pg_backend_pid()"))).scalar_one())
                )
                reconcile_entered.set()
                return str(
                    (
                        await conn.execute(
                            text("SELECT reconcile_send_inflight_app(:app_id)"),
                            {"app_id": app_id},
                        )
                    ).scalar_one()
                )

        async with owner.begin() as online_tx:
            await online_tx.execute(
                text("SELECT app_id FROM send_inflight_balance WHERE app_id=:app_id FOR UPDATE"),
                {"app_id": app_id},
            )
            reconcile_task = asyncio.create_task(run_reconcile())
            await asyncio.wait_for(reconcile_entered.wait(), timeout=3)
            async with asyncio.timeout(3), owner.connect() as observer:
                while not (
                    await observer.execute(
                        text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"),
                        {"pid": reconcile_pid[0]},
                    )
                ).scalar_one():
                    assert not reconcile_task.done()
                    await asyncio.sleep(0.01)
            # 在线事务在持锁期间新增预留并推进 balance 到 5 后提交。
            await online_tx.execute(
                text("""
                    INSERT INTO send_inflight_reservation(
                      app_id, reserved_chunks, state, generation, expires_at
                    ) VALUES (:app_id, 3, 'reserved', 1, now() + interval '10 minutes')
                """),
                {"app_id": app_id},
            )
            await online_tx.execute(
                text("""
                    UPDATE send_inflight_balance
                    SET reserved_chunks = 5, updated_at = now()
                    WHERE app_id = :app_id
                """),
                {"app_id": app_id},
            )

        assert await asyncio.wait_for(reconcile_task, timeout=3) == "matched"
        async with owner.connect() as connection:
            assert (
                await connection.execute(
                    text("SELECT reserved_chunks FROM send_inflight_balance WHERE app_id=:app_id"),
                    {"app_id": app_id},
                )
            ).scalar_one() == 5
    finally:
        if app_id is not None:
            async with owner.begin() as connection:
                await connection.execute(text("SET CONSTRAINTS ALL DEFERRED"))
                await connection.execute(
                    text("DELETE FROM send_inflight_reconcile_fact WHERE app_id=:app_id"),
                    {"app_id": app_id},
                )
                await connection.execute(
                    text("DELETE FROM send_inflight_reservation WHERE app_id=:app_id"),
                    {"app_id": app_id},
                )
                await connection.execute(
                    text("DELETE FROM send_inflight_balance WHERE app_id=:app_id"),
                    {"app_id": app_id},
                )
                await connection.execute(
                    text("DELETE FROM app WHERE id=:app_id"),
                    {"app_id": app_id},
                )


async def test_custom_id_char32_cast_hits_unique_index(
    engines: tuple[AsyncEngine, AsyncEngine],
) -> None:
    owner, _ = engines
    batch_no = uuid4().hex
    custom_id = uuid4().hex
    batch_id: int | None = None
    raw_id: int | None = None
    try:
        async with owner.begin() as connection:
            batch_id = int(
                (
                    await connection.execute(
                        text("""
                            INSERT INTO sms_batch(
                              batch_no, channel, dept, content, display_content_enc,
                              send_content_enc, status, total
                            ) VALUES (:no, 'web', '平台部', '[encrypted]', :c, :c, 'completed', 1)
                            RETURNING id
                        """),
                        {"no": batch_no, "c": b"cipher"},
                    )
                ).scalar_one()
            )
            await connection.execute(
                text("""
                    INSERT INTO sms_chunk(batch_id, chunk_no, custom_id, phone_count, status)
                    VALUES (:b, 1, :cid, 1, 'submitted')
                """),
                {"b": batch_id, "cid": custom_id},
            )
            raw_id = int(
                (
                    await connection.execute(
                        text("""
                            INSERT INTO raw_vendor_log(
                              source, payload_enc, payload_sha256, key_version, custom_ids
                            ) VALUES (
                              'report', :enc, :sha, 1, ARRAY[CAST(:cid AS text)]
                            ) RETURNING id
                        """),
                        {"enc": b"cipher", "sha": "a" * 64, "cid": custom_id},
                    )
                ).scalar_one()
            )
            await connection.execute(text("SET LOCAL enable_seqscan = off"))
            plan_single = (
                await connection.execute(
                    text("""
                        EXPLAIN (FORMAT JSON)
                        SELECT 1 FROM sms_chunk c
                        WHERE c.custom_id = CAST(:cid AS char(32))
                    """),
                    {"cid": custom_id},
                )
            ).scalar_one()
            plan_array = (
                await connection.execute(
                    text("""
                        EXPLAIN (FORMAT JSON)
                        SELECT trim(custom_id) AS custom_id
                        FROM sms_chunk
                        WHERE custom_id = ANY(CAST(:cids AS char(32)[]))
                    """),
                    {"cids": [custom_id]},
                )
            ).scalar_one()
            assert "sms_chunk_custom_id_key" in str(plan_single)
            assert "sms_chunk_custom_id_key" in str(plan_array)
    finally:
        async with owner.begin() as connection:
            if raw_id is not None:
                await connection.execute(
                    text("DELETE FROM raw_vendor_log WHERE id=:id"),
                    {"id": raw_id},
                )
            if batch_id is not None:
                await connection.execute(
                    text("DELETE FROM sms_chunk WHERE batch_id=:id"),
                    {"id": batch_id},
                )
                await connection.execute(
                    text("DELETE FROM sms_batch WHERE id=:id"),
                    {"id": batch_id},
                )
