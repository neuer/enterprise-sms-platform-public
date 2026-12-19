from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.services.reconcile_repository import SqlRecoveryRepository
from app.services.report_repository import SqlReportRepository
from app.services.uncertain_repository import SqlUncertainRepository
from app.tasks.send import FinalizeKind, SubmitOutcome, submit_outcome_from_finalize
from tests.integration.vendor_finalize_fixtures import (
    _cleanup,
    _insert_app,
    _prepare_db,
    _report,
    _seed_chunk,
    _settings,
    _snapshot,
    _store,
)
from tests.support.crypto_fixtures import make_crypto

pytestmark = pytest.mark.skipif(
    "OUTBOX_POSTGRES_DSN" not in os.environ,
    reason="requires isolated migrated PostgreSQL",
)

_BACKEND_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("report_status", [1, 2])
@pytest.mark.parametrize("early", [False, True])
async def test_report_and_finalize_converge_and_duplicate_repairs_projection(
    report_status: int,
    early: bool,
) -> None:
    from datetime import UTC, datetime

    database_url = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
    engine = create_async_engine(database_url)
    nonce = uuid4().hex
    event_key = nonce + uuid4().hex
    app_id, batch_id, chunk_id = None, 0, 0
    try:
        await _prepare_db(engine)
        app_id = await _insert_app(engine, nonce)
        batch_id, chunk_id = await _seed_chunk(engine, app_id=app_id, nonce=nonce, index=91)
        store = _store(database_url)
        reports = SqlReportRepository(_settings(database_url))
        attempt = await store.begin_vendor_invoke(
            chunk_id, vendor_id="zhihui", adapter_id="zhihui", reason="primary"
        )
        report = _report(
            make_crypto(b"v"),
            event_key=event_key,
            custom_id=f"{nonce[:24]}{91:08d}",
            status=report_status,
            event_time=datetime.now(UTC),
        )
        release, entered = asyncio.Event(), asyncio.Event()

        async def finalize() -> Any:
            entered.set()
            await release.wait()
            return await store.finalize_vendor_attempt(
                attempt.id,
                chunk_id,
                expected_generation=attempt.generation,
                result="submitted",
                vendor_task_id="synthetic-task",
            )

        task = asyncio.create_task(finalize())
        await entered.wait()
        if early:
            applied = await reports.apply_report(1, report)
            assert applied is not None and applied.changed
        release.set()
        assert (await task).kind is FinalizeKind.APPLIED
        if not early:
            applied = await reports.apply_report(1, report)
            assert applied is not None and applied.changed
        expected = "delivered" if report_status == 1 else "failed"
        state = await _snapshot(engine, chunk_id)
        assert (state["outcome"], state["chunk_status"], state["message_status"]) == (
            "submitted",
            "submitted",
            expected,
        )
        # 模拟历史无条件提交写造成的矛盾，原事件重放必须修复且不新增事实。
        async with engine.begin() as connection:
            await connection.execute(
                text("UPDATE sms_message SET status='sent' WHERE chunk_id=:id"), {"id": chunk_id}
            )
        repaired = await reports.apply_report(1, report)
        assert repaired is not None and repaired.changed
        assert (await _snapshot(engine, chunk_id))["message_status"] == expected
        replay = await reports.apply_report(1, report)
        assert replay is not None and not replay.changed
        # 超时路径也必须恢复同一可信事实，不能把矛盾 sent 降为 unknown。
        async with engine.begin() as connection:
            await connection.execute(
                text("UPDATE sms_message SET status='sent' WHERE chunk_id=:id"), {"id": chunk_id}
            )
            await connection.execute(
                text("UPDATE sms_chunk SET submitted_at=now()-interval '72 hours' WHERE id=:id"),
                {"id": chunk_id},
            )
        await reports.expire_due_reports(
            timeout_hours=48,
            batch_limit=10,
            message_limit_per_batch=20,
            max_round_seconds=10,
            statement_timeout_ms=5000,
            lock_timeout_ms=1000,
        )
        assert (await _snapshot(engine, chunk_id))["message_status"] == expected
        async with engine.connect() as connection:
            row = (
                await connection.execute(
                    text("SELECT status,delivered,failed,unknown_cnt FROM sms_batch WHERE id=:id"),
                    {"id": batch_id},
                )
            ).one()
            assert row == ("completed", int(report_status == 1), int(report_status == 2), 0)
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                text("DELETE FROM report_event_projection WHERE event_key=:key"), {"key": event_key}
            )
            await connection.execute(
                text("DELETE FROM callback_report_event WHERE batch_id=:id"), {"id": batch_id}
            )
        await _cleanup(
            engine,
            app_id=app_id,
            batch_ids=[batch_id] if batch_id else [],
            chunk_ids=[chunk_id] if chunk_id else [],
        )
        async with engine.begin() as connection:
            await connection.execute(
                text("DELETE FROM report_event WHERE event_key=:key"), {"key": event_key}
            )
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_count", [7, 8, 9])
@pytest.mark.parametrize("vendor_code", [1011, 10010])
async def test_delayed_budget_is_atomic_and_reports_actual_result(
    retry_count: int,
    vendor_code: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
    engine = create_async_engine(database_url)
    nonce = uuid4().hex
    app_id, batch_id, chunk_id = None, 0, 0
    enqueued: list[int] = []

    async def enqueue(chunk: int, _lane: str, _countdown: int) -> None:
        enqueued.append(chunk)

    try:
        await _prepare_db(engine)
        app_id = await _insert_app(engine, nonce)
        batch_id, chunk_id = await _seed_chunk(engine, app_id=app_id, nonce=nonce, index=92)
        async with engine.begin() as connection:
            await connection.execute(
                text("UPDATE sms_chunk SET retry_count=:count WHERE id=:id"),
                {"id": chunk_id, "count": retry_count},
            )
        store = _store(database_url)
        monkeypatch.setattr(store, "_enqueue_retry", enqueue)
        attempt = await store.begin_vendor_invoke(
            chunk_id, vendor_id="zhihui", adapter_id="zhihui", reason="primary"
        )
        for index in range(2):
            report = await store.finalize_vendor_attempt(
                attempt.id,
                chunk_id,
                expected_generation=attempt.generation,
                result="delayed",
                vendor_code=vendor_code,
                retry_delay_s=300,
            )
            assert report.kind is (
                FinalizeKind.APPLIED if index == 0 else FinalizeKind.ALREADY_FINALIZED_SAME_RESULT
            )
            expected = SubmitOutcome.DELAYED if retry_count < 8 else SubmitOutcome.FAILED
            assert submit_outcome_from_finalize(report, SubmitOutcome.DELAYED) is expected
        reloaded = await store.load_authoritative_next_action(
            chunk_id, attempt_id=attempt.id, expected_generation=attempt.generation
        )
        assert reloaded is not None
        assert submit_outcome_from_finalize(reloaded, SubmitOutcome.DELAYED) is expected
        state = await _snapshot(engine, chunk_id)
        if retry_count < 8:
            assert state["chunk_status"] == "retrying"
            assert enqueued == [chunk_id]
        else:
            assert state["outcome"] == state["chunk_status"] == state["message_status"] == "failed"
            assert not enqueued
            async with engine.connect() as connection:
                row = (
                    await connection.execute(
                        text("SELECT status,failed FROM sms_batch WHERE id=:id"), {"id": batch_id}
                    )
                ).one()
                assert row == ("completed", 1)
    finally:
        await _cleanup(
            engine,
            app_id=app_id,
            batch_ids=[batch_id] if batch_id else [],
            chunk_ids=[chunk_id] if chunk_id else [],
        )
        await engine.dispose()


def child_finalize() -> None:
    """独立进程调用原子终结，供父进程在锁等待中 SIGKILL。"""

    Path(os.environ["SMS_FINALIZE_READY"]).write_text("ready", encoding="utf-8")

    async def _run() -> None:
        database_url = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
        report = await _store(database_url).finalize_vendor_attempt(
            int(os.environ["SMS_FINALIZE_ATTEMPT_ID"]),
            int(os.environ["SMS_FINALIZE_CHUNK_ID"]),
            expected_generation=int(os.environ["SMS_FINALIZE_GENERATION"]),
            result="submitted",
            vendor_task_id="task-kill",
        )
        raise AssertionError(f"killed child must not commit {report.kind}")

    asyncio.run(_run())


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["submitted", "attempt", "failed", "reconciled", "report"])
async def test_send_state_updates_never_touch_another_batch_with_the_same_chunk(
    path: str,
) -> None:
    from datetime import UTC, datetime

    database_url = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
    engine = create_async_engine(database_url)
    nonce = uuid4().hex
    event_key = nonce + uuid4().hex
    app_id = None
    batches: list[int] = []
    chunks: list[int] = []
    try:
        await _prepare_db(engine)
        app_id = await _insert_app(engine, nonce)
        for index in (1, 2):
            batch_id, chunk_id = await _seed_chunk(
                engine,
                app_id=app_id,
                nonce=nonce,
                index=index,
                status="uncertain" if path == "reconciled" else "submitting",
            )
            batches.append(batch_id)
            chunks.append(chunk_id)
        async with engine.begin() as connection:
            await connection.execute(
                text("UPDATE sms_message SET chunk_id=:chunk WHERE batch_id=:other"),
                {"chunk": chunks[0], "other": batches[1]},
            )
        store = _store(database_url)
        if path == "attempt":
            attempt = await store.begin_vendor_invoke(
                chunks[0], vendor_id="zhihui", adapter_id="zhihui", reason="primary"
            )
            report = await store.finalize_vendor_attempt(
                attempt.id,
                chunks[0],
                expected_generation=attempt.generation,
                result="submitted",
                vendor_task_id="accepted",
            )
            assert report.kind is FinalizeKind.APPLIED
        elif path == "reconciled":
            await SqlUncertainRepository(_settings(database_url)).resolve_submitted(
                chunks[0], "b" * 64
            )
        elif path == "failed":
            await store.mark_failed(chunks[0], 1002, "rejected")
        else:
            await store.mark_submitted(chunks[0], "submitted")
        expected = "failed" if path == "failed" else "sent"
        if path == "report":
            reports = SqlReportRepository(_settings(database_url))
            applied = await reports.apply_report(
                1,
                _report(
                    make_crypto(b"v"),
                    event_key=event_key,
                    custom_id=f"{nonce[:24]}{1:08d}",
                    status=1,
                    event_time=datetime.now(UTC),
                ),
            )
            assert applied is not None and applied.changed
            expected = "delivered"
        async with engine.connect() as connection:
            rows = await connection.execute(
                text("SELECT batch_id,status FROM sms_message WHERE chunk_id=:chunk"),
                {"chunk": chunks[0]},
            )
            assert dict(rows.tuples().all()) == {batches[0]: expected, batches[1]: "pending"}
    finally:
        if path == "report" and batches:
            async with engine.begin() as connection:
                await connection.execute(
                    text("DELETE FROM report_event_projection WHERE event_key=:key"),
                    {"key": event_key},
                )
                await connection.execute(
                    text("DELETE FROM callback_report_event WHERE batch_id=:id"), {"id": batches[0]}
                )
        await _cleanup(engine, app_id=app_id, batch_ids=batches, chunk_ids=chunks)
        if path == "report":
            async with engine.begin() as connection:
                await connection.execute(
                    text("DELETE FROM report_event WHERE event_key=:key"), {"key": event_key}
                )
        await engine.dispose()


