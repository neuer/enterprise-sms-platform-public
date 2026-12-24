"""四次受限调用的事务边界与投递切点，Redis 仅提供本地节拍替身。"""

from __future__ import annotations

import base64
import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from app.channels import pacer
from app.channels.delivery import Delivery
from app.channels.invocation import OutcomeRecord
from app.channels.reference import Reference
from app.channels.transport import MockWire
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.core.runtime_resources import ManagedAsyncEngine
from app.notify.reap import Cursor, channel_one
from app.notify.release import disabled_flags
from app.services.notify import orders
from app.services.notify.contracts import NotifySend
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK, set_role_login
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_fixtures import Lab
from tests.integration.notify_fixtures import lab as lab
from tests.integration.test_notify_orders_postgres import channel_keys as channel_keys
from tests.integration.test_notify_orders_postgres import payload, refresh_leases
from tests.test_notify_channel import channel_settings

pytestmark = [SECURITY_SESSION_POSTGRES_MARK, pytest.mark.asyncio]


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


async def test_happy_one_invoke_and_cross_generation(run: Run) -> None:
    ref = run.ref
    assert await run.delivery.run(Reference(ref.id, ref.resource_id, 2)) == "skip"
    assert await run.delivery.run(ref) == "accepted_by_provider"
    assert await run.delivery.run(ref) == "skip"
    assert run.wire.operations == ["token", "application"]
    assert await run.state() == (
        "accepted_by_provider",
        "done",
        False,
        ["invoke_started", "finished"],
    )
    assert await run.reap() == "closed"


async def test_case_a_unclaimed(run: Run) -> None:
    assert await run.reap() == "skip"
    await run.work("UPDATE notify_outbox SET next_check_at=now() WHERE id=:id")
    assert await run.reap() == "republish"
    assert await run.state() == ("ready", "ready", False, [])
    with pytest.raises(DBAPIError):
        await run.work("UPDATE notify_outbox SET expires_at=expires_at+interval '1 s' WHERE id=:id")
    async with run.lab.db.begin() as db:
        await db.execute(
            text("UPDATE notify_outbox SET status='done' WHERE id=:id"), run.ref.wire()
        )
        await db.execute(
            text("UPDATE notify_leg SET activation_generation=2 WHERE leg_id=:resource_id"),
            run.ref.wire(),
        )
        work = await db.scalar(
            text("""INSERT INTO notify_outbox(id,kind,resource_id,generation,
           priority_weight,status,next_check_at,created_at,expires_at,not_before)
           VALUES(gen_random_uuid(),'channel_attempt',:resource_id,2,1,'ready',now(),
                  now()-interval '5 s',now()-interval '1 s',now()-interval '2 s') RETURNING id"""),
            run.ref.wire(),
        )
    run.ref = Reference(work, run.ref.resource_id, 2)
    assert await run.reap() == "closed_unclaimed"
    assert await run.state() == ("expired", "expired", False, [])
    assert not run.wire.operations


@pytest.mark.parametrize(
    ("initial", "expected", "abort"), [("8", "4", False), ("2", "2", False), ("8", "4", True)]
)
async def test_channel_reap_planning_is_local(
    run: Run, initial: str, expected: str, abort: bool
) -> None:
    """真实回收只在当前事务收窄规划范围。提交和回滚后复用同一条连接。"""
    setting = text("SELECT pg_backend_pid(),current_setting('join_collapse_limit')")
    async with run.scheduler.connect() as db:
        previous = (await db.execute(setting)).one()

    class AbortReap(Exception):
        pass

    class Probe(Cursor):
        @asynccontextmanager
        async def transaction(self, engine: ManagedAsyncEngine) -> AsyncIterator[AsyncConnection]:
            async with super().transaction(engine) as db:
                await db.execute(
                    text("SELECT set_config('join_collapse_limit',:value,true)"), {"value": initial}
                )
                yield db
                assert (await db.execute(setting)).one() == (previous[0], expected)
                assert await db.scalar(text("SHOW lock_timeout")) == "100ms"
                if abort:
                    raise AbortReap

    await run.work("UPDATE notify_outbox SET next_check_at=now() WHERE id=:id")
    if abort:
        with pytest.raises(AbortReap):
            await channel_one(run.scheduler, run.ref.id, cursor=Probe())
    else:
        assert await channel_one(run.scheduler, run.ref.id, cursor=Probe()) == "republish"
    async with run.scheduler.connect() as db:
        assert (await db.execute(setting)).one() == previous
    assert await run.state() == ("ready", "published" if abort else "ready", False, [])
    assert not run.wire.operations


