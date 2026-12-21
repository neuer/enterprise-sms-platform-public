"""M2 故障后从工作、尝试、结论、回调与短信事实交叉核对。"""

from __future__ import annotations

from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text

from app.channels.transport import MockWire
from app.notify.dispatch import Lease, acknowledge
from app.notify.results import aggregate
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_fixtures import lab as lab
from tests.integration.test_notify_callback_postgres import Case
from tests.integration.test_notify_callback_postgres import case as case
from tests.integration.test_notify_delivery_postgres import Run
from tests.integration.test_notify_delivery_postgres import run as run
from tests.integration.test_notify_orders_postgres import channel_keys as channel_keys

pytestmark = [SECURITY_SESSION_POSTGRES_MARK, pytest.mark.asyncio]


async def sms_side_effects(run: Run) -> tuple[int, ...]:
    async with run.lab.db.connect() as db:
        return tuple(
            (
                await db.execute(
                    text("""
            SELECT (SELECT count(*) FROM sms_batch WHERE app_id=:aid),
              (SELECT count(*) FROM notify_auto_hold),
              (SELECT count(*) FROM notify_sms_slot),
              (SELECT count(*) FROM notify_sms_bridge_map),
              (SELECT count(*) FROM callback_task WHERE app_id=:aid),
              (SELECT count(*) FROM usage_reservation WHERE app_id=:aid)
        """),
                    {"aid": run.lab.aid},
                )
            ).one()
        )


async def test_slow_publication_ack_both_streams(case: Case) -> None:
    run = case.run
    before = await sms_side_effects(run)
    assert before[0] == before[4] == before[5] == 0

    async def retain_lease(queue: str, ref) -> Lease:
        token = uuid4()
        async with run.lab.db.begin() as db:
            epoch = await db.scalar(
                text("""UPDATE notify_outbox SET
              lease_id=:lease,lease_epoch=lease_epoch+1,status='leased',
              next_check_at=now()+interval '20 seconds' WHERE id=:id
                AND status='published' RETURNING lease_epoch"""),
                {"id": ref.id, "lease": token},
            )
        return Lease(queue, ref, 1, token, epoch)

    pending = await retain_lease("channel", run.ref)
    await case.close()
    assert not await acknowledge(run.scheduler, pending)
    ref = await case.publish()
    other = await retain_lease("callback", ref)
    assert await case.attempt(ref) == "delivered"
    assert not await acknowledge(run.scheduler, other)
    assert await case.attempt(ref) == "skip"
    assert await case.state() == [(1, "delivered", None, 0, "done")]
    assert len(case.sink.seen) == 1
    assert run.wire.operations == ["token", "application"]
    assert before == await sms_side_effects(run)


async def test_disconnect_after_start_is_never_reissued(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = case.run
    before = await sms_side_effects(run)
    await case.configure()
    raw = MockWire.response

    def cut(self: MockWire, op) -> httpx.Response:
        response = raw(self, op)
        if op == "application":
            raise httpx.ReadError("mock response cut")
        return response

    monkeypatch.setattr(MockWire, "response", cut)
    assert await run.delivery.run(run.ref) == "unknown_pending"
    assert await run.delivery.run(run.ref) == "skip"
    assert await run.reap() == "closed"
    assert await run.state() == ("unknown_pending", "done", False, ["invoke_started", "finished"])
    async with run.scheduler.begin() as db:
        assert await aggregate(db, case.oid, callbacks=True) == 0
    assert not await case.state() and not case.sink.seen
    assert run.wire.operations == ["token", "application"]
    assert before == await sms_side_effects(run)


async def test_revoke_while_consumer_stopped(case: Case) -> None:
    run = case.run
    before = await sms_side_effects(run)
    await case.configure()
    async with run.lab.db.begin() as db:
        await db.execute(
            text("UPDATE notify_principal SET is_active=false WHERE app_id=:aid"),
            {"aid": run.lab.aid},
        )
    await run.work("UPDATE notify_outbox SET next_check_at=now() WHERE id=:id")
    assert await run.reap() == "closed_unclaimed"
    assert await run.state() == ("rejected_policy", "done", False, [])
    assert await run.delivery.run(run.ref) == "skip"
    async with run.scheduler.begin() as db:
        assert await aggregate(db, case.oid, callbacks=True) == 1
    assert await case.attempt(await case.publish()) == "delivered"
    assert b'"reason_code":"POLICY_DENIED"' in case.sink.seen[0][0]
    assert not run.wire.operations and before == await sms_side_effects(run)
