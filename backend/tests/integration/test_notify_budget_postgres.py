"""双预算、夜间迁移、受限用量预留和拒绝路径。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core.auth.notify import notify_pool
from app.notify.bridge import acquire
from app.services.idempotency import IdempotencyConflict
from app.services.usage_ledger import UsageProjectionUnavailable
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_bridge_fixtures import Budget, paid
from tests.integration.notify_fixtures import Lab
from tests.integration.notify_fixtures import lab as lab

pytestmark = [SECURITY_SESSION_POSTGRES_MARK, pytest.mark.asyncio]


@pytest.mark.parametrize("deny", ["authorization", "zero", "quota", "principal"])
async def test_preparation_rejection_rolls_back_both_buckets(lab: Lab, deny: str) -> None:
    b = await paid(lab, auto=deny != "authorization", cost=2, cap=1 if deny == "principal" else 10)
    if deny in ("zero", "quota"):
        await lab.write("budget.advance", version=2, daily_segments=0 if deny == "zero" else 1)
    bridge = await b.lease()
    if deny in ("zero", "authorization"):
        assert await b.hold(bridge) == "denied"
    else:
        with pytest.raises(DBAPIError) as err:
            await b.hold(bridge)
        assert err.value.orig.sqlstate == "P6005"
    assert await b.counts() == (0, 0, 0, 0, 0, 0)


async def test_racing_decrease_waits_then_observes_zero(lab: Lab) -> None:
    b = await paid(lab)
    bridge = await b.lease()
    async with lab.db.begin() as admin:
        pid = await admin.scalar(text("SELECT pg_backend_pid()"))
        await admin.execute(
            text("""INSERT INTO notify_app_budget_policy(app_id,version,
             daily_auto_sms_limit,created_by) VALUES(:aid,2,0,1)"""),
            {"aid": lab.aid},
        )
        await admin.execute(
            text("""UPDATE notify_app_budget_active SET active_version=2
             WHERE app_id=:aid"""),
            {"aid": lab.aid},
        )
        waiter = asyncio.create_task(b.hold(bridge))
        try:
            async with asyncio.timeout(8):
                for _ in range(300):
                    blocked = await admin.scalar(
                        text("""
                   SELECT EXISTS (SELECT FROM pg_stat_activity s WHERE
                     :pid=ANY(pg_blocking_pids(s.pid)))"""),
                        {"pid": pid},
                    )
                    if blocked:
                        break
                    await asyncio.sleep(0.02)
                else:
                    raise AssertionError("missing budget lock wait")
            assert not waiter.done()
        except BaseException:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
            raise
    assert await waiter == "denied"
    assert await b.counts() == (0, 0, 0, 0, 0, 0)


async def move_clock(b: Budget, days: int) -> None:
    async with b.lab.db.begin() as db:
        for table in ("notify_auto_app_day", "notify_auto_principal_day", "notify_auto_hold"):
            await db.execute(
                text(f"""UPDATE {table} SET shanghai_date=:date WHERE app_id=:a"""),
                {"date": b.day + timedelta(days=days), "a": b.lab.aid},
            )


async def test_one_hold_one_shift_then_refund_once(lab: Lab) -> None:
    b = await paid(lab, cost=2)
    bridge = await b.lease()
    assert await b.hold(bridge) == bridge.biz
    assert await b.counts() == (2, 2, 0, 0, 1, 0)
    async with notify_pool("accept").begin() as db:
        assert await acquire(db, b.leg) is None
    await move_clock(b, -1)
    assert await b.hold(bridge) == await b.hold(bridge) == bridge.biz
    assert await b.counts() == (2, 2, 0, 0, 1, 1)
    async with lab.db.begin() as db:
        rows = (
            await db.execute(
                text("""SELECT a.shanghai_date,a.held,p.held FROM
          notify_auto_app_day a JOIN notify_auto_principal_day p USING(app_id,shanghai_date)
          WHERE a.app_id=:a ORDER BY 1"""),
                {"a": lab.aid},
            )
        ).all()
        assert [tuple(r) for r in rows] == [(b.day - timedelta(days=1), 0, 0), (b.day, 2, 2)]
        await db.execute(
            text("UPDATE notify_leg SET lease_until=now() WHERE leg_id=:id"), {"id": b.leg}
        )
    other = await b.lease()
    assert other.hold == bridge.hold and other.epoch == bridge.epoch + 1
    with pytest.raises(DBAPIError):
        await b.hold(bridge)
    async with notify_pool("accept").begin() as db:
        assert await other.prepare(db, b.digest, b.version, "filtered") == "filtered"
    with pytest.raises(DBAPIError):
        await b.hold(other)
    assert await b.counts() == (0, 0, 0, 0, 1, 1)


@pytest.mark.parametrize("why", ["rollback", "unreleased", "committed", "fingerprint"])
async def test_no_shift_across_unconfirmed(lab: Lab, why: str) -> None:
    b = await paid(lab)
    bridge = await b.lease()
    assert await b.hold(bridge) == bridge.biz
    if why == "rollback":
        await move_clock(b, 1)
    elif why == "unreleased":
        await move_clock(b, -1)
        old = b.day - timedelta(days=1)
        async with lab.db.begin() as db:
            await db.execute(
                text("""INSERT INTO usage_reservation
            (id,request_key,app_id,subject_kind,dept,category,usage_date,state)
            VALUES(gen_random_uuid(),:key,:a,'api_app','测试部','notice',:d,'reserved')"""),
                {"d": old, "a": lab.aid, "key": bridge.usage_key(lab.aid, old)},
            )
    elif why == "committed":
        async with lab.db.begin() as db:
            await db.execute(
                text("UPDATE notify_auto_hold SET state='committed' WHERE hold_id=:h"),
                {"h": bridge.hold},
            )
    else:
        b.digest = "e" * 64
    with pytest.raises(DBAPIError) as err:
        await b.hold(bridge)
    assert err.value.orig.sqlstate == {"rollback": "P6003", "unreleased": "P6004"}.get(why, "P6002")
    assert await b.counts() == (1, 1, 0, 0, 1, 0)


async def test_usage_guard_exact_tuple_and_no_uncertain_release(lab: Lab) -> None:
    b = await paid(lab)
    bridge = await b.lease()
    assert await b.hold(bridge) == bridge.biz
    b.marker.rebuilding = True
    with pytest.raises(UsageProjectionUnavailable):
        await b.reserve(bridge)
    b.marker.rebuilding = False
    async with notify_pool("accept").connect() as db:
        assert await db.scalar(
            text("SELECT notify_usage_key(:a,:b,:d)"), {"a": lab.aid, "b": bridge.biz, "d": b.day}
        ) == bridge.usage_key(lab.aid, b.day)
    with pytest.raises(DBAPIError):
        await b.reserve(replace(bridge, lease=uuid4()))
    with pytest.raises(IdempotencyConflict):
        await b.reserve(replace(bridge, generation=2))
    first = await b.reserve(bridge)
    assert not await b.ledger.request_unlinked_release(
        first.reservation_id, event_id=f"usage:{first.reservation_id}:orphan-recovery"
    )
    again = await b.reserve(bridge)
    assert not first.reused and again.reused and first.reservation_id == again.reservation_id
    async with lab.db.begin() as db:
        await db.execute(
            text("UPDATE usage_reservation SET state='uncertain' WHERE id=:r"),
            {"r": first.reservation_id},
        )
    with pytest.raises(DBAPIError) as err:
        await b.reserve(bridge)
    assert err.value.orig.sqlstate == "P6004"
    assert not await b.ledger.request_unlinked_release(
        first.reservation_id, event_id=f"usage:{first.reservation_id}:uncertain-retry"
    )
    async with lab.db.begin() as db:
        assert (
            await db.scalar(
                text("""SELECT count(*) FROM usage_reservation
           WHERE app_id=:a AND state='uncertain' AND release_event_id IS NULL"""),
                {"a": lab.aid},
            )
            == 1
        )
