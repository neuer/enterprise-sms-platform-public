"""独立调度身份在队首整页持锁时仍应处理后续工作，解锁后再回收原页。"""

from __future__ import annotations

import asyncio
from uuid import UUID

import pytest
from sqlalchemy import text

from app.notify import dispatch, reap, results
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_fixtures import lab as lab
from tests.integration.test_notify_callback_postgres import Case
from tests.integration.test_notify_callback_postgres import case as case
from tests.integration.test_notify_delivery_postgres import issue
from tests.integration.test_notify_delivery_postgres import run as run
from tests.integration.test_notify_orders_postgres import channel_keys as channel_keys

pytestmark = [SECURITY_SESSION_POSTGRES_MARK, pytest.mark.asyncio]


@pytest.mark.parametrize("stage", ["channel", "leg", "callback", "terminal"])
async def test_locked_recovery_page(
    case: Case, stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只允许巡检，保留真实的每轮 300ms 截止、100ms 锁等待及数据库回收函数。"""
    run = case.run
    channel = stage in ("channel", "leg")
    refs = [run.ref, *[await issue(run.lab) for _ in range(8)]]
    await case.configure()
    async with run.lab.db.begin() as db:
        oids = (
            (
                await db.execute(
                    text("SELECT order_id FROM notify_leg WHERE leg_id=ANY(:legs)"),
                    {"legs": [ref.resource_id for ref in refs]},
                )
            )
            .scalars()
            .all()
        )
        assert len(set(oids)) == 9
        if not channel:
            await db.execute(
                text("UPDATE notify_leg SET status='expired' WHERE order_id=ANY(:ids)"),
                {"ids": oids},
            )
            await db.execute(
                text("UPDATE notify_outbox SET status='done' WHERE id=ANY(:ids)"),
                {"ids": [ref.id for ref in refs]},
            )
    if stage == "callback":
        async with run.scheduler.begin() as db:
            for oid in oids:
                assert await results.aggregate(db, oid, callbacks=True) == 1
    keys = [ref.id for ref in refs] if channel else list(oids)
    if stage != "terminal":
        async with run.lab.db.begin() as db:
            if stage == "callback":
                keys = list(
                    await db.scalars(
                        text("SELECT task_id FROM notify_callback_task WHERE order_id=ANY(:ids)"),
                        {"ids": oids},
                    )
                )
            assert len(keys) == 9
            await db.execute(
                text("""UPDATE notify_outbox SET status='published',next_check_at=now()
                    WHERE (kind='notify_callback' AND resource_id=ANY(:keys))
                       OR (kind='channel_attempt' AND id=ANY(:keys))"""),
                {"keys": keys},
            )

    async def paused() -> bool:
        return False

    settings = run.delivery.settings.model_copy(
        update={"notify_flags": {"channel": True, "callback_v2": True}}
    )
    runner = dispatch.Slice(run.scheduler, settings)
    monkeypatch.setattr(runner.monitor, "poll", paused)
    stop = asyncio.Event()
    lock = {
        "channel": "SELECT id FROM notify_outbox WHERE id=ANY(:keys) ORDER BY id",
        "leg": "SELECT w.id FROM notify_outbox w JOIN notify_leg l ON l.leg_id=w.resource_id "
        "WHERE w.id=ANY(:keys) ORDER BY w.id",
        "callback": "SELECT task_id FROM notify_callback_task "
        "WHERE task_id=ANY(:keys) ORDER BY task_id",
        "terminal": "SELECT order_id FROM notify_order WHERE order_id=ANY(:keys) ORDER BY order_id",
    }[stage]
    check = text(
        "SELECT count(*) FROM notify_order WHERE order_id=ANY(:keys) AND terminal_at IS NOT NULL"
        if stage == "terminal"
        else "SELECT count(*) FROM notify_outbox WHERE status='ready' "
        "AND (id=ANY(:keys) OR resource_id=ANY(:keys))"
    )
    params = {"keys": keys}

    async def scan_until(expected: int) -> None:
        async with run.lab.db.connect() as reader:
            for _ in range(8):
                runner.reap_at = runner.close_at = 0
                await runner.turn(stop)
                if await reader.scalar(check, params) == expected:
                    return
            assert await reader.scalar(check, params) == expected

    async with run.lab.db.begin() as holder:
        clause = " LIMIT 8 FOR UPDATE OF l" if stage == "leg" else " LIMIT 8 FOR UPDATE"
        locked = set(await holder.scalars(text(lock + clause), params))
        assert len(locked) == 8
        if channel:
            # 同一次 UPDATE 的九条工作同刻到期，单独核对这一组的候选页。
            due = await holder.scalar(
                text("SELECT next_check_at FROM notify_outbox WHERE id=:id"), {"id": keys[0]}
            )
            cursor = reap.Cursor(after=UUID(int=0), sort_at=due, cutoff=due)
            page = {k async for k in cursor.keys(run.scheduler, reap._CHANNEL_DUE)}
            if stage == "leg":
                # 仅分腿持锁，八条工作仍在首屏候选中，须由回收函数逐行复核。
                assert page.intersection(keys) == locked
            else:
                assert not page.intersection(locked)
                assert page.intersection(keys) == set(keys) - locked
        await scan_until(1)
    await scan_until(9)
    async with run.lab.db.connect() as db:
        assert (
            await db.scalar(
                text("SELECT count(*) FROM notify_leg_attempt WHERE outbox_id=ANY(:ids)"),
                {"ids": [ref.id for ref in refs]},
            )
            == 0
        )
        row = (
            await db.execute(
                text("""SELECT count(*),coalesce(sum(retry_count),0)
                 FROM notify_callback_task WHERE order_id=ANY(:ids)"""),
                {"ids": oids},
            )
        ).one()
        assert tuple(row) == (0 if channel else 9, 0)
    assert not case.sink.seen
