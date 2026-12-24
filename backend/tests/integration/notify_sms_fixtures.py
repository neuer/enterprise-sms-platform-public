"""一次性 PG16 中真实模板、签名、版本化授权、用量预留与投影替身。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.core.audit import audit_uuid_ref
from app.notify.admission import Slots
from app.notify.plan import encode
from app.notify.release import disabled_flags
from app.services.crypto import EncryptionContext, get_crypto_service
from app.services.notify import orders
from app.services.notify.contracts import NotifyReceipt, NotifySend
from tests.integration.notify_fixtures import Lab
from tests.integration.test_notify_bridge_postgres import Projection
from tests.integration.test_notify_orders_postgres import payload, refresh_leases


class Control(Projection):
    async def eval(self, script: str, n: int, *data: str) -> int:
        if str(data[0]).startswith("ratelimit:"):
            return 1
        return await super().eval(script, n, *data)


class Admission:
    def __init__(self) -> None:
        self.estimates: list[int] = []

    async def authorize(self, **fields: int) -> None:
        self.estimates.append(fields["estimated_segments"])


@dataclass
class SmsLab:
    lab: Lab
    category: str
    sign: str
    tid: int
    sid: int
    source: str
    phone: str
    admission: Admission

    def request(self, **overrides: object) -> NotifySend:
        verify = self.category == "verify"
        value = payload(
            category=self.category,
            lane="realtime" if verify else "bulk",
            otp_expires_at=(datetime.now(UTC) + timedelta(minutes=4)).isoformat()
            if verify
            else None,
        )
        value["auth_envelope"]["service_targets"][0]["channel_coords"] = {"sms": self.phone}
        value["strategy"].update(ordered_channels=["sms"], allow_sms=True, max_sms_segments=4)
        value["content_spec"].update(
            template_kind="sms_v1",
            template_id=self.tid,
            variables={"otp_code": "583279"} if verify else {"code": "值班提醒"},
        )
        return NotifySend.model_validate({**value, **overrides})

    async def send(self, data: NotifySend | None = None) -> NotifyReceipt:
        await refresh_leases(self.lab)
        return await orders.send(
            await self.lab.auth(), data or self.request(), settings=self.lab.settings, slots=Slots()
        )


async def sms_lab(
    lab: Lab,
    monkeypatch: pytest.MonkeyPatch,
    *,
    category: str = "verify",
    length: int = 58,
    free: int = 1,
) -> SmsLab:
    from tests.test_blacklist import _SnapshotRedis

    cache = _SnapshotRedis()
    monkeypatch.setattr("app.services.pipeline_repository.redis_client", lambda *_: cache)
    admission = Admission()
    control = Control()
    monkeypatch.setattr(
        "app.services.notify.sms_pipeline.resolve_send_admission_guard", lambda _: admission
    )
    monkeypatch.setattr("app.services.notify.sms_pipeline.redis_client", lambda *_: control)
    lab.settings.notify_flags = {
        **disabled_flags(),
        "rest_v2": True,
        "sms_bridge": True,
        "approval": True,
    }
    lab.settings.notify_approved_flags = frozenset({"rest_v2", "sms_bridge", "approval"})
    lab.settings.is_production = False
    lab.settings.vendor_mock = True
    lab.settings.redis_control_url = "mock"
    await lab.write(
        "policy.advance",
        **lab.proposal(
            version=2,
            owner_generation=1,
            channels=["sms"],
            auto_sms=True,
            daily_segments=80,
            lanes=["realtime", "bulk"],
            categories=["verify", "notice"],
            free_limit=free,
        ),
    )
    sign = "q-" + audit_uuid_ref(uuid4())[:8]
    verify = category == "verify"
    limit = 8 if verify else 20
    source = "测" * length + "{1}尾"
    crypto = get_crypto_service()
    async with lab.db.begin() as db:
        sid = await db.scalar(
            text("""INSERT INTO sms_sign(name,vendor_state,created_by)
         VALUES(:sign,'approved','local') RETURNING id"""),
            {"sign": sign},
        )
        tid = await db.scalar(text("SELECT nextval(pg_get_serial_sequence('sms_template','id'))"))

        def protected(column: str, domain: str, raw: str) -> bytes:
            return crypto.encrypt_bound_packed_text(
                raw, EncryptionContext(domain, "sms_template", column, str(tid))
            )

        await db.execute(
            text("""INSERT INTO sms_template(id,name_enc,content_enc,
                var_specs,dept,vendor_state,created_by)
         VALUES(:tid,:name,:body,CAST(:spec AS jsonb),'测试部','approved','local')"""),
            {
                "tid": tid,
                "name": protected("name_enc", "sms-template-name", "测试"),
                "body": protected("content_enc", "sms-template-content", source),
                "spec": encode([{"pos": 1, "max_len": limit}]).decode(),
            },
        )
        await db.execute(
            text("UPDATE app SET blacklist_check=true WHERE id=:aid"), {"aid": lab.aid}
        )
    await lab.write(
        "template.create",
        template_id=tid,
        version=1,
        channel="sms",
        sign_id=sid,
        category=category,
        variables=[
            {
                "name": "otp_code" if verify else "code",
                "pos": 1,
                "max_len": limit,
                "source": "host_injected" if verify else "text",
            }
        ],
    )
    return SmsLab(lab, category, sign, tid, sid, source, "1" + str(uuid4().int)[-10:], admission)
