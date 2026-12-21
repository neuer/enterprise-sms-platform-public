"""双头预热时两个 API 实例观测到同一状态变化，必须可写入 log-sink。"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import text

from app.services.send_admission import SendAdmissionFacts
from app.services.send_admission_repository import SqlSendAdmissionRepository


@pytest.mark.skipif(
    "OUTBOX_POSTGRES_DSN" not in os.environ, reason="requires isolated migrated PostgreSQL"
)
@pytest.mark.asyncio
async def test_log_sink_transition_binds_varchar_consistently() -> None:
    assert os.environ.get("SMS_ISOLATED_TEST_DATABASE")
    repository = SqlSendAdmissionRepository(
        cast(Any, SimpleNamespace(database_url=os.environ["OUTBOX_POSTGRES_DSN"]))
    )
    for _ in range(2):
        await repository.record_transition(
            previous="closed",
            state="degraded",
            reason="recovery_hold",
            version=23,
            facts=SendAdmissionFacts(0, 0, 0, 0, 0, False, False, 0),
        )
    async with repository._engine().connect() as db:
        rows = (
            await db.execute(
                text("""SELECT level,channels FROM alert_log WHERE
          dedup_key='send_admission:degraded:recovery_hold'""")
            )
        ).all()
        assert rows == [("warn", "log-sink")]


@pytest.mark.skipif(
    "OUTBOX_POSTGRES_DSN" not in os.environ, reason="requires isolated migrated PostgreSQL"
)
@pytest.mark.asyncio
async def test_outbox_hint_only_after_commit() -> None:
    import asyncio
    from uuid import uuid4

    from app.core.correlation import correlation_scope
    from app.core.runtime_resources import database_engine
    from app.services.outbox import OutboxEventSpec
    from app.services.outbox_repository import enqueue_outbox
    from app.services.outbox_wakeup import listen

    assert os.environ.get("SMS_ISOLATED_TEST_DATABASE")
    engine = database_engine(os.environ["OUTBOX_POSTGRES_DSN"], component="background")
    wake = asyncio.Event()
    ready = asyncio.Event()
    listener = asyncio.create_task(listen(engine, wake, ready))
    number = uuid4().hex
    spec = OutboxEventSpec(
        event_type="batch.ready",
        aggregate_type="sms_batch",
        aggregate_id=number,
        task_name="app.tasks.send.process_batch",
        queue="realtime",
        args=(number,),
        dedup_key=f"batch.ready:{number}",
    )
    try:
        await asyncio.wait_for(ready.wait(), 5)
        async with engine.begin() as db:
            await db.execute(text("SELECT pg_notify('sms_outbox_ready','not-empty')"))
        with correlation_scope():
            async with engine.connect() as db:
                await enqueue_outbox(db, spec)
                await db.rollback()
                await asyncio.sleep(0.1)
                assert not wake.is_set()
                await enqueue_outbox(db, spec)
                assert not wake.is_set()
                await db.commit()
                await asyncio.wait_for(wake.wait(), 2)
                assert (
                    await db.scalar(
                        text("SELECT state FROM outbox_event WHERE dedup_key=:k"),
                        {"k": spec.dedup_key},
                    )
                    == "pending"
                )
    finally:
        listener.cancel()
        with pytest.raises(asyncio.CancelledError):
            await listener
        assert not ready.is_set()
        async with engine.begin() as db:
            await db.execute(
                text("DELETE FROM outbox_event WHERE dedup_key=:k"), {"k": spec.dedup_key}
            )
