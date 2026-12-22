"""用调度账号跨连接领用和确认工作。每次仅在独占的临时数据库内运行。"""

from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import AsyncIterator
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.errors import ApiError
from app.notify import pressure
from app.notify.dispatch import acknowledge, claim
from app.notify.pressure import available, record, require_capacity
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK, set_role_login
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner

pytestmark = [SECURITY_SESSION_POSTGRES_MARK, pytest.mark.asyncio]

_SEED = text("""
    INSERT INTO notify_outbox(id,kind,resource_id,generation,priority_weight,not_before,
                              expires_at,status,next_check_at)
    SELECT gen_random_uuid(),:kind,gen_random_uuid(),1,CAST(:weight AS smallint),
           now()-interval '1 min',now()+interval '15 min','ready',now()
    FROM generate_series(1,CAST(:n AS integer))
    RETURNING id
""")


@pytest.fixture
async def dispatcher(flow_owner: AsyncEngine) -> AsyncIterator[AsyncEngine]:
    """保存并还原本测试库的原有投递状态和角色。"""
    assert os.environ["SMS_ISOLATED_TEST_DATABASE"]
    key = secrets.token_hex(24)
    async with flow_owner.begin() as c:
        row = (
            await c.execute(
                text("SELECT rolcanlogin,rolpassword FROM pg_authid WHERE rolname='sms_scheduler'")
            )
        ).one()
        await set_role_login(c, "sms_scheduler", key, True)
        await c.execute(
            text("CREATE TABLE ql_dispatch_rows AS SELECT id,status FROM notify_outbox")
        )
        await c.execute(text("CREATE TABLE ql_dispatch_cursor AS TABLE notify_dispatch_cursor"))
        await c.execute(text("UPDATE notify_outbox SET status='done'"))
        await c.execute(text("UPDATE notify_dispatch_cursor SET realtime_streak=0"))
    engine = create_async_engine(
        flow_owner.url.set(username="sms_scheduler", password=key), hide_parameters=True
    )
    try:
        async with engine.begin() as c:
            assert await c.scalar(text("SELECT current_user")) == "sms_scheduler"
            await record(c, "control", (True, True))
            await record(c, "broker", (True, True))
        yield engine
    finally:
        await engine.dispose()
        async with flow_owner.begin() as c:
            await set_role_login(c, "sms_scheduler", row.rolpassword, row.rolcanlogin)
            await c.execute(text("DELETE FROM notify_dispatch_cursor"))
            await c.execute(
                text("DELETE FROM notify_outbox WHERE id NOT IN (SELECT id FROM ql_dispatch_rows)")
            )
            await c.execute(
                text(
                    "UPDATE notify_outbox q SET status=old.status "
                    "FROM ql_dispatch_rows old WHERE old.id=q.id"
                )
            )
            await c.execute(
                text("INSERT INTO notify_dispatch_cursor SELECT * FROM ql_dispatch_cursor")
            )
            await c.execute(text("DROP TABLE ql_dispatch_rows,ql_dispatch_cursor"))


@pytest.mark.parametrize(
    "gap", ["expired", "stale_sample", "cancel_info", "cancel_record", "db", "redis"]
)
async def test_pressure_rebuilds_streak_after_interruption(
    dispatcher: AsyncEngine, monkeypatch: pytest.MonkeyPatch, gap: str
) -> None:
    """采样失联、被时间片取消或写入失败后，不能沿用中断前的连续低水位。"""
    now = 100.0
    monitor = AsyncMock()
    monitor.execute_command.return_value = {"used_memory": 400, "maxmemory": 1000}
    cfg = SimpleNamespace(redis_broker_url="isolated")
    sampler = pressure.Sampler("broker", dispatcher, cfg)
    monkeypatch.setattr(pressure, "monotonic", lambda: now)
    monkeypatch.setattr(pressure, "redis_client", lambda _: monitor)

    async def tick(expected: bool) -> None:
        nonlocal now
        now += 1
        calls = monitor.execute_command.await_count
        assert await sampler.poll() is expected
        assert await sampler.poll() is expected
        assert monitor.execute_command.await_count == calls + 1
        async with dispatcher.begin() as db:
            await record(db, "control", (True, True))
            assert await available(db, "publish") is expected
            assert await available(db, "accept") is expected

    for live in (False, False, True):
        await tick(live)
    if gap in ("expired", "stale_sample"):
        if gap == "expired":
            now += 3
        else:
            now += 1

            async def stale(*args):
                nonlocal now
                now += 4
                return {"used_memory": 400, "maxmemory": 1000}

            with monkeypatch.context() as patch:
                patch.setattr(monitor, "execute_command", stale)
                saved = AsyncMock(wraps=record)
                patch.setattr(pressure, "record", saved)
                assert not await sampler.poll()
                saved.assert_not_awaited()
        async with dispatcher.begin() as db:
            await db.execute(
                text("""UPDATE send_runtime_heartbeat SET lease_until=statement_timestamp()
                    WHERE component IN ('notify-broker-accept','notify-broker-publish')""")
            )
            assert not await available(db, "publish")
    else:
        now += 1
        with monkeypatch.context() as patch:
            error = asyncio.CancelledError if gap.startswith("cancel") else TimeoutError
            if gap in ("cancel_record", "db"):
                patch.setattr(pressure, "record", AsyncMock(side_effect=error))
            else:
                patch.setattr(monitor, "execute_command", AsyncMock(side_effect=error))
            if gap.startswith("cancel"):
                with pytest.raises(asyncio.CancelledError):
                    await sampler.poll()
            else:
                assert not await sampler.poll()
        assert not await sampler.poll()
    for live in (False, False, True):
        await tick(live)


