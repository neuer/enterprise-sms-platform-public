"""合成单收件人全链路。进程间仅传给本地替身，不向 SMTP 发包。"""

from __future__ import annotations

import asyncio
import sys

import pytest
from sqlalchemy import text

from app.channels import mail_supervisor, wecom
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.core.errors import ApiError
from app.services.notify import orders
from app.services.notify.contracts import NotifySend
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_fixtures import lab as lab
from tests.integration.test_notify_bot_postgres import publish
from tests.integration.test_notify_delivery_postgres import Run
from tests.integration.test_notify_delivery_postgres import run as run
from tests.integration.test_notify_orders_postgres import channel_keys as channel_keys
from tests.integration.test_notify_orders_postgres import payload, refresh_leases

pytestmark = [SECURITY_SESSION_POSTGRES_MARK, pytest.mark.asyncio]


def message(address: str) -> NotifySend:
    data = payload()
    data["content_spec"].update(template_id=3)
    data["strategy"]["ordered_channels"] = ["email"]
    data["auth_envelope"]["service_targets"][0]["channel_coords"] = {"email": address}
    return NotifySend.model_validate(data)


@pytest.mark.parametrize("disconnect", [False, True])
async def test_mail_disconnected_never_reissues(run: Run, monkeypatch, disconnect):
    fixture = f"""from app.channels import mail_child, smtp
from pathlib import Path
smtp._CREDENTIALS=Path({str(wecom._CREDENTIALS)!r})
class Drop(smtp.Synthetic):
    closed=False
    def sendall(self, frame):
        if frame.endswith(b"\\r\\n.\\r\\n"):
            self.closed=True
    def recv(self,n):
        return b"" if self.closed else super().recv(n)
if {disconnect!r}:
    smtp.Synthetic=Drop
mail_child.main()
"""
    monkeypatch.setattr(mail_supervisor, "_ARGV", (sys.executable, "-B", "-c", fixture))
    supervisor = mail_supervisor.Supervisor()
    monkeypatch.setattr(mail_supervisor, "_POOL", supervisor)
    sample = run.lab
    await sample.write(
        "policy.advance",
        **sample.proposal(
            version=2, owner_generation=1, channels=["email"], email_domains=["recipient.invalid"]
        ),
    )
    await sample.write(
        "template.create",
        template_id=3,
        version=1,
        channel="email",
        category="notice",
        source="测试通知 {1}",
        variables=[dict(name="code", pos=1, max_len=28, source="validated_id_regex")],
    )
    await refresh_leases(sample)
    with audit_principal_scope(), correlation_scope():
        actor = await sample.auth()
        for bad in ("user@sub.recipient.invalid", "x@other.invalid", "a,b@recipient.invalid"):
            with pytest.raises(ApiError):
                await orders.send(actor, message(bad))
        receipt = await orders.send(actor, message("oncall@recipient.invalid"))
    # 两个合成应用按账号共用节拍，保留前一次调用的真实冷却窗口。
    async with sample.db.connect() as db:
        delay = await db.scalar(
            text("""SELECT extract(epoch FROM
         greatest(cooldown_until,statement_timestamp())-statement_timestamp())
         FROM notify_target_pacer WHERE provider_bucket_id='smtp-relay'""")
        )
    assert 0 <= delay <= 4
    await asyncio.sleep(float(delay) + 0.02)
    ref = await publish(run, receipt.order_no)
    try:
        assert await run.delivery.run(ref) == (
            "unknown_pending" if disconnect else "accepted_by_provider"
        )
        assert await run.delivery.run(ref) == "skip"
        assert await run.delivery.run(ref) == "skip"
    finally:
        supervisor.close()
    async with sample.db.connect() as db:
        assert (
            await db.scalar(
                text("""SELECT count(*) FROM notify_leg_attempt a
         WHERE a.leg_id=:resource_id AND a.invoke_started_at IS NOT NULL"""),
                ref.wire(),
            )
            == 1
        )
        assert not await db.scalar(
            text("""SELECT EXISTS(SELECT FROM audit_log
          WHERE after_val::text LIKE '%recipient.invalid%')""")
        )
