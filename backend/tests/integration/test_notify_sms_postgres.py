"""真实受理角色、v1 流水线和 v2 提交结果。只以隔离集群合成订单验证。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.exceptions import InvalidTag
from sqlalchemy import text

from app.core.auth.notify import notify_pool
from app.core.errors import ApiError
from app.notify.admission import Slots
from app.notify.plan import digest
from app.services.billing import calculate_segments
from app.services.content_protection import decrypt_batch_display_content
from app.services.crypto import EncryptionContext, get_crypto_service
from app.services.notify import coordinator, orders
from app.services.notify.contracts import NotifyPreview
from app.services.notify.planning import prepare
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_fixtures import Lab
from tests.integration.notify_fixtures import lab as lab
from tests.integration.notify_sms_fixtures import SmsLab, sms_lab
from tests.integration.test_notify_orders_postgres import channel_keys as channel_keys
from tests.integration.test_notify_orders_postgres import refresh_leases

pytestmark = [
    SECURITY_SESSION_POSTGRES_MARK,
    pytest.mark.asyncio,
    pytest.mark.usefixtures("channel_keys"),
]


@pytest.fixture
async def unmasked_legacy(lab: Lab) -> AsyncIterator[None]:
    """模拟关闭 v1 选项，退出测试时精确恢复原配置。"""
    async with lab.db.begin() as db:
        old = (
            await db.execute(
                text("SELECT value FROM sys_config WHERE key='verify_otp_mask' FOR UPDATE")
            )
        ).scalar_one()
        await db.execute(text("UPDATE sys_config SET value='false' WHERE key='verify_otp_mask'"))
    try:
        yield
    finally:
        async with lab.db.begin() as db:
            await db.execute(
                text("UPDATE sys_config SET value=:old WHERE key='verify_otp_mask'"), {"old": old}
            )


@pytest.mark.usefixtures("unmasked_legacy")
async def test_verify_handoff_no_mask_toggle(
    lab: Lab, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fake = await sms_lab(lab, monkeypatch)
    actor = await lab.auth()
    request = fake.request()
    code = request.content_spec.variables["otp_code"]
    await refresh_leases(lab)
    preview_data = NotifyPreview.model_validate(request.model_dump(exclude={"biz_id"}))
    estimate = await orders.preview(actor, preview_data, settings=lab.settings)
    assert not estimate.requires_human_approval
    full = "测" * 58 + code + "尾"
    assert estimate.estimated_sms_segments == calculate_segments(f"【{fake.sign}】" + full) == 2
    receipt = await fake.send(request)
    assert receipt.legs[0].status == "dispatched_sms"
    assert await fake.send(request) == receipt
    assert fake.admission.estimates == [2]
    crypto = get_crypto_service()
    async with lab.db.begin() as db:
        row = (
            await db.execute(
                text("""SELECT b.batch_no,b.display_content_enc,b.send_content_enc,
           b.segments,b.sign_name,m.phone_mask,h.state,r.state usage_state,
           b.quota_cost,s.phone_mask AS stored
          FROM sms_batch b JOIN sms_message m ON m.batch_id=b.id
          JOIN notify_sms_bridge_map bm ON bm.sms_batch_id=b.id
          JOIN notify_auto_hold h ON h.leg_id=bm.leg_id
          JOIN notify_sms_slot s ON s.leg_id=bm.leg_id
          JOIN usage_reservation r ON b.usage_reservation_id=r.id
          WHERE b.app_id=:a"""),
                {"a": lab.aid},
            )
        ).one()
        display = decrypt_batch_display_content(crypto, row.display_content_enc, row.batch_no)
        assert display == "测" * 58 + "*" * len(code) + "尾"
        assert row.phone_mask == row.stored != fake.phone
        assert row.usage_state == row.state == "committed"
        assert row.sign_name == f"【{fake.sign}】" and row.quota_cost == row.segments == 2
        assert (
            crypto.decrypt_bound_packed_text(
                row.send_content_enc,
                EncryptionContext("sms-content", "sms_batch", "send_content_enc", row.batch_no),
            )
            == full
        )
        with pytest.raises(InvalidTag):
            decrypt_batch_display_content(crypto, row.send_content_enc, row.batch_no)
        assert not await db.scalar(
            text("""SELECT EXISTS(SELECT FROM notify_outbox x
           JOIN notify_leg l ON l.leg_id=x.resource_id JOIN notify_order o ON o.order_id=l.order_id
             WHERE o.app_id=:a)"""),
            {"a": lab.aid},
        )
        for value in (code, fake.phone):
            assert value not in str(receipt.model_dump()) + caplog.text
            assert not await db.scalar(
                text("""SELECT EXISTS(SELECT FROM audit_log
               WHERE actor_app_id=:a AND POSITION(:v IN coalesce(after_val::text,''))>0)"""),
                {"a": lab.aid, "v": value},
            )


async def _queued(fake: SmsLab) -> str:
    """模拟父单提交后进程退出，不调用交付。"""
    actor = await fake.lab.auth()
    request = fake.request()
    await refresh_leases(fake.lab)
    async with notify_pool("accept").begin() as db:
        plan = await prepare(db, actor, request, "send", fake.lab.settings)
        receipt = await orders._persist(
            db, actor, request, plan, digest({"plan_digest": plan.digest, "biz_id": request.biz_id})
        )
    return receipt.order_no


async def test_locked_bridge_does_not_stall_next_order(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    """先到的订单被锁定时释放桥接槽位，锁解除后仍只能为原单建一次批次。"""
    fake = await sms_lab(lab, monkeypatch, category="notice")
    first, second = await _queued(fake), await _queued(fake)
    # 共享隔离库可能有其他用例遗留的待恢复单。保留完整调度谓词，只限本应用。
    scoped = coordinator._DUE.text.replace(
        "WHERE l.channel='sms'", "WHERE o.app_id=:app AND l.channel='sms'"
    )
    monkeypatch.setattr(coordinator, "_DUE", text(scoped).bindparams(app=lab.aid))
    async with lab.db.begin() as db:
        await db.execute(
            text("""UPDATE notify_leg l SET created_at=clock_timestamp()-interval '10 seconds'
                      FROM notify_order o WHERE o.order_id=l.order_id AND o.app_id=:a"""),
            {"a": lab.aid},
        )
    cursor = coordinator.BridgeCursor()
    async with lab.db.begin() as db:
        await db.execute(
            text("SELECT order_id FROM notify_order WHERE order_no=:n FOR UPDATE"),
            {"n": first},
        )
        async with asyncio.timeout(2):
            assert not await coordinator.handoff(lab.settings, first)
            assert not await coordinator.handoff(lab.settings, cursor=cursor)
        assert await coordinator.handoff(lab.settings, cursor=cursor)
        assert (
            await db.scalar(text("SELECT count(*) FROM sms_batch WHERE app_id=:a"), {"a": lab.aid})
            == 1
        )
    assert await coordinator.handoff(lab.settings, cursor=cursor)
    assert not await coordinator.handoff(lab.settings, first)
    assert not await coordinator.handoff(lab.settings, second)
    async with lab.db.connect() as db:
        assert (
            await db.scalar(text("SELECT count(*) FROM sms_batch WHERE app_id=:a"), {"a": lab.aid})
            == 2
        )


@pytest.mark.parametrize("action", ["restart", "revoke", "replace", "transpose", "late", "closed"])
async def test_staged_inputs(lab: Lab, monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    fake = await sms_lab(lab, monkeypatch, category="notice")
    number = await _queued(fake)
    if action == "revoke":
        await lab.write("template.disable", template_id=fake.tid, version=1, channel="sms")
    if action == "transpose":
        other = await _queued(fake)
        async with lab.db.begin() as db:
            await db.execute(
                text("""UPDATE notify_sms_slot s SET render_material_enc=(
             SELECT r.render_material_enc FROM notify_sms_slot r JOIN notify_order o USING(order_id)
              WHERE o.order_no=:other)
             WHERE s.order_id=(SELECT order_id FROM notify_order WHERE order_no=:n)"""),
                {"n": number, "other": other},
            )
    if action == "replace":
        async with lab.db.begin() as db:
            await db.execute(
                text("UPDATE sms_template SET content_enc=:new WHERE id=:id"),
                {
                    "id": fake.tid,
                    "new": get_crypto_service().encrypt_bound_packed_text(
                        "替换{1}",
                        EncryptionContext(
                            "sms-template-content", "sms_template", "content_enc", str(fake.tid)
                        ),
                    ),
                },
            )
    if action == "late":
        async with lab.db.begin() as db:
            await db.execute(
                text("""UPDATE notify_leg SET hard_expires_at=now()-interval '1 second'
                WHERE order_id=(SELECT order_id FROM notify_order WHERE order_no=:n)"""),
                {"n": number},
            )
    if action == "closed":
        lab.settings.notify_flags["sms_bridge"] = False
        assert not await coordinator.handoff(lab.settings, number)
        with pytest.raises(ApiError):
            await fake.send()
    else:
        assert await coordinator.handoff(lab.settings, number)
        assert not await coordinator.handoff(lab.settings, number)
    receipt = await orders.query(await lab.auth(), order_no=number)
    async with lab.db.begin() as db:
        n = await db.scalar(text("SELECT count(*) FROM sms_batch WHERE app_id=:a"), {"a": lab.aid})
        assert n == int(action == "restart")
    if action == "restart":
        assert receipt.legs[0].status == "dispatched_sms"
    elif action == "closed":
        assert receipt.legs[0].status == "ready"
    else:
        assert receipt.overall_status == "failed" and receipt.legs[0].status == "rejected_policy"
        expected = "POLICY_DENIED" if action in ("revoke", "late") else "POST_CHECK_FAILED"
        assert receipt.failure_code == expected


@pytest.mark.parametrize("cause", ["blacklist", "quota", "frequency", "policy"])
async def test_zero_batch_closure(lab: Lab, monkeypatch: pytest.MonkeyPatch, cause: str) -> None:
    fake = await sms_lab(lab, monkeypatch, category="verify" if cause == "frequency" else "notice")
    existing = 0
    if cause == "frequency":
        async with lab.db.begin() as db:
            await db.execute(
                text("UPDATE app SET freq_override=CAST(:spec AS jsonb) WHERE id=:a"),
                {"a": lab.aid, "spec": '{"verify_per_minute":1,"verify_per_day":1}'},
            )
        initial = await fake.send()
        assert initial.legs[0].status == "dispatched_sms"
        existing = 1
    if cause == "quota":
        async with lab.db.begin() as db:
            await db.execute(text("UPDATE app SET daily_quota=1 WHERE id=:a"), {"a": lab.aid})
    if cause == "blacklist":
        protected = get_crypto_service().protect_phone(fake.phone, table="blacklist")
        async with lab.db.begin() as db:
            await db.execute(
                text("""INSERT INTO blacklist(phone_hmac,phone_mask,phone_enc,
                     key_version,created_by)
             VALUES(:h,:m,:e,:k,'local')"""),
                {
                    "h": protected.phone_hmac,
                    "m": protected.phone_mask,
                    "e": protected.phone_enc,
                    "k": protected.key_version,
                },
            )
    number = await _queued(fake)
    if cause == "policy":
        await lab.write("budget.advance", version=2, daily_segments=0)
    assert await coordinator.handoff(lab.settings, number)
    receipt = await orders.query(await lab.auth(), order_no=number)
    assert (
        receipt.failure_code
        == {
            "quota": "QUOTA_EXCEEDED",
            "blacklist": "BLACKLISTED",
            "frequency": "FREQUENCY_LIMIT",
            "policy": "POLICY_DENIED",
        }[cause]
    )
    async with lab.db.begin() as db:
        counts = (
            await db.execute(
                text("""SELECT (SELECT count(*) FROM sms_batch WHERE app_id=:a),
           (SELECT count(*) FROM usage_reservation WHERE app_id=:a AND state<>'released'),
           (SELECT count(*) FROM notify_auto_hold WHERE app_id=:a AND state='held'),
           (SELECT count(*) FROM notify_sms_bridge_map m JOIN notify_leg l USING(leg_id)
              JOIN notify_order o ON o.order_id=l.order_id WHERE o.app_id=:a),
           (SELECT count(*) FROM notify_callback_task WHERE app_id=:a),
           (SELECT count(*) FROM notify_recipient_outcome m JOIN notify_order o USING(order_id)
             WHERE o.order_no=:n AND m.outcome_status='excluded' AND m.exclusion_reason=:reason)
         """),
                {"a": lab.aid, "n": number, "reason": receipt.failure_code},
            )
        ).one()
        assert tuple(counts) == (existing, existing, 0, existing, 0, 1)


async def test_no_reverse_dependency_on_v1_transaction(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = await sms_lab(lab, monkeypatch)
    response = await fake.send()
    async with lab.db.begin() as db:
        oid, bid = (
            await db.execute(
                text("""SELECT h.order_id,b.id FROM notify_auto_hold h JOIN
          notify_sms_bridge_map m USING(leg_id) JOIN sms_batch b ON b.id=m.sms_batch_id
          WHERE b.app_id=:a"""),
                {"a": lab.aid},
            )
        ).one()
        await db.execute(
            text("UPDATE sms_batch SET status='balance_blocked' WHERE id=:b"), {"b": bid}
        )
    await coordinator._aggregate(oid, lab.settings)
    actor = await lab.auth()

    async def leg() -> str:
        return (await orders.query(actor, order_no=response.order_no)).legs[0].status

    assert await leg() == "balance_blocked"
    async with lab.db.begin() as db:
        await db.execute(text("UPDATE sms_batch SET status='completed' WHERE id=:b"), {"b": bid})
        await db.execute(text("UPDATE sms_message SET status='sent' WHERE batch_id=:b"), {"b": bid})
        await coordinator._aggregate(oid, lab.settings)
        assert await leg() == "balance_blocked"
    for before, after in (
        ("sent", "awaiting_report"),
        ("unknown", "unknown_pending"),
        ("delivered", "delivered"),
    ):
        async with lab.db.begin() as db:
            await db.execute(
                text("UPDATE sms_message SET status=:s WHERE batch_id=:b"), {"s": before, "b": bid}
            )
        await coordinator._aggregate(oid, lab.settings)
        assert await leg() == after
    done = await orders.query(actor, order_no=response.order_no)
    assert done.overall_status == "delivered" and done.result_version == 1
    async with lab.db.begin() as db:
        await db.execute(
            text("UPDATE sms_message SET status='unknown' WHERE batch_id=:b"), {"b": bid}
        )
    await coordinator._aggregate(oid, lab.settings)
    assert await orders.query(actor, order_no=response.order_no) == done


async def test_reject_expired_otp(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = await sms_lab(lab, monkeypatch)
    with pytest.raises(ApiError):
        await fake.send(
            fake.request(otp_expires_at=(datetime.now(UTC) - timedelta(seconds=1)).isoformat())
        )


@pytest.mark.parametrize("fault", [ValueError, RuntimeError])
async def test_refresh_cannot_reject_committed_sms(lab: Lab, monkeypatch, caplog, fault) -> None:
    """受理事务的回执有效，桥接后的只读投影故障不能吞单。"""
    fake = await sms_lab(lab, monkeypatch)
    data = fake.request()
    actor = await lab.auth()
    captured = []

    async def observe(db, receipt):
        if captured:
            raise fault("projection-private-data")
        captured.append(receipt)

    await refresh_leases(lab)
    original = await orders.send(actor, data, settings=lab.settings, slots=Slots(), observe=observe)
    assert captured == [original] and original.legs[0].status == "ready"
    assert "notification receipt refresh deferred" in caplog.text
    assert "projection-private-data" not in caplog.text
    updated = await fake.send(data)
    assert updated.order_no == original.order_no and updated.legs[0].status == "dispatched_sms"
    async with lab.db.begin() as db:
        row = (
            await db.execute(
                text("""
                SELECT count(*),count(DISTINCT r.id),count(DISTINCT b.id)
                FROM notify_order o JOIN notify_leg l USING (order_id)
                JOIN notify_sms_bridge_map m ON m.leg_id=l.leg_id
                JOIN sms_batch b ON b.id=m.sms_batch_id
                JOIN usage_reservation r ON r.id=b.usage_reservation_id
                WHERE o.app_id=:aid
            """),
                {"aid": lab.aid},
            )
        ).one()
        assert tuple(row) == (1, 1, 1)