@pytest.mark.asyncio
async def test_finalize_submitted_is_atomic_on_postgres() -> None:
    database_url = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
    engine = create_async_engine(database_url)
    nonce = uuid4().hex
    app_id: int | None = None
    batch_ids: list[int] = []
    chunk_ids: list[int] = []
    try:
        await _prepare_db(engine)
        app_id = await _insert_app(engine, nonce)
        batch_id, chunk_id = await _seed_chunk(engine, app_id=app_id, nonce=nonce, index=1)
        batch_ids.append(batch_id)
        chunk_ids.append(chunk_id)
        store = _store(database_url)
        attempt = await store.begin_vendor_invoke(
            chunk_id, vendor_id="zhihui", adapter_id="zhihui", reason="primary"
        )
        report = await store.finalize_vendor_attempt(
            attempt.id,
            chunk_id,
            expected_generation=attempt.generation,
            result="submitted",
            vendor_task_id="task-ok",
        )
        assert report.kind is FinalizeKind.APPLIED
        state = await _snapshot(engine, chunk_id)
        assert state["outcome"] == "submitted"
        assert state["chunk_status"] == "submitted"
        assert state["message_status"] == "sent"
        assert state["vendor_task_id"] is not None
        with pytest.raises(RuntimeError, match="blocked by terminal chunk"):
            await store.begin_vendor_invoke(
                chunk_id, vendor_id="secondary", adapter_id="zhihui", reason="failover"
            )

        batch_id, stuck_id = await _seed_chunk(engine, app_id=app_id, nonce=nonce, index=2)
        batch_ids.append(batch_id)
        chunk_ids.append(stuck_id)
        stuck = await store.begin_vendor_invoke(
            stuck_id, vendor_id="zhihui", adapter_id="zhihui", reason="primary"
        )
        async with engine.begin() as connection:
            await connection.execute(
                text("UPDATE sms_chunk SET status='failed' WHERE id=:id"),
                {"id": stuck_id},
            )
        lost = await store.finalize_vendor_attempt(
            stuck.id,
            stuck_id,
            expected_generation=stuck.generation,
            result="submitted",
            vendor_task_id="task-lost",
        )
        assert lost.kind is FinalizeKind.LOST_CAS
        stuck_state = await _snapshot(engine, stuck_id)
        assert stuck_state["outcome"] == "invoking"
        assert stuck_state["chunk_status"] == "failed"
        assert stuck_state["message_status"] == "pending"
    finally:
        await _cleanup(engine, app_id=app_id, batch_ids=batch_ids, chunk_ids=chunk_ids)
        await engine.dispose()


