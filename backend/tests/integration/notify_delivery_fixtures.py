"""真实订单的投递夹具，按用例建立通道、调度连接和模拟接收端。"""

from __future__ import annotations

import base64
import os
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.channels import pacer
from app.channels.delivery import Delivery
from app.channels.reference import Reference
from app.channels.transport import MockWire
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.notify.reap import channel_one
from app.notify.release import disabled_flags
from app.services.notify import orders
from app.services.notify.contracts import NotifySend
from tests.integration.auth_flow_fixtures import set_role_login
from tests.integration.notify_fixtures import Lab, refresh_leases
from tests.support.notify_channel import channel_settings
from tests.support.notify_request import payload


class Control:
    def __init__(self) -> None:
        self.marker = pacer.SCRIPT_ID

    async def execute_command(self, *args: object) -> object:
        if args[0] == "GET":
            return self.marker
        assert args[0] == "EVALSHA" and args[1] == pacer.SCRIPT_ID
        return 1


@dataclass
class Run:
    lab: Lab
    delivery: Delivery
    scheduler: AsyncEngine
    wire: MockWire
    ctrl: Control
    ref: Reference

    async def work(self, sql: str) -> None:
        async with self.lab.db.begin() as db:
            await db.execute(text(sql), self.ref.wire())

    async def past(self, age: int) -> None:
        async with self.lab.db.begin() as db:
            await db.execute(
                text("""UPDATE notify_leg SET lease_until=now()-
              make_interval(secs=>CAST(:age AS float8)) WHERE leg_id=:resource_id"""),
                dict(self.ref.wire(), age=age),
            )

    async def state(self) -> tuple[object, ...]:
        async with self.lab.db.begin() as db:
            return tuple(
                (
                    await db.execute(
                        text("""
               SELECT l.status,w.status,p.active_attempt_id IS NOT NULL,
                   ARRAY(SELECT e.phase FROM notify_channel_attempt_evidence e
                     JOIN notify_leg_attempt a USING(attempt_id) WHERE a.leg_id=l.leg_id
                     ORDER BY a.lease_epoch,e.seq)
               FROM notify_leg l JOIN notify_outbox w ON w.resource_id=l.leg_id
               JOIN notify_target_pacer p USING(provider_bucket_id) WHERE w.id=:id
            """),
                        self.ref.wire(),
                    )
                ).one()
            )

    async def reap(self) -> str:
        return await channel_one(self.scheduler, self.ref.id)


async def issue(lab: Lab) -> Reference:
    with audit_principal_scope(), correlation_scope():
        actor = await lab.auth()
        await refresh_leases(lab)
        item = await orders.send(actor, NotifySend.model_validate(payload()))
    async with lab.db.begin() as c:
        row = (
            await c.execute(
                text("""UPDATE notify_outbox w SET status='published',
                   next_check_at=now()+interval '30 sec'
                 FROM notify_leg l JOIN notify_order o USING(order_id)
                 WHERE w.resource_id=l.leg_id AND o.order_no=:num
                 RETURNING w.id,w.resource_id,w.generation"""),
                {"num": item.order_no},
            )
        ).one()
    return Reference(*row)


@pytest.fixture
async def run(
    lab: Lab, tmp_path: Path, channel_keys: X25519PrivateKey, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Run]:
    assert os.environ["SMS_ISOLATED_TEST_DATABASE"]
    password = secrets.token_hex(24)
    private = tmp_path / "channel-private"
    credentials = tmp_path / "channel-mock"
    private.touch(mode=0o600)
    credentials.touch(mode=0o600)
    private.write_bytes(base64.b64encode(channel_keys.private_bytes_raw()))
    credentials.write_bytes(b'{"mock":true}')
    monkeypatch.setattr("app.channels.invocation._PRIVATE", private)
    monkeypatch.setattr("app.channels.wecom._CREDENTIALS", credentials)
    settings = channel_settings(tmp_path).model_copy(
        update={
            "notify_flags": {**disabled_flags(), "channel": True},
            "notify_approved_flags": frozenset({"channel"}),
        }
    )
    async with lab.db.begin() as c:
        roles = (
            await c.execute(
                text("""SELECT rolname,rolcanlogin,rolpassword FROM pg_authid
                 WHERE rolname in ('sms_channel','sms_scheduler')""")
            )
        ).all()
        assert len(roles) == 2
        for role, _, _ in roles:
            await set_role_login(c, role, password, True)
        await c.execute(
            text("""CREATE TABLE ql_pacer AS SELECT * FROM notify_target_pacer
                   WHERE provider_bucket_id='wecom-app-default'""")
        )
        await c.execute(
            text("DELETE FROM notify_target_pacer WHERE provider_bucket_id='wecom-app-default'")
        )
    chan, scheduler = (
        create_async_engine(lab.db.url.set(username=r, password=password), hide_parameters=True)
        for r in ("sms_channel", "sms_scheduler")
    )
    ctrl = Control()
    wire = MockWire()
    try:
        yield Run(
            lab, Delivery(chan, ctrl, settings, wire), scheduler, wire, ctrl, await issue(lab)
        )
    finally:
        await chan.dispose()
        await scheduler.dispose()
        private.unlink()
        credentials.unlink()
        async with lab.db.begin() as c:
            for role, can, previous in roles:
                await set_role_login(c, role, previous, can)
            await c.execute(
                text("DELETE FROM notify_target_pacer WHERE provider_bucket_id='wecom-app-default'")
            )
            await c.execute(text("INSERT INTO notify_target_pacer SELECT * FROM ql_pacer"))
            await c.execute(text("DROP TABLE ql_pacer"))


async def publish(run: Run, num: str) -> Reference:
    async with run.lab.db.begin() as c:
        r = (
            await c.execute(
                text("""UPDATE notify_outbox w SET status='published',
             next_check_at=clock_timestamp()+interval '30 sec'
        FROM notify_leg l JOIN notify_order o USING(order_id)
        WHERE o.order_no=:n AND w.resource_id=l.leg_id
        RETURNING w.id,w.resource_id,w.generation"""),
                {"n": num},
            )
        ).one()
    return Reference(*r)
