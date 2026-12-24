"""同事务短信桥接，把竞争、提交丢应答与迟到失效全部落到数据库断言。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from asyncpg.exceptions import CannotConnectNowError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.auth.accounts import ApplicationPrincipal
from app.core.auth.notify import notify_pool
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.notify.bridge import Bridge
from app.services.idempotency import IdempotencyConflict
from app.services.pipeline.contracts import AcceptCommitUnknown, BatchCommand, StoredBatch
from app.services.pipeline_repository import SqlPipelineStore
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_bridge_fixtures import Budget, Marker, paid
from tests.integration.notify_fixtures import Lab
from tests.integration.notify_fixtures import lab as lab
from tests.integration.test_inflight_ambiguous_commit_postgres import _command
from tests.test_notify_connections import refusing_pool

pytestmark = [SECURITY_SESSION_POSTGRES_MARK, pytest.mark.asyncio]


class Projection(Marker):
    def __init__(self) -> None:
        super().__init__()
        self.values: dict[str, tuple[int, int]] = {}

    async def eval(self, script: str, n: int, *data: str) -> int:
        assert n % 2 == 0 and len(data) == n + n // 2 * 3
        for i in range(n // 2):
            v, rev, exp = map(int, data[n + 3 * i : n + 3 * i + 3])
            assert exp > 0 and v >= 0 and rev > 0
            self.values[data[2 * i]] = (v, rev)
        return n // 2


@dataclass
class Ready:
    b: Budget
    ref: Bridge
    command: BatchCommand
    store: SqlPipelineStore

    async def save(self, c: BatchCommand | None = None) -> StoredBatch:
        cmd = c or self.command
        with audit_principal_scope(cmd.principal), correlation_scope(uuid4()):
            return await self.store.save_bridge(cmd, self.ref)

    async def count(self) -> tuple[int, ...]:
        async with self.b.lab.db.connect() as db:
            return tuple(
                (
                    await db.execute(
                        text("""SELECT
                (SELECT count(*) FROM sms_batch WHERE app_id=:a),
                (SELECT count(*) FROM sms_message m JOIN sms_batch b ON b.id=m.batch_id
                  WHERE b.app_id=:a),
                (SELECT count(*) FROM idempotency_record WHERE app_id=:a
                  AND scope_kind='notify_bridge'),
                (SELECT count(*) FROM notify_sms_bridge_map WHERE leg_id=:leg),
                (SELECT count(*) FROM usage_reservation WHERE app_id=:a AND state='committed'),
                (SELECT count(*) FROM notify_bridged_sms_batches WHERE app_id=:a),
                (SELECT count(*) FROM audit_log WHERE actor_app_id=:a AND action='message_send'),
                (SELECT count(*) FROM outbox_event e JOIN sms_batch b
                   ON e.aggregate_id=b.batch_no WHERE b.app_id=:a AND e.event_type='batch.ready')
             """),
                        {"a": self.b.lab.aid, "leg": self.ref.leg},
                    )
                ).one()
            )


@pytest.fixture
async def ready(lab: Lab, request: pytest.FixtureRequest) -> Ready:
    sign = "q-" + uuid4().hex[:16]
    async with lab.db.begin() as db:
        name = await db.scalar(text("SELECT name FROM app WHERE id=:a"), {"a": lab.aid})
        tid = await db.scalar(
            text("""INSERT INTO sms_template(name_enc,content_enc,
             dept,vendor_state,created_by) VALUES(decode(repeat('af',48),'hex'),
              decode(repeat('bc',48),'hex'),'测试部','approved','local') RETURNING id""")
        )
        sid = await db.scalar(
            text("""INSERT INTO sms_sign(name,vendor_state,created_by)
             VALUES(:n,'approved','local') RETURNING id"""),
            {"n": sign},
        )
        stamp = await db.scalar(
            text("""SELECT sha256(content_enc ||
          convert_to(coalesce(var_specs,'[]'::jsonb)::text,'UTF8'))
            FROM sms_template WHERE id=:id"""),
            {"id": tid},
        )
    budget = await paid(lab, tid=tid, sid=sid)
    bridge = replace(await budget.lease(), template_stamp=stamp)
    projection = Projection()
    budget.ledger.redis = projection

    async def quota(rid: UUID) -> None:
        await budget.ledger.reserve_quota(
            rid,
            app_id=lab.aid,
            dept="测试部",
            category="notice",
            date_key=budget.day.strftime("%Y%m%d"),
            cost=1,
            app_limit=300,
            dept_limit=150000,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )

    # 每次都先完成真实 COMMIT，再丢失返回值。新协调器只凭数据库重新领取。
    loss = getattr(request, "param", None)
    if loss:

        async def before_disconnect() -> None:
            if loss != "lease":
                await budget.hold(bridge)
            if loss in ("reservation", "quota"):
                result = await budget.reserve(bridge)
                if loss == "quota":
                    await quota(result.reservation_id)
            raise ConnectionResetError("lost acknowledgement")

        with pytest.raises(ConnectionResetError):
            await before_disconnect()
        async with lab.db.begin() as db:
            snapshot = (
                await db.execute(
                    text("""
                SELECT (SELECT hold_id FROM notify_auto_hold WHERE leg_id=:l) h,
                       (SELECT id FROM usage_reservation WHERE app_id=:a) r,
                       (SELECT count(*) FROM notify_sms_bridge_map WHERE leg_id=:l) n
            """),
                    {"l": budget.leg, "a": lab.aid},
                )
            ).one()
            assert snapshot.n == 0 and (snapshot.h is not None) == (loss != "lease")
            assert (snapshot.r is not None) == (loss in ("reservation", "quota"))
            await db.execute(
                text("UPDATE notify_leg SET lease_until=now() WHERE leg_id=:l"), {"l": budget.leg}
            )
        prior = bridge
        bridge = replace(await budget.lease(), template_stamp=stamp)
        assert bridge.epoch == prior.epoch + 1 and bridge.lease != prior.lease
        if snapshot.h is not None:
            assert bridge.hold == snapshot.h
        with pytest.raises(DBAPIError):
            await budget.hold(prior)
    assert await budget.hold(bridge) == bridge.biz
    usage = await budget.reserve(bridge)
    if loss in ("reservation", "quota"):
        assert usage.reservation_id == snapshot.r
    await quota(usage.reservation_id)
    async with lab.db.connect() as db:
        assert (
            await db.scalar(
                text("""
            SELECT count(*) FROM usage_quota_entry e
            JOIN usage_reservation r ON r.id=e.reservation_id
            WHERE r.app_id=:a AND r.quota_cost=1 AND r.state='reserved'
        """),
                {"a": lab.aid},
            )
            == 3
        )
    assert projection.values
    store = SqlPipelineStore(lab.settings)
    lane = await store.reserve_in_flight_chunks(lab.aid, 1, 100)
    cmd = _command(
        app_id=lab.aid,
        biz_id=bridge.biz,
        fingerprint=budget.digest,
        inflight_id=lane.id,
        inflight_generation=lane.generation,
    )
    cmd = replace(
        cmd,
        dept="测试部",
        principal=ApplicationPrincipal(lab.aid, name, "测试部"),
        template_id=tid,
        sign_name=f"【{sign}】",
        scope_kind="notify_bridge",
        request_hash_key_version=1,
        usage_reservation_id=usage.reservation_id,
    )
    return Ready(budget, bridge, cmd, store)


@pytest.mark.parametrize("ready", [None, "lease", "hold", "reservation", "quota"], indirect=True)
async def test_three_writers_and_replay(ready: Ready) -> None:
    first = await asyncio.gather(
        *(ready.save(replace(ready.command, batch_no=uuid4().hex)) for _ in range(3))
    )
    result = await ready.save()
    assert result.idempotent and all(row.batch_no == result.batch_no for row in first)
    assert sum(not item.idempotent for item in first) == 1
    assert await ready.count() == (1,) * 8
    assert await ready.b.counts() == (0, 0, 1, 1, 1, 0)
    for change in (
        {"request_hash": "c" * 64},
        {"request_hash_key_version": 2},
        {"sign_name": "other"},
    ):
        with pytest.raises(IdempotencyConflict):
            await ready.save(replace(ready.command, **change))
    assert not await ready.b.ledger.request_unlinked_release(
        ready.command.usage_reservation_id,
        event_id="usage:" + str(ready.command.usage_reservation_id) + ":ambiguous-save",
    )
    assert await ready.count() == (1,) * 8


async def test_cross_transaction_finish_refused(ready: Ready) -> None:
    async with notify_pool("accept").begin() as db:
        with pytest.raises(DBAPIError) as failure:
            await db.execute(
                text("""SELECT public.notify_finish_sms(:leg,:g,:lease,:epoch,:h,
                        1,1,now())"""),
                ready.ref.identity(),
            )
        assert failure.value.orig.sqlstate == "P0002"
    assert await ready.count() == (0,) * 8


@pytest.mark.parametrize("target", ["template", "sign"])
async def test_sign_or_template_invalidated(ready: Ready, target: str) -> None:
    async with ready.b.lab.db.begin() as db:
        if target == "sign":
            await db.execute(
                text("UPDATE sms_sign SET vendor_state='rejected' WHERE ('【'||name||'】')=:n"),
                {"n": ready.command.sign_name},
            )
        else:
            await db.execute(
                text("UPDATE sms_template SET vendor_state='rejected' WHERE id=:i"),
                {"i": ready.command.template_id},
            )
    with pytest.raises(IdempotencyConflict):
        await ready.save()
    assert await ready.count() == (0,) * 8
    assert await ready.b.counts() == (1, 1, 0, 0, 1, 0)


async def test_last_fence_expired_rolls_back_every_write(
    ready: Ready, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import pipeline_repository

    real = pipeline_repository._record_send_audit_and_consume_import

    async def delay(db, *args):
        await real(db, *args)
        await db.execute(
            text("""UPDATE notify_leg SET lease_until=clock_timestamp()
            WHERE leg_id=:leg"""),
            ready.ref.identity(),
        )

    monkeypatch.setattr(pipeline_repository, "_record_send_audit_and_consume_import", delay)
    with pytest.raises(DBAPIError) as failure:
        await ready.save()
    assert failure.value.orig.sqlstate == "P6001"
    assert await ready.count() == (0,) * 8 and await ready.b.counts() == (1, 1, 0, 0, 1, 0)
    rid = ready.command.usage_reservation_id
    assert await ready.b.ledger.request_unlinked_release(
        rid, event_id=f"usage:{rid}:acceptance-failed"
    )


async def test_missing_final_commit_response_only_checks_mapping(
    ready: Ready, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = ready.store._engine()

    class Lost:
        writes = 0
        reads = 0

        @asynccontextmanager
        async def begin(self):
            self.writes += 1
            async with engine.begin() as db:
                yield db
            raise ConnectionResetError("lost commit reply")

        def connect(self):
            self.reads += 1
            return engine.connect()

    simulated = Lost()
    monkeypatch.setattr(ready.store, "_engine", lambda: simulated)
    result = await ready.save()
    assert result.idempotent and result.batch_no == ready.command.batch_no
    assert simulated.writes == simulated.reads == 1
    assert await ready.count() == (1,) * 8


@pytest.mark.fault_injection
@pytest.mark.idempotency
async def test_lost_commit_and_unavailable_lookup_preserve_one_sms(
    ready: Ready, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实提交后丢响应，另借连接也被拒绝。只允许后续按原映射确认。"""
    engine = ready.store._engine()
    writes = 0

    @asynccontextmanager
    async def lose_reply() -> AsyncIterator[AsyncConnection]:
        nonlocal writes
        writes += 1
        async with engine.begin() as db:
            yield db
        raise ConnectionResetError("lost commit reply")

    async with refusing_pool(CannotConnectNowError) as down:
        read = Mock(wraps=down.connect)
        lost = SimpleNamespace(begin=lose_reply, connect=read)
        with monkeypatch.context() as patch:
            patch.setattr(ready.store, "_engine", lambda: lost)
            with pytest.raises(AcceptCommitUnknown, match="bridge lookup unavailable"):
                await ready.save()
    assert writes == 1
    read.assert_called_once_with()
    assert await ready.count() == (1,) * 8
    assert await ready.b.counts() == (0, 0, 1, 1, 1, 0)
    confirmed = await ready.save()
    assert confirmed.idempotent and confirmed.batch_no == ready.command.batch_no
    assert await ready.count() == (1,) * 8