async def test_empty_queue(dispatcher: AsyncEngine) -> None:
    async with dispatcher.begin() as c:
        assert await available(c, "publish")
    # 只有生产者写入新的工作行，调度账号没有 INSERT。
    assert await claim(dispatcher, "channel") is None


async def test_across_rounds(flow_owner: AsyncEngine, dispatcher: AsyncEngine) -> None:
    async with flow_owner.begin() as c:
        for n, w in [(8, 4), (2, 1)]:
            await c.execute(_SEED, {"kind": "channel_attempt", "weight": w, "n": n})
    order = []
    for i in range(10):
        rows = await asyncio.gather(*(claim(dispatcher, "channel") for _ in range(2)))
        assert rows.count(None) == 1
        lease = next(x for x in rows if x is not None)
        assert not await acknowledge(dispatcher, replace(lease, epoch=lease.epoch + 1))
        assert not await acknowledge(dispatcher, replace(lease, seq=lease.seq + 1))
        assert not await acknowledge(dispatcher, replace(lease, token=uuid4()))
        assert not await acknowledge(
            dispatcher, replace(lease, ref=replace(lease.ref, generation=2))
        )
        if i % 2 == 0:
            assert await acknowledge(dispatcher, lease)
            assert await claim(dispatcher, "channel") is None
        async with flow_owner.begin() as c:
            order.append(
                await c.scalar(
                    text("""UPDATE notify_outbox SET status='done',lease_id=NULL
              WHERE id=:id RETURNING priority_weight"""),
                    {"id": lease.ref.id},
                )
            )
        assert not await acknowledge(dispatcher, lease)
    assert order == [4, 4, 4, 4, 1] * 2
    async with flow_owner.begin() as c:
        await c.execute(text("DELETE FROM notify_dispatch_cursor WHERE queue_name='channel'"))
    with pytest.raises(RuntimeError, match="cursor"):
        await claim(dispatcher, "channel")


async def test_expired_lease_and_callback_limit(
    flow_owner: AsyncEngine, dispatcher: AsyncEngine
) -> None:
    async with flow_owner.begin() as c:
        await c.execute(_SEED, {"kind": "notify_callback", "weight": 1, "n": 201})
        await c.execute(
            text("""UPDATE notify_outbox SET status='published'
            WHERE id IN (SELECT id FROM notify_outbox WHERE status='ready' LIMIT 199)""")
        )
    picked = await asyncio.gather(*(claim(dispatcher, "callback") for _ in range(4)))
    assert picked.count(None) == 3
    item = next(x for x in picked if x is not None)
    async with flow_owner.begin() as c:
        await c.execute(
            text("""UPDATE notify_outbox SET next_check_at=now()-interval '1 s'
             WHERE id=:id"""),
            {"id": item.ref.id},
        )
    assert not await acknowledge(dispatcher, item)
    assert await claim(dispatcher, "callback") is None


async def test_levels_and_max_rows(flow_owner: AsyncEngine, dispatcher: AsyncEngine) -> None:
    async with flow_owner.begin() as c:
        await c.execute(_SEED, {"kind": "channel_attempt", "weight": 4, "n": 4999})
        await require_capacity(c)
        await c.execute(_SEED, {"kind": "channel_attempt", "weight": 4, "n": 1})
        with pytest.raises(ApiError) as e:
            await require_capacity(c)
        assert e.value.status_code == 503
        await record(c, "broker", (False, False))
    assert await claim(dispatcher, "channel") is None
    async with dispatcher.begin() as c:
        await record(c, "broker", (False, True))
    assert await claim(dispatcher, "channel") is not None
    async with dispatcher.begin() as c:
        await c.execute(
            text("""UPDATE send_runtime_heartbeat SET lease_until=now()
                             WHERE component='notify-control-publish'""")
        )
        assert not await available(c, "publish")