@pytest.mark.asyncio
async def test_finalize_uncertain_and_rejects_on_postgres() -> None:
    database_url = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
    engine = create_async_engine(database_url)
    nonce = uuid4().hex
    app_id: int | None = None
    batch_ids: list[int] = []
    chunk_ids: list[int] = []
    try:
        await _prepare_db(engine)
        app_id = await _insert_app(engine, nonce)
        store = _store(database_url)

        batch_id, uncertain_id = await _seed_chunk(engine, app_id=app_id, nonce=nonce, index=1)
        batch_ids.append(batch_id)
        chunk_ids.append(uncertain_id)
        attempt = await store.begin_vendor_invoke(
            uncertain_id, vendor_id="zhihui", adapter_id="zhihui", reason="primary"
        )
        report = await store.finalize_vendor_attempt(
            attempt.id,
            uncertain_id,
            expected_generation=attempt.generation,
            result="uncertain",
        )
        assert report.kind is FinalizeKind.APPLIED
        state = await _snapshot(engine, uncertain_id)
        assert state["outcome"] == "uncertain"
        assert state["chunk_status"] == "uncertain"
        with pytest.raises(RuntimeError, match="blocked by terminal chunk"):
            await store.begin_vendor_invoke(
                uncertain_id, vendor_id="secondary", adapter_id="zhihui", reason="failover"
            )

        batch_id, safe_id = await _seed_chunk(engine, app_id=app_id, nonce=nonce, index=2)
        batch_ids.append(batch_id)
        chunk_ids.append(safe_id)
        attempt = await store.begin_vendor_invoke(
            safe_id, vendor_id="zhihui", adapter_id="zhihui", reason="primary"
        )
        report = await store.finalize_vendor_attempt(
            attempt.id,
            safe_id,
            expected_generation=attempt.generation,
            result="rejected",
            vendor_code=1002,
            safe_to_failover=True,
        )
        assert report.kind is FinalizeKind.APPLIED
        state = await _snapshot(engine, safe_id)
        assert state["outcome"] == "rejected"
        assert state["chunk_status"] == "failed"
        assert state["message_status"] == "failed"
        assert state["safe_to_failover"] is True
        with pytest.raises(RuntimeError, match="terminal|first-invoke"):
            await store.begin_vendor_invoke(
                safe_id, vendor_id="secondary", adapter_id="zhihui", reason="failover"
            )

        batch_id, unsafe_id = await _seed_chunk(engine, app_id=app_id, nonce=nonce, index=3)
        batch_ids.append(batch_id)
        chunk_ids.append(unsafe_id)
        attempt = await store.begin_vendor_invoke(
            unsafe_id, vendor_id="zhihui", adapter_id="zhihui", reason="primary"
        )
        report = await store.finalize_vendor_attempt(
            attempt.id,
            unsafe_id,
            expected_generation=attempt.generation,
            result="rejected",
            vendor_code=1001,
            safe_to_failover=False,
        )
        assert report.kind is FinalizeKind.APPLIED
        state = await _snapshot(engine, unsafe_id)
        assert state["outcome"] == "rejected"
        assert state["chunk_status"] == "failed"
        assert state["message_status"] == "failed"
    finally:
        await _cleanup(engine, app_id=app_id, batch_ids=batch_ids, chunk_ids=chunk_ids)
        await engine.dispose()


