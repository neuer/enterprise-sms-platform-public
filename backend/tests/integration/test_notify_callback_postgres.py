"""以四个真实职责验证回调版本、撤权、重试、修正与留存。"""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
from pathlib import Path

import pytest
from sqlalchemy import text

from app.channels.reference import Reference
from app.core.errors import ApiError
from app.notify import callback, results
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_callback_fixtures import Case
from tests.integration.notify_callback_fixtures import case as case
from tests.integration.notify_delivery_fixtures import run as run
from tests.integration.notify_fixtures import channel_keys as channel_keys
from tests.integration.notify_fixtures import lab as lab

pytestmark = [SECURITY_SESSION_POSTGRES_MARK, pytest.mark.asyncio]
@pytest.mark.parametrize(("active", "enabled"), [(False, False), (True, False), (False, True)])
async def test_double_opt_in(case: Case, active: bool, enabled: bool) -> None:
    await case.close(active=active, enabled=enabled)
    async with case.run.scheduler.begin() as db:
        assert await results.aggregate(db, case.oid, callbacks=True) == 1
    assert not await case.state()


async def test_two_snapshots_once_only_and_retention_clock(case: Case) -> None:
    await case.close()
    r = await case.publish()
    assert await case.attempt(case.run.ref) == "skip"
    assert await case.attempt(Reference(r.id, r.resource_id, 2)) == "skip"
    assert await case.attempt(r) == "delivered"
    assert await case.attempt(r) == "skip"
    async with case.run.lab.db.begin() as db:
        first = await db.scalar(
            text("SELECT terminal_at FROM notify_order WHERE order_id=:id"), {"id": case.oid}
        )
        await db.execute(
            text("UPDATE notify_leg SET status='delivered' WHERE order_id=:id"), {"id": case.oid}
        )

    async def correct() -> int:
        async with case.run.scheduler.begin() as db:
            return await results.aggregate(db, case.oid, callbacks=True)

    assert await asyncio.gather(correct(), correct(), correct()) == [2, 2, 2]
    assert await case.attempt(await case.publish(2)) == "delivered"
    assert [json.loads(raw)["event_kind"] for raw, _ in case.sink.seen] == [
        "order.finished",
        "order.late_corrected",
    ]
    assert await case.state() == [
        (1, "delivered", None, 0, "done"),
        (2, "delivered", None, 0, "done"),
    ]
    async with case.run.lab.db.connect() as db:
        assert (
            await db.scalar(
                text("SELECT terminal_at FROM notify_order WHERE order_id=:id"), {"id": case.oid}
            )
            == first
        )
        assert (
            await db.scalar(
                text("SELECT count(*) FROM callback_task WHERE app_id=:id"),
                {"id": case.run.lab.aid},
            )
            == 0
        )


@pytest.mark.parametrize("action", ["url", "key", "off", "revoke"])
async def test_unstarted_claim_immediately_revoked(case: Case, action: str) -> None:
    await case.close()
    r = await case.publish()
    claim = await callback.take(case.cb, r)
    assert claim
    if action == "off":
        await case.run.lab.write("callback.rotate", enabled=False, version=2, key_version=1)
    elif action == "key":
        await case.configure(enable=False)
    else:
        sql = "status=0" if action == "revoke" else "callback_url='https://10.77.0.2/result'"
        async with case.run.lab.db.begin() as db:
            await db.execute(
                text("UPDATE app SET " + sql + " WHERE id=:id"), {"id": case.run.lab.aid}
            )
    assert await callback.begin(case.cb, claim) is None and not case.sink.seen
    assert await case.state() == [(1, "dead", "CONFIG_CHANGED", 0, "done")]