async def test_case_b_renew_and_requeue(run: Run) -> None:
    item = await run.delivery.claim(run.ref)
    assert item
    first = await run.delivery.renew(item)
    second = await run.delivery.renew(item)
    assert (second - first).total_seconds() == 15 and (
        second - item.lease_until
    ).total_seconds() == 30
    with pytest.raises(DBAPIError):
        await run.delivery.renew(item)
    assert await run.reap() == "skip"
    await run.past(1)
    assert await run.reap() == "requeued_uninvoked"
    assert await run.state() == ("ready", "ready", False, ["reaped_uninvoked"])
    await run.work("UPDATE notify_outbox SET status='published' WHERE id=:id")
    with pytest.raises(DBAPIError):
        await run.delivery.begin(item)
    assert await run.delivery.run(run.ref) == "accepted_by_provider"
    assert run.wire.operations == ["token", "application"]


async def test_case_c_commit_unconfirmed_and_fence(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticket = await run.delivery.claim(run.ref)
    assert ticket
    real = run.delivery.engine.begin

    @asynccontextmanager
    async def lost_reply():
        async with real() as db:
            yield db
        raise OSError("commit reply missing")

    with monkeypatch.context() as patch:

        class Broken:
            def begin(self):
                return lost_reply()

        patch.setattr(run.delivery, "engine", Broken())
        with pytest.raises(OSError):
            await run.delivery.begin(ticket)
    assert await run.state() == ("executing", "published", True, ["invoke_started"])
    assert not run.wire.operations
    assert await run.delivery.run(run.ref) == "skip"
    await run.past(1)
    with pytest.raises(DBAPIError) as exc:
        async with run.scheduler.begin() as c:
            await c.execute(text("SELECT reap_channel_attempt(:id,true)"), run.ref.wire())
    assert exc.value.orig.sqlstate == "42501"
    assert await run.reap() == "awaiting_fence"
    await run.past(13)
    assert await run.reap() == "fenced_unknown_pending"
    assert await run.state() == (
        "unknown_pending",
        "done",
        False,
        ["invoke_started", "reaped_unknown"],
    )
    async with run.lab.db.begin() as db:
        assert await db.scalar(
            text("""SELECT p.cooldown_until>=a.finished_at+interval '3334 ms'
             FROM notify_target_pacer p JOIN notify_leg_attempt a USING(provider_bucket_id)
             WHERE a.attempt_id=:attempt_id"""),
            ticket.identity(),
        )
    result = OutcomeRecord("accepted_by_provider", "PROVIDER_OK")
    assert await run.delivery.finish(ticket, result) == "unknown_pending"
    assert await run.state() == (
        "unknown_pending",
        "done",
        False,
        ["invoke_started", "reaped_unknown", "late_reported"],
    )
    assert await run.delivery.run(run.ref) == "skip"
    assert await run.delivery.run(await issue(run.lab)) == "deferred"
    assert not run.wire.operations


async def test_call_ends_after_lease(run: Run) -> None:
    ticket = await run.delivery.claim(run.ref)
    assert ticket
    permit = await run.delivery.begin(ticket)
    assert permit
    outcome = await run.delivery.invoke(ticket, permit)
    assert run.wire.operations == ["token", "application"]
    await run.past(1)
    assert await run.delivery.finish(ticket, outcome) == "executing"
    assert await run.state() == (
        "executing",
        "published",
        True,
        ["invoke_started", "late_reported"],
    )
    await run.past(15)
    assert await run.reap() == "fenced_unknown_pending"
    assert await run.delivery.run(run.ref) == "skip"
    assert run.wire.operations == ["token", "application"]


async def test_controller_fails_before_start(run: Run) -> None:
    run.ctrl.marker = "stale"
    with pytest.raises(pacer.PacerOffline):
        await run.delivery.run(run.ref)
    assert await run.state() == ("executing", "published", False, [])
    assert not run.wire.operations
    await run.past(1)
    assert await run.reap() == "requeued_uninvoked"


async def test_post_check_evidence_from_opening(run: Run, tmp_path: Path) -> None:
    (tmp_path / "channel-private").write_bytes(base64.b64encode(secrets.token_bytes(32)))
    assert await run.delivery.run(run.ref) == "rejected_policy"
    assert not run.wire.operations
    async with run.lab.db.connect() as c:
        assert (
            await c.scalar(
                text("""SELECT reason_code FROM notify_leg_attempt
          WHERE leg_id=:resource_id"""),
                run.ref.wire(),
            )
            == "POST_CHECK_FAILED"
        )
