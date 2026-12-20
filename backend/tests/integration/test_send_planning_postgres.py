"""在 sms_send 角色下验证批量分片、定时领取与 Outbox 的原子性。"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.correlation import correlation_scope
from app.services import scheduling_repository
from app.services.outbox import OutboxContractConflict, OutboxEventSpec
from app.services.outbox_repository import enqueue_outbox
from app.services.scheduling_repository import SqlSchedulingRepository
from app.settings import Settings
from app.tasks.send_repository import ChunkControlRedis, SqlChunkStore
from tests.integration.pipeline_postgres_fixtures import split_env as split_env
from tests.support.crypto_fixtures import make_crypto

pytestmark = pytest.mark.skipif(
    "OUTBOX_POSTGRES_DSN" not in os.environ,
    reason="requires isolated migrated PostgreSQL",
)


class _SendTransactions:
    """同连接内的保存点模拟仓储事务；外层回滚所有合成数据。"""

    def __init__(self, connection: AsyncConnection) -> None:
        self.connection = connection

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[AsyncConnection]:
        async with self.connection.begin_nested():
            await self.connection.execute(text("SET LOCAL ROLE sms_send"))
            yield self.connection
            await self.connection.execute(text("RESET ROLE"))


def _store(connection: AsyncConnection, monkeypatch: pytest.MonkeyPatch) -> SqlChunkStore:
    store = SqlChunkStore(
        make_crypto(), cast(Settings, SimpleNamespace()), redis=cast(ChunkControlRedis, object())
    )
    monkeypatch.setattr(store, "_engine", lambda: _SendTransactions(connection))
    return store


async def _seed_pending(connection: AsyncConnection, total: int) -> tuple[str, int]:
    batch_no = uuid4().hex
    batch_id = await connection.scalar(
        text("""
            INSERT INTO sms_batch(batch_no,channel,dept,display_content_enc,send_content_enc,
                                  category,status,total,segments)
            VALUES(:batch,'web','planning',:sealed,:sealed,'notice','queued',:total,2)
            RETURNING id
        """),
        {"batch": batch_no, "sealed": b"synthetic-ciphertext", "total": total},
    )
    crypto = make_crypto()
    protected = [crypto.protect_phone(f"17{i:09d}") for i in range(total)]
    await connection.execute(
        text("""
            INSERT INTO sms_message(batch_id,phone_enc,phone_hmac,phone_mask,key_version,created_at)
            VALUES(:batch,:enc,:digest,:mask,:version,now()+:offset_us * interval '1 microsecond')
        """),
        [
            {
                "batch": batch_id,
                "enc": item.phone_enc,
                "digest": item.phone_hmac,
                "mask": item.phone_mask,
                "version": item.key_version,
                "offset_us": i,
            }
            for i, item in enumerate(protected)
        ],
    )
    return batch_no, int(batch_id)


@pytest.mark.parametrize("total, size", [(17, 2), (501, 1)])
async def test_plan_covers_composite_keys_with_bounded_writes(
    split_env: AsyncEngine, monkeypatch: pytest.MonkeyPatch, total: int, size: int
) -> None:
    async with split_env.connect() as conn:
        batch, bid = await _seed_pending(conn, total)
        # 同一 id 对应两个创建时刻，且恰好跨分片边界。
        await conn.execute(
            text("""
                UPDATE sms_message SET id=(SELECT min(id) FROM sms_message WHERE batch_id=:b)
                WHERE batch_id=:b AND id IN (
                  SELECT id FROM sms_message WHERE batch_id=:b ORDER BY id LIMIT :n
                )
            """),
            {"b": bid, "n": size + 1},
        )
        store = _store(conn, monkeypatch)
        calls: list[str] = []

        def count_calls(_conn: object, _cursor: object, sql: str, *_args: object) -> None:
            calls.append(sql)

        event.listen(conn.sync_connection, "before_cursor_execute", count_calls)
        try:
            with correlation_scope() as trace:
                ids, lane = await store.prepare_chunks(batch, size)
        finally:
            event.remove(conn.sync_connection, "before_cursor_execute", count_calls)
        assert lane == "realtime"
        assert len(ids) == (total + size - 1) // size
        assert sum("INSERT INTO sms_chunk" in sql for sql in calls) == 1
        assert sum("UPDATE sms_message" in sql for sql in calls) == 1
        assert sum("INSERT INTO outbox_event" in sql for sql in calls) == (len(ids) + 499) // 500
        rows = (
            await conn.execute(
                text("""
                SELECT c.id,c.chunk_no,c.custom_id,c.phone_count,a.recipient_count,
                       a.segment_count,a.request_count,e.args,e.queue,e.state,e.correlation_id
                FROM sms_chunk c JOIN usage_chunk_allocation a ON a.chunk_id=c.id
                JOIN outbox_event e ON e.dedup_key='chunk.ready:'||CAST(c.id AS text)
                WHERE c.batch_id=:b ORDER BY c.chunk_no
            """),
                {"b": bid},
            )
        ).all()
        assert len(rows) == len(ids)
        for i, row in enumerate(rows):
            n = min(size, total - i * size)
            assert tuple(row) == (
                ids[i],
                i + 1,
                f"{batch[:24]}{i + 1:08d}",
                n,
                n,
                2 * n,
                int(i == 0),
                [ids[i]],
                lane,
                "pending",
                trace,
            )
        bound = await conn.scalars(
            text("SELECT chunk_id FROM sms_message WHERE batch_id=:b ORDER BY id,created_at"),
            {"b": bid},
        )
        assert list(bound) == [ids[i // size] for i in range(total)]
        assert await store.prepare_chunks(batch, size + 1) == (ids, lane)


async def test_partial_plan_rolls_back_before_dispatch(
    split_env: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with split_env.connect() as conn:
        batch, bid = await _seed_pending(conn, 5)
        await conn.execute(
            text("""
                UPDATE sms_message SET status='failed' WHERE batch_id=:b
                  AND id=(SELECT min(id) FROM sms_message WHERE batch_id=:b)
            """),
            {"b": bid},
        )
        with pytest.raises(RuntimeError, match="批次数量不符"):
            await _store(conn, monkeypatch).prepare_chunks(batch, 2)
        row = await conn.execute(
            text("""
                SELECT status,(SELECT count(*) FROM sms_chunk WHERE batch_id=:b),
                       (SELECT count(*) FROM usage_chunk_allocation WHERE batch_id=:b),
                       (SELECT count(chunk_id) FROM sms_message WHERE batch_id=:b)
                FROM sms_batch WHERE id=:b
            """),
            {"b": bid},
        )
        assert tuple(row.one()) == ("queued", 0, 0, 0)


async def test_replay_never_resets_active_delayed_or_submitted_work(
    split_env: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with split_env.connect() as conn:
        batch, bid = await _seed_pending(conn, 8)
        store = _store(conn, monkeypatch)
        ids, lane = await store.prepare_chunks(batch, 1)
        await conn.execute(
            text("""
                UPDATE sms_chunk SET status=CASE chunk_no
                  WHEN 3 THEN 'submitted' WHEN 4 THEN 'uncertain' WHEN 5 THEN 'retrying'
                  WHEN 6 THEN 'failover_pending' WHEN 7 THEN 'retrying'
                  WHEN 8 THEN 'unknown_terminal' ELSE 'pending' END,
                  retry_not_before=CASE WHEN chunk_no=5 THEN now()+interval '1 day' END
                WHERE batch_id=:b
            """),
            {"b": bid},
        )
        lease = uuid4()
        await conn.execute(
            text("""
                UPDATE outbox_event e SET state=CASE c.chunk_no
                  WHEN 1 THEN 'leased' WHEN 2 THEN 'completed' ELSE 'dead' END,
                  attempts=2,failure_count=1,
                  lease_id=CASE WHEN c.chunk_no=1 THEN CAST(:lease AS uuid) END,
                  lease_expires_at=CASE WHEN c.chunk_no=1 THEN now()+interval '1 minute' END
                FROM sms_chunk c WHERE c.batch_id=:b AND e.dedup_key='chunk.ready:'||c.id::text
            """),
            {"b": bid, "lease": lease},
        )
        assert await store.prepare_chunks(batch, 500) == ([ids[i] for i in (0, 1, 5, 6)], lane)
        events = (
            await conn.execute(
                text("""
                SELECT e.state,e.attempts,e.failure_count,e.lease_id
                FROM sms_chunk c JOIN outbox_event e ON e.dedup_key='chunk.ready:'||c.id::text
                WHERE c.batch_id=:b ORDER BY c.chunk_no
            """),
                {"b": bid},
            )
        ).all()
        pending = ("pending", 0, 0, None)
        dead = ("dead", 2, 1, None)
        assert [tuple(row) for row in events] == [
            ("leased", 2, 1, lease),
            pending,
            dead,
            dead,
            dead,
            pending,
            pending,
            dead,
        ]
        await conn.execute(
            text("UPDATE sms_chunk SET status='submitted' WHERE batch_id=:b"),
            {"b": bid},
        )
        assert await store.prepare_chunks(batch, 1) == ([], lane)


async def test_scheduled_delivery_is_atomic_on_outbox_conflict(
    split_env: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with split_env.connect() as conn:
        repository = SqlSchedulingRepository(cast(Settings, SimpleNamespace()))
        monkeypatch.setattr(repository, "_engine", lambda: _SendTransactions(conn))
        batches = [uuid4().hex for _ in range(4)]
        await conn.execute(
            text("""
                INSERT INTO sms_batch(batch_no,channel,dept,display_content_enc,
                                      send_content_enc,category,status,scheduled_at)
                VALUES(:batch,'web','planning',:sealed,:sealed,:category,'scheduled',
                       now()+:offset_s * interval '1 second')
            """),
            [
                {
                    "batch": batch,
                    "category": category,
                    "offset_s": i - 3 if i < 3 else 60,
                    "sealed": b"synthetic-ciphertext",
                }
                for i, (batch, category) in enumerate(
                    zip(batches, ["notice", "market", "verify", "notice"], strict=True)
                )
            ],
        )

        outside = datetime.now(UTC).replace(hour=17, minute=0, second=0, microsecond=0)
        monkeypatch.setattr(scheduling_repository, "utc_now", lambda: outside)
        await conn.execute(
            text("UPDATE sys_config SET value='08:00-21:00' WHERE key='market_send_window'")
        )
        key = f"scheduled:{batches[2]}:ready"
        conflict = await conn.begin_nested()
        await enqueue_outbox(
            conn,
            OutboxEventSpec(
                event_type="batch.ready",
                aggregate_type="sms_batch",
                aggregate_id=batches[2],
                task_name="app.tasks.send.process_batch",
                queue="bulk",
                args=(batches[2],),
                dedup_key=key,
            ),
        )
        with pytest.raises(OutboxContractConflict):
            await repository.claim_due()
        assert (
            await conn.scalar(
                text("""
                SELECT count(*) FROM sms_batch WHERE dept='planning'
                  AND status='scheduled' AND scheduled_at<now() AND deferred_reason IS NULL
            """)
            )
            == 3
        )
        assert not await conn.scalar(
            text("SELECT count(*) FROM outbox_event WHERE aggregate_id=:b"), {"b": batches[0]}
        )
        await conflict.rollback()
        with correlation_scope() as trace:
            claimed = await repository.claim_due()
        assert [item.batch_no for item in claimed if item.batch_no in batches] == [
            batches[0],
            batches[2],
        ]
        queued = (
            await conn.execute(
                text("""
                SELECT aggregate_id,args,queue,state FROM outbox_event
                WHERE correlation_id=:trace AND aggregate_id=ANY(CAST(:batches AS text[]))
            """),
                {"trace": trace, "batches": batches},
            )
        ).all()
        assert sorted(queued) == sorted(
            (batch, [batch], "realtime", "pending") for batch in (batches[0], batches[2])
        )
        deferred = (
            await conn.execute(
                text("SELECT status,scheduled_at,deferred_reason FROM sms_batch WHERE batch_no=:b"),
                {"b": batches[1]},
            )
        ).one()
        assert tuple(deferred) == (
            "scheduled",
            outside + timedelta(hours=7),
            "market_window",
        )


async def test_claim_due_skips_busy_rows_and_picks_them_up_after_unlock(
    split_env: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    batches = [uuid4().hex, uuid4().hex]
    async with split_env.begin() as seed:
        await seed.execute(
            text("""
                INSERT INTO sms_batch(batch_no,channel,dept,display_content_enc,send_content_enc,
                                      category,status,scheduled_at)
                VALUES(:batch,'web','planning',:sealed,:sealed,'notice','scheduled',
                       now()-interval '1 day')
            """),
            [{"batch": batch, "sealed": b"synthetic-ciphertext"} for batch in batches],
        )
    try:
        async with split_env.connect() as holder, split_env.connect() as caller:
            await holder.execute(
                text("SELECT id FROM sms_batch WHERE batch_no=:batch FOR UPDATE"),
                {"batch": batches[0]},
            )
            await caller.execute(text("SET LOCAL statement_timeout='3s'"))
            repo = SqlSchedulingRepository(cast(Settings, SimpleNamespace()))
            monkeypatch.setattr(repo, "_engine", lambda: _SendTransactions(caller))

            async def claimed_here() -> list[str]:
                return [
                    item.batch_no for item in await repo.claim_due() if item.batch_no in batches
                ]

            assert await claimed_here() == [batches[1]]
            await holder.rollback()
            assert await claimed_here() == [batches[0]]
            assert await claimed_here() == []
            assert (
                await caller.scalar(
                    text("SELECT count(*) FROM outbox_event WHERE aggregate_id=ANY(:batches)"),
                    {"batches": batches},
                )
                == 2
            )
    finally:
        # 领取与事件都由 caller 回滚，只有为行锁测试提交的两条批次需要清理。
        async with split_env.begin() as cleanup:
            await cleanup.execute(
                text("DELETE FROM sms_batch WHERE batch_no=ANY(:batches)"), {"batches": batches}
            )