async def test_exact_retry_windows_and_dead(case: Case) -> None:
    await case.close()
    case.sink.status = 403
    for i, minutes in enumerate((1, 5, 15, 60, 240)):
        r = await case.publish()
        assert await case.attempt(r) == "retrying"
        assert await case.state() == [(1, "retrying", None, i + 1, "ready")]
        async with case.run.lab.db.begin() as db:
            remaining, aligned = (
                await db.execute(
                    text("""SELECT
               extract(epoch from t.next_retry_at-clock_timestamp()),
               t.next_retry_at=w.not_before AND w.next_check_at=w.not_before
               FROM notify_callback_task t JOIN notify_outbox w ON t.task_id=w.resource_id
               WHERE w.id=:id"""),
                    r.wire(),
                )
            ).one()
            assert aligned and minutes * 60 - 10 < remaining <= minutes * 60
            await db.execute(
                text(
                    "UPDATE notify_callback_task SET next_retry_at=now() WHERE task_id=:resource_id"
                ),
                r.wire(),
            )
            await db.execute(
                text("UPDATE notify_outbox SET not_before=now(),next_check_at=now() WHERE id=:id"),
                r.wire(),
            )
    assert await case.attempt(await case.publish()) == "dead"
    assert await case.state() == [(1, "dead", "RETRY_EXHAUSTED", 5, "done")]
    assert len(case.sink.seen) == 6 and all(pair == case.sink.seen[0] for pair in case.sink.seen)


async def test_reap_late_ack_stale_and_deadline(case: Case) -> None:
    await case.close()
    r = await case.publish()
    claim = await callback.take(case.cb, r)
    assert claim and await callback.begin(case.cb, claim)
    assert await callback.begin(case.cb, claim) is None
    async with case.run.lab.db.begin() as db:
        hours = await db.scalar(
            text("""SELECT extract(epoch FROM expires_at-not_before)/3600
                 FROM notify_outbox WHERE id=:id"""),
            r.wire(),
        )
        assert hours == 24
        await db.execute(
            text("""UPDATE notify_callback_task SET
           invoke_started_at=now()-interval '31 seconds',lease_until=now()-interval '1 second'
             WHERE task_id=:resource_id"""),
            r.wire(),
        )
    await results.scan(case.run.scheduler, asyncio.Event(), callbacks=True)
    assert await case.state() == [(1, "retrying", None, 1, "ready")]
    async with case.cb.begin() as db:
        assert await callback.apply(db, "ack", r.resource_id, claim) == "stale"
    async with case.run.lab.db.begin() as db:
        await db.execute(
            # 到期时间属于不可变身份。只在夹具内替换同一条合成工作，模拟跨日重启。
            text("""WITH snapshot AS (
                  DELETE FROM notify_outbox WHERE id=:id AND kind='notify_callback'
                    AND status='ready' RETURNING *
                )
                INSERT INTO notify_outbox(id,kind,resource_id,generation,priority_weight,
                    not_before,expires_at,status,next_check_at,created_at)
                SELECT id,kind,resource_id,generation,priority_weight,now()-interval '2 hours',
                    now()-interval '1 hour',status,now()-interval '2 hours',
                    now()-interval '25 hours'
                FROM snapshot"""),
            r.wire(),
        )
    await results.scan(case.run.scheduler, asyncio.Event(), callbacks=True)
    assert await case.state() == [(1, "dead", "DEADLINE", 1, "expired")]


async def test_cidr_both_boundaries(case: Case) -> None:
    with pytest.raises(ApiError):
        await case.configure("https://192.0.2.4/result")
    await case.close()
    assert await case.attempt(await case.publish(), "192.168.0.0/16") == "dead"
    assert not case.sink.seen and await case.state() == [(1, "dead", "PERMANENT", 0, "done")]


async def test_sealed_failure_reaches_wire(case: Case, tmp_path: Path) -> None:
    (tmp_path / "channel-private").write_bytes(base64.b64encode(secrets.token_bytes(32)))
    await case.close(broken=True)
    assert await case.attempt(await case.publish()) == "delivered"
    assert json.loads(case.sink.seen[0][0])["reason_code"] == "POST_CHECK_FAILED"
