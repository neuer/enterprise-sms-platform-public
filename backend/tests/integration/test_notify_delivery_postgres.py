"""四次受限调用的事务边界与投递切点，Redis 仅提供本地节拍替身。"""

from __future__ import annotations

import base64
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.channels import pacer
from app.channels.invocation import OutcomeRecord
from app.channels.reference import Reference
from app.core.runtime_resources import ManagedAsyncEngine
from app.notify.reap import Cursor, channel_one
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_delivery_fixtures import Run, issue
from tests.integration.notify_delivery_fixtures import run as run
from tests.integration.notify_fixtures import channel_keys as channel_keys
from tests.integration.notify_fixtures import lab as lab

pytestmark = [SECURITY_SESSION_POSTGRES_MARK, pytest.mark.asyncio]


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