@pytest.mark.asyncio
async def test_reconcile_repairs_or_isolates_submitted_invoking_on_postgres() -> None:
    database_url = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
    engine = create_async_engine(database_url)
    nonce = uuid4().hex
    app_id: int | None = None
    batch_ids: list[int] = []
    chunk_ids: list[int] = []
    try:
        await _prepare_db(engine)
        app_id = await _insert_app(engine, nonce)
        store = _store(database_url)
        recovery = SqlRecoveryRepository(_settings(database_url))
        task_id = make_crypto(b"v").stable_hmac_fingerprint(
            b"task-repair", domain="vendor-task-id"
        )[1]

        proven_batch, proven_id = await _seed_chunk(
            engine,
            app_id=app_id,
            nonce=nonce,
            index=1,
            status="submitted",
            vendor_task_id=task_id,
            submitted_at=True,
            message_status="sent",
        )
        batch_ids.append(proven_batch)
        chunk_ids.append(proven_id)
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    INSERT INTO sms_vendor_attempt(
                      chunk_id,vendor_id,generation,outcome,adapter_id,
                      invoke_started_at
                    ) VALUES (
                      :chunk_id,'zhihui',1,'invoking','zhihui',
                      now()-interval '20 minutes'
                    )
                    """
                ),
                {"chunk_id": proven_id},
            )
            await connection.execute(
                text("UPDATE sms_chunk SET route_generation=1 WHERE id=:id"),
                {"id": proven_id},
            )

        unproven_batch, unproven_id = await _seed_chunk(
            engine,
            app_id=app_id,
            nonce=nonce,
            index=2,
            status="submitted",
            submitted_at=True,
            message_status="sent",
        )
        batch_ids.append(unproven_batch)
        chunk_ids.append(unproven_id)
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    INSERT INTO sms_vendor_attempt(
                      chunk_id,vendor_id,generation,outcome,adapter_id,
                      invoke_started_at
                    ) VALUES (
                      :chunk_id,'zhihui',1,'invoking','zhihui',
                      now()-interval '20 minutes'
                    )
                    """
                ),
                {"chunk_id": unproven_id},
            )
            await connection.execute(
                text("UPDATE sms_chunk SET route_generation=1 WHERE id=:id"),
                {"id": unproven_id},
            )

        fresh_batch, fresh_id = await _seed_chunk(engine, app_id=app_id, nonce=nonce, index=3)
        batch_ids.append(fresh_batch)
        chunk_ids.append(fresh_id)
        fresh = await store.begin_vendor_invoke(
            fresh_id, vendor_id="zhihui", adapter_id="zhihui", reason="primary"
        )

        stale_batch, stale_submit_id = await _seed_chunk(
            engine, app_id=app_id, nonce=nonce, index=4
        )
        batch_ids.append(stale_batch)
        chunk_ids.append(stale_submit_id)
        stale = await store.begin_vendor_invoke(
            stale_submit_id, vendor_id="zhihui", adapter_id="zhihui", reason="primary"
        )
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    UPDATE sms_vendor_attempt
                    SET invoke_started_at=now()-interval '16 minutes'
                    WHERE id=:id
                    """
                ),
                {"id": stale.id},
            )

        await recovery.stalled()

        proven = await _snapshot(engine, proven_id)
        assert proven["chunk_status"] == "submitted"
        assert proven["outcome"] == "submitted"

        unproven = await _snapshot(engine, unproven_id)
        assert unproven["chunk_status"] == "submitted"
        assert unproven["outcome"] == "inconsistent"
        with pytest.raises(RuntimeError, match="blocked by terminal chunk"):
            await store.begin_vendor_invoke(
                unproven_id, vendor_id="secondary", adapter_id="zhihui", reason="failover"
            )

        fresh_state = await _snapshot(engine, fresh_id)
        assert fresh_state["chunk_status"] == "submitting"
        assert fresh_state["outcome"] == "invoking"
        assert fresh_state["generation"] == fresh.generation

        stale_state = await _snapshot(engine, stale_submit_id)
        assert stale_state["chunk_status"] == "uncertain"
        assert stale_state["outcome"] == "uncertain"

        conflict = await store.finalize_vendor_attempt(
            fresh.id,
            fresh_id,
            expected_generation=fresh.generation,
            result="submitted",
            vendor_task_id="task-late",
        )
        assert conflict.kind is FinalizeKind.APPLIED
        late = await store.finalize_vendor_attempt(
            fresh.id,
            fresh_id,
            expected_generation=fresh.generation,
            result="submitted",
            vendor_task_id="task-late",
        )
        assert late.kind is FinalizeKind.ALREADY_FINALIZED_SAME_RESULT
        different = await store.finalize_vendor_attempt(
            fresh.id,
            fresh_id,
            expected_generation=fresh.generation,
            result="uncertain",
        )
        assert different.kind is FinalizeKind.FINALIZED_DIFFERENT_RESULT
        state = await _snapshot(engine, fresh_id)
        assert state["chunk_status"] == "submitted"
        assert state["outcome"] == "submitted"
    finally:
        await _cleanup(engine, app_id=app_id, batch_ids=batch_ids, chunk_ids=chunk_ids)
        await engine.dispose()


@pytest.mark.asyncio
async def test_two_finalizers_and_kill_before_commit_on_postgres(
    tmp_path: Path,
) -> None:
    database_url = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
    engine = create_async_engine(database_url)
    nonce = uuid4().hex
    app_id: int | None = None
    batch_ids: list[int] = []
    chunk_ids: list[int] = []
    try:
        await _prepare_db(engine)
        app_id = await _insert_app(engine, nonce)
        store = _store(database_url)

        race_batch, race_id = await _seed_chunk(engine, app_id=app_id, nonce=nonce, index=1)
        batch_ids.append(race_batch)
        chunk_ids.append(race_id)
        race = await store.begin_vendor_invoke(
            race_id, vendor_id="zhihui", adapter_id="zhihui", reason="primary"
        )
        first, second = await asyncio.gather(
            store.finalize_vendor_attempt(
                race.id,
                race_id,
                expected_generation=race.generation,
                result="submitted",
                vendor_task_id="task-race",
            ),
            store.finalize_vendor_attempt(
                race.id,
                race_id,
                expected_generation=race.generation,
                result="submitted",
                vendor_task_id="task-race",
            ),
        )
        kinds = {first.kind, second.kind}
        assert FinalizeKind.APPLIED in kinds
        assert kinds - {FinalizeKind.APPLIED} <= {FinalizeKind.ALREADY_FINALIZED_SAME_RESULT}
        state = await _snapshot(engine, race_id)
        assert state["chunk_status"] == "submitted"
        assert state["outcome"] == "submitted"
        async with engine.connect() as connection:
            attempt_count = (
                await connection.execute(
                    text(
                        """
                        SELECT count(*) FROM sms_vendor_attempt
                        WHERE chunk_id=:id
                          AND outcome IN ('submitted','uncertain','invoking')
                        """
                    ),
                    {"id": race_id},
                )
            ).scalar_one()
        assert int(attempt_count) == 1

        kill_batch, kill_id = await _seed_chunk(engine, app_id=app_id, nonce=nonce, index=2)
        batch_ids.append(kill_batch)
        chunk_ids.append(kill_id)
        kill_attempt = await store.begin_vendor_invoke(
            kill_id, vendor_id="zhihui", adapter_id="zhihui", reason="primary"
        )
        ready = tmp_path / "finalize-ready"
        proc: asyncio.subprocess.Process | None = None
        async with engine.connect() as locker:
            trans = await locker.begin()
            await locker.execute(
                text("SELECT id FROM sms_vendor_attempt WHERE id=:id FOR UPDATE"),
                {"id": kill_attempt.id},
            )
            child_env = os.environ.copy()
            child_env.update(
                {
                    "SMS_FINALIZE_ATTEMPT_ID": str(kill_attempt.id),
                    "SMS_FINALIZE_CHUNK_ID": str(kill_id),
                    "SMS_FINALIZE_GENERATION": str(kill_attempt.generation),
                    "SMS_FINALIZE_READY": str(ready),
                }
            )
            try:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-c",
                    (
                        "from tests.integration.test_vendor_attempt_finalize_postgres "
                        "import child_finalize; child_finalize()"
                    ),
                    cwd=str(_BACKEND_ROOT),
                    env=child_env,
                )
                for _ in range(200):
                    if ready.exists():
                        break
                    if proc.returncode is not None:
                        _stdout, stderr = await proc.communicate()
                        raise AssertionError(
                            f"finalize child exited early: {proc.returncode} {stderr!r}"
                        )
                    await asyncio.sleep(0.05)
                assert ready.exists()
                await asyncio.sleep(0.5)
                assert proc.returncode is None
                proc.send_signal(signal.SIGKILL)
                await proc.wait()
            finally:
                if proc is not None and proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            await trans.rollback()

        killed = await _snapshot(engine, kill_id)
        assert killed["chunk_status"] == "submitting"
        assert killed["outcome"] == "invoking"
        assert killed["message_status"] == "pending"
    finally:
        await _cleanup(engine, app_id=app_id, batch_ids=batch_ids, chunk_ids=chunk_ids)
        await engine.dispose()
