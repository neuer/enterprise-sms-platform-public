"""复用真实通道角色与短信桥接，Redis 和 HTTP 使用隔离模拟。"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text

from app.channels.reference import Reference
from app.channels.transport import MockReply
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.core.errors import ApiError
from app.notify.bridge import acquire
from app.notify.plan import encode
from app.services.notify import coordinator, review
from app.services.notify.contracts import NotifySend
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_delivery_fixtures import Run
from tests.integration.notify_delivery_fixtures import run as run
from tests.integration.notify_fixtures import channel_keys as channel_keys
from tests.integration.notify_fixtures import lab as lab
from tests.integration.notify_fixtures import refresh_leases
from tests.integration.notify_review_fixtures import act, quota, work
from tests.integration.notify_sms_fixtures import sms_lab
from tests.support.notify_channel import configure_fallback
from tests.support.notify_request import mixed

pytestmark = [SECURITY_SESSION_POSTGRES_MARK, pytest.mark.asyncio]


async def arrange(run, monkeypatch, free=1):
    sample = run.lab
    fx = await sms_lab(sample, monkeypatch, category="notice", free=free)
    await sample.write(
        "policy.advance",
        **sample.proposal(
            version=3,
            owner_generation=1,
            channels=["wecom_app", "sms"],
            free_limit=free,
            daily_segments=80,
            auto_sms=True,
        ),
    )
    body = NotifySend.model_validate(mixed(fx.request().content_spec.model_dump(), fx.phone))
    with audit_principal_scope(), correlation_scope():
        with pytest.raises(ApiError):
            await fx.send(body)
        configure_fallback(sample.settings, sample.aid)
        receipt = await fx.send(body)
        assert await fx.send(body) == receipt
    assert [leg.status for leg in receipt.legs] == [
        "ready" if free else "blocked_approval",
        "blocked_dependency",
    ]
    assert not fx.admission.estimates
    assert not await coordinator.handoff(sample.settings, receipt.order_no)
    if not free:
        user = sample.people[2]
        draft = (await review.list_orders(user, number=receipt.order_no)).items[0]
        cfg = sample.settings
        cfg.notify_flags["paid_fallback"] = False
        with pytest.raises(ApiError):
            await act(sample, draft, user)
        configure_fallback(cfg, sample.aid)
        before = await quota(sample)
        # run 夹具已为主通道创建了另一笔独立工作。
        baseline = await work(sample)
        assert baseline == (1, 0)
        assert draft.sms_segments > 1
        await sample.write("budget.advance", version=2, daily_segments=draft.sms_segments - 1)
        await refresh_leases(sample)
        with pytest.raises(ApiError) as exc:
            await act(sample, draft, user)
        assert exc.value.status_code == 403
        assert await quota(sample) == before and await work(sample) == baseline
        assert (await review.list_orders(user, number=draft.order_no)).items == [draft]
        await sample.write("budget.advance", version=3, daily_segments=draft.sms_segments)
        await refresh_leases(sample)
        approved = await act(sample, draft, user)
        assert [leg.status for leg in approved.legs] == ["ready", "blocked_dependency"]
    async with sample.db.begin() as db:
        row = (
            await db.execute(
                text("""UPDATE notify_outbox w SET status='published',
          next_check_at=now()+interval '30 sec'
          FROM notify_leg l JOIN notify_order o USING(order_id)
          WHERE w.resource_id=l.leg_id AND o.order_no=:n
          RETURNING w.id,w.resource_id,w.generation,o.order_id"""),
                {"n": receipt.order_no},
            )
        ).one()
        sms = await db.scalar(
            text("SELECT leg_id FROM notify_leg WHERE order_id=:o AND channel='sms'"),
            {"o": row.order_id},
        )
        assert not await acquire(db, sms)
    run.ref = Reference(row.id, row.resource_id, row.generation)
    return fx, receipt.order_no, row.order_id


async def invoke(run, case):
    if case == "expired":
        await run.work("UPDATE notify_leg SET status='expired' WHERE leg_id=:resource_id")
        return
    if case != "accepted":
        run.wire.replies.extend(
            [
                MockReply(
                    body=encode(
                        {"errcode": 0, "access_token": "mock-access-only", "expires_in": 7200}
                    )
                ),
                MockReply(
                    body=encode({"errcode": 81013, "msgid": "conflicting"})
                    if case == "unknown"
                    else encode({"errcode": 81013})
                ),
            ]
        )
    expected = {"accepted": "accepted_by_provider", "unknown": "unknown_pending"}.get(
        case, "rejected_safe"
    )
    assert await run.delivery.run(run.ref) == expected
    assert run.wire.operations == ["token", "application"]


@pytest.mark.parametrize(
    "case",
    [
        "eligible",
        "approved",
        "expired",
        "unknown",
        "accepted",
        "revoked",
        "over_budget",
        "disabled",
        "generation",
        "prior_start",
        "spoofed",
        "template",
    ],
)
async def test_fallback_cas_and_nonpaying_outcomes(run: Run, monkeypatch, case):
    sample = run.lab
    fx, number, oid = await arrange(run, monkeypatch, 0 if case == "approved" else 1)
    await invoke(run, case)
    if case == "revoked":
        await sample.write("credential.revoke", credential_id=sample.cid)
    elif case == "over_budget":
        await sample.write("budget.advance", version=2, daily_segments=0)
    elif case == "disabled":
        sample.settings.notify_flags["paid_fallback"] = False
    elif case == "generation":
        await run.work(
            "UPDATE notify_leg_attempt SET generation=generation+1 WHERE leg_id=:resource_id"
        )
    elif case == "spoofed":
        await run.work("""UPDATE notify_leg_attempt SET reason_code='POLICY_DENIED'
                         WHERE leg_id=:resource_id""")
    elif case == "prior_start":
        await run.work("""INSERT INTO notify_leg_attempt(attempt_id,leg_id,lease_epoch,
            provider_bucket_id,outbox_id,generation,task_seq,worker_id,lease_id,invoke_started_at,
            current_phase)
            SELECT gen_random_uuid(),leg_id,lease_epoch+1,provider_bucket_id,outbox_id,generation,
                    task_seq,worker_id,gen_random_uuid(),invoke_started_at,'invoke_started'
            FROM notify_leg_attempt WHERE leg_id=:resource_id""")
    elif case == "template":
        async with sample.db.begin() as db:
            await db.execute(
                text("UPDATE sms_template SET vendor_state='rejected' WHERE id=:tid"),
                {"tid": fx.tid},
            )
    await refresh_leases(sample)
    with audit_principal_scope(), correlation_scope():
        claims = await asyncio.gather(
            *(coordinator.handoff(sample.settings, number) for _ in range(3))
        )
        assert claims.count(True) == 1
        assert not await coordinator.handoff(sample.settings, number)
    expected = int(case in ("eligible", "approved"))
    async with sample.db.connect() as db:
        state, gen, total, cost, batches, used, parent = (
            await db.execute(
                text("""
          SELECT l.status,l.activation_generation,count(b.sms_batch_id),
                 coalesce(sum(b.quota_cost),0),
                 count(distinct t.id),count(u.id) FILTER(WHERE u.state='committed'),o.overall_status
          FROM notify_leg l JOIN notify_order o USING(order_id)
          LEFT JOIN notify_sms_bridge_map b USING(leg_id)
          LEFT JOIN sms_batch t ON t.id=b.sms_batch_id
          LEFT JOIN usage_reservation u ON u.id=t.usage_reservation_id
          WHERE l.channel='sms' AND l.order_id=:oid
          GROUP BY l.leg_id,o.order_id"""),
                {"oid": oid},
            )
        ).one()
        assert gen == 1 and total == batches == used == expected
        assert (
            await db.execute(
                text("""SELECT actor_app_id,after_val FROM audit_log
           WHERE action='notify.fallback' AND object_id=:n"""),
                {"n": number},
            )
        ).all() == [(sample.aid, {"permitted": bool(expected), "recovery": False})]
        assert (
            await db.scalar(
                text("""SELECT lease_epoch FROM notify_leg
                 WHERE order_id=:oid AND channel='sms'"""),
                {"oid": oid},
            )
            == expected
        )
        assert cost == sum(fx.admission.estimates) if expected else cost == 0
        assert (state == "dispatched_sms") == bool(expected)
        assert state not in ("ready", "bridging", "blocked_dependency")
        assert (
            await db.scalar(
                text("""SELECT count(*) FROM notify_auto_hold WHERE order_id=:oid
                             AND state IN ('held','committed','committed_unknown')"""),
                {"oid": oid},
            )
        ) == expected
        if case == "accepted":
            assert parent == "accepted_by_provider"
        if case == "unknown":
            assert parent in ("queued", "dispatching")
            assert state == "cancelled"


@pytest.mark.parametrize("allow", [False, True])
async def test_abandoned_lease_gates_recovery_and_records_identity(run: Run, monkeypatch, allow):
    sample = run.lab
    fx, number, oid = await arrange(run, monkeypatch)
    await invoke(run, "eligible")

    async def stop(*_):
        raise OSError("stopped")

    async def counts():
        async with sample.db.connect() as db:
            return (
                await db.execute(
                    text("""
              SELECT l.status,l.lease_epoch,l.activation_generation,
                 (SELECT count(*) FROM notify_sms_bridge_map m WHERE m.leg_id=l.leg_id),
                 (SELECT count(*) FROM audit_log a WHERE a.actor_app_id=:aid
                    AND a.object_id=:n AND a.action='notify.fallback')
              FROM notify_leg l WHERE l.order_id=:oid AND l.channel='sms'
            """),
                    {"n": number, "oid": oid, "aid": sample.aid},
                )
            ).one()

    with monkeypatch.context() as lose_audit:
        lose_audit.setattr("app.services.notify.fallback.insert_audit", stop)
        assert not await coordinator.handoff(sample.settings, number)
        assert tuple(await counts()) == ("blocked_dependency", 0, 1, 0, 0)
    with monkeypatch.context() as crash:
        crash.setattr(coordinator, "_process", stop)
        assert not await coordinator.handoff(sample.settings, number)
        assert tuple(await counts()) == ("bridging", 1, 1, 0, 1)
    assert not await coordinator.handoff(sample.settings, number)
    async with sample.db.begin() as db:
        await db.execute(
            text("""UPDATE notify_leg SET lease_until=now()-interval '1s'
               WHERE order_id=:oid AND channel='sms'"""),
            {"oid": oid},
        )
    if not allow:
        sample.settings.notify_flags["paid_fallback"] = False
        sample.settings.notify_approved_flags -= {"paid_fallback"}
    await refresh_leases(sample)
    assert await coordinator.handoff(sample.settings, number)
    state, epoch, generation, mapped, audits = await counts()
    assert (epoch, generation, mapped, audits) == (2, 1, int(allow), 2)
    assert (state == "dispatched_sms") == allow
    assert len(fx.admission.estimates) == int(allow)
    assert not await coordinator.handoff(sample.settings, number)
