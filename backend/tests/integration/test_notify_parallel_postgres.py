"""多受众、受限内容、逐腿授权及部分送达。仅一次性 PG，出站全为本进程替身。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app.channels.reference import Reference
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.core.errors import ApiError
from app.notify import results
from app.notify.plan import encode
from app.notify.release import disabled_flags
from app.services.notify import coordinator, orders, review
from app.services.notify.contracts import NotifySend
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_fixtures import Lab
from tests.integration.notify_fixtures import lab as lab
from tests.integration.notify_sms_fixtures import sms_lab
from tests.integration.test_notify_delivery_postgres import Run
from tests.integration.test_notify_delivery_postgres import run as run
from tests.integration.test_notify_orders_postgres import channel_keys as channel_keys
from tests.integration.test_notify_orders_postgres import payload, refresh_leases
from tests.integration.test_notify_review_postgres import act
from tests.test_notify_parallel import APPROVED

pytestmark = [
    SECURITY_SESSION_POSTGRES_MARK,
    pytest.mark.asyncio,
    pytest.mark.usefixtures("channel_keys"),
]


def switches(sample: Lab) -> None:
    sample.settings.notify_flags = {
        **disabled_flags(),
        **{
            k: True
            for k in (
                "rest_v2",
                "channel",
                "publisher",
                "approval",
                "inline",
                "parallel",
                "sms_bridge",
            )
        },
    }
    sample.settings.notify_approved_flags = frozenset(
        k for k, v in sample.settings.notify_flags.items() if v
    )
    sample.settings.is_production = False
    sample.settings.notify_channel_targets = encode([dict(APPROVED, app_id=sample.aid)]).decode()


async def test_parallel_webhook_registry_and_partial(run: Run):
    sample = run.lab
    switches(sample)
    await sample.write(
        "policy.advance",
        **sample.proposal(version=2, owner_generation=1, channels=["webhook", "wecom_app"]),
    )
    await sample.write(
        "template.create",
        template_id=1,
        version=1,
        channel="webhook",
        category="notice",
        source="同一事件 {1}",
        variables=[dict(name="code", pos=1, max_len=30, source="text")],
        aliases=[dict(alias_id="alerts", alias_version=1, account="sink")],
    )
    await refresh_leases(sample)
    body = payload()
    body["strategy"].update(mode="parallel", ordered_channels=["webhook", "wecom_app"])
    body["auth_envelope"]["service_targets"][0]["channel_coords"].update(webhook="alerts")
    request = NotifySend.model_validate(body)
    cfg = sample.settings
    with audit_principal_scope(), correlation_scope():
        subject = await sample.auth()
        cfg.notify_flags["parallel"] = False
        with pytest.raises(ApiError):
            await orders.send(subject, request, settings=cfg)
        cfg.notify_flags["parallel"] = True
        forecast = await orders.preview(subject, request, settings=cfg)
        receipt = await orders.send(subject, request, settings=cfg)
        assert len(receipt.legs) == 2 and all(item.status == "ready" for item in receipt.legs)
        assert await orders.send(subject, request, settings=cfg) == receipt
    async with sample.db.begin() as c:
        rows = (
            await c.execute(
                text("""UPDATE notify_outbox w SET status='published',
     next_check_at=now()+interval '30 sec' FROM notify_leg l JOIN notify_order o USING(order_id)
            WHERE w.resource_id=l.leg_id AND o.order_no=:n
            RETURNING w.id,w.resource_id,w.generation,l.channel,o.order_id,o.plan_digest,
                      o.payload_bytes,l.queued_bytes,o.recipient_cost"""),
                {"n": receipt.order_no},
            )
        ).all()
        assert len(rows) == 2 and rows[0].plan_digest == forecast.plan_digest
        assert rows[0].recipient_cost == 1
        assert rows[0].payload_bytes == sum(r.queued_bytes for r in rows)
    # API 受理后的目标审批表发生变化。不得转投，另一条合法腿继续。
    run.delivery.settings = run.delivery.settings.model_copy(
        update={
            "notify_channel_targets": encode(
                [dict(APPROVED, app_id=sample.aid, path="/v2/duty/other")]
            ).decode()
        }
    )
    for row in rows:
        status = await run.delivery.run(Reference(row.id, row.resource_id, row.generation))
        assert status == ("rejected_policy" if row.channel == "webhook" else "accepted_by_provider")
    assert run.wire.operations == ["token", "application"]
    async with run.scheduler.begin() as db:
        assert await results.aggregate(db, rows[0].order_id, callbacks=False) == 1
    with audit_principal_scope(), correlation_scope():
        final = await orders.query(await sample.auth("query"), biz_id=request.biz_id)
        assert final.overall_status == "partial_delivered" and final.result_version == 1


async def test_inline_twenty_recipients_and_rejections(lab: Lab):
    switches(lab)
    await lab.write(
        "policy.advance",
        **lab.proposal(
            version=2,
            owner_generation=1,
            channels=["email", "wecom_app"],
            email_domains=["recipient.invalid"],
            free_limit=20,
            max_recipients=20,
            inline={"email": True},
        ),
    )
    body = payload(
        content_spec={"kind": "inline_ast", "subject": "告警", "inline_markdown": "检查状态"},
        expires_at=(datetime.now(UTC) + timedelta(hours=4)).isoformat(),
    )
    body["strategy"]["ordered_channels"] = ["email"]
    body["auth_envelope"]["service_targets"] = [
        {"recipient_ref": f"item{i}", "channel_coords": {"email": f"actor{i}@recipient.invalid"}}
        for i in range(20)
    ]
    request = NotifySend.model_validate(body)
    await refresh_leases(lab)
    async with lab.db.begin() as c:
        await c.execute(
            text("INSERT INTO sensitive_word(word,created_by) VALUES('本次受限','local')")
        )
    with audit_principal_scope(), correlation_scope():
        subject = await lab.auth()
        assert (await orders.capabilities(subject, settings=lab.settings)).max_recipients == 20
        lab.settings.notify_flags["inline"] = False
        with pytest.raises(ApiError):
            await orders.send(subject, request, settings=lab.settings)
        lab.settings.notify_flags["inline"] = True
        for raw in ("本次受限", "本 次 受 限", "{1}", "html@corp.invalid"):
            rejected = NotifySend.model_validate(
                {**body, "content_spec": {**body["content_spec"], "inline_markdown": raw}}
            )
            with pytest.raises(ApiError):
                await orders.send(subject, rejected, settings=lab.settings)
        preview = await orders.preview(subject, request, settings=lab.settings)
        assert not preview.requires_human_approval
        r = await orders.send(subject, request, settings=lab.settings)
        assert len(r.legs) == 20
        assert await orders.send(subject, request, settings=lab.settings) == r
    async with lab.db.begin() as c:
        counts = (
            await c.execute(
                text("""SELECT count(*),count(distinct l.leg_id),count(w.id),
                count(s.target_ciphertext),count(l.template_id),sum(l.queued_bytes),
                max(o.payload_bytes),max(o.recipient_cost),count(distinct provider_bucket_id)
            FROM notify_order o JOIN notify_leg l USING(order_id)
            JOIN notify_leg_target_secret s USING(leg_id)
            JOIN notify_outbox w ON l.leg_id=w.resource_id WHERE o.app_id=:a"""),
                {"a": lab.aid},
            )
        ).one()
        assert counts[:5] == (20, 20, 20, 20, 0)
        assert counts[5] == counts[6] and counts[7:] == (20, 1)
        assert not await c.scalar(
            text("""SELECT EXISTS (SELECT FROM audit_log
          WHERE after_val::text LIKE '%recipient.invalid%' OR after_val::text LIKE '%检查状态%')""")
        )


async def test_mixed_rechecks_both_templates_and_admits_one_sms(lab: Lab, monkeypatch):
    fake = await sms_lab(lab, monkeypatch, category="notice", free=0)
    switches(lab)
    await lab.write(
        "policy.advance",
        **lab.proposal(
            version=3,
            owner_generation=1,
            channels=["wecom_app", "sms"],
            free_limit=0,
            daily_segments=80,
            auto_sms=True,
        ),
    )
    await refresh_leases(lab)
    body = payload()
    sms = fake.request()
    target = body["auth_envelope"]["service_targets"][0]
    target["channel_coords"]["sms"] = fake.phone
    body["strategy"].update(
        mode="parallel", ordered_channels=["wecom_app", "sms"], allow_sms=True, max_sms_segments=4
    )
    body["content_spec"] = {
        "kind": "mixed",
        "primary": body["content_spec"],
        "sms": sms.content_spec.model_dump(),
    }
    request = NotifySend.model_validate(body)
    with audit_principal_scope(), correlation_scope():
        actor = await lab.auth()
        preview = await orders.preview(actor, request, settings=lab.settings)
        assert preview.requires_human_approval and preview.estimated_sms_segments > 0
        for key in ("primary", "sms"):
            changed = {
                **body["content_spec"],
                key: {**body["content_spec"][key], "variables": {"code": "change"}},
            }
            estimate = await orders.preview(
                actor,
                NotifySend.model_validate({**body, "content_spec": changed}),
                settings=lab.settings,
            )
            assert estimate.plan_digest != preview.plan_digest
        receipt = await fake.send(request)
    assert len(receipt.legs) == 2 and all(leg.status == "blocked_approval" for leg in receipt.legs)
    approver = lab.people[2]
    draft = (await review.list_orders(approver, number=receipt.order_no)).items[0]
    assert draft.recipient_cost == 1
    approved = await act(lab, draft, approver)
    assert [leg.status for leg in approved.legs] == ["ready", "ready"]
    with audit_principal_scope(), correlation_scope():
        await refresh_leases(lab)
        assert await coordinator.handoff(lab.settings, draft.order_no)
        assert not await coordinator.handoff(lab.settings, draft.order_no)
    assert fake.admission.estimates == [preview.estimated_sms_segments]
