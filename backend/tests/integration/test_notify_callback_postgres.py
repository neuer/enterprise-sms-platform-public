"""以四个真实职责验证回调版本、撤权、重试、修正与留存。"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.channels.reference import Reference
from app.core.errors import ApiError
from app.notify import callback, results
from app.notify.callback_wire import FIELDS
from app.services.app_management import CallbackUrlValidator
from app.services.crypto import CryptoService, EncryptionContext
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK, set_role_login
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_fixtures import lab as lab
from tests.integration.test_notify_delivery_postgres import Run
from tests.integration.test_notify_delivery_postgres import run as run
from tests.integration.test_notify_orders_postgres import channel_keys as channel_keys

pytestmark = [SECURITY_SESSION_POSTGRES_MARK, pytest.mark.asyncio]
TARGET = "https://10.77.0.1/result"


class Sink:
    def __init__(self) -> None:
        self.status = 200
        self.seen: list[tuple[bytes, dict[str, str]]] = []

    async def post(
        self,
        *,
        url: str,
        raw_body: bytes,
        headers: dict[str, str],
        timeout_s: float,
        follow_redirects: bool,
        approved_ips: tuple[str, ...],
        original_hostname: str,
    ) -> int:
        assert url == TARGET and original_hostname == "10.77.0.1" and approved_ips == ("10.77.0.1",)
        assert not follow_redirects and 0 < timeout_s <= 5
        assert set(json.loads(raw_body)) == FIELDS
        self.seen.append((raw_body, headers))
        return self.status


@dataclass
class Case:
    run: Run
    cb: AsyncEngine
    crypto: CryptoService
    sink: Sink
    oid: UUID

    async def configure(self, url: str = TARGET, *, enable: bool = True) -> None:
        async with self.run.lab.db.begin() as db:
            aid = self.run.lab.aid
            name = await db.scalar(text("SELECT name FROM app WHERE id=:aid"), {"aid": aid})
            sealed = self.crypto.encrypt_bound_packed_text(
                secrets.token_hex(24),
                EncryptionContext(
                    domain="callback-secret",
                    table="app",
                    column="callback_secret_enc",
                    object_id=name,
                ),
            )
            await db.execute(
                text("""UPDATE app SET callback_url=:url,callback_secret_enc=:sealed
                WHERE id=:aid"""),
                {"aid": aid, "url": url, "sealed": sealed},
            )
        if enable:
            await self.run.lab.write("callback.rotate", enabled=True, version=1, key_version=1)

    async def close(
        self, *, active: bool = True, enabled: bool = True, broken: bool = False
    ) -> None:
        if enabled:
            await self.configure()
        assert await self.run.delivery.run(self.run.ref) == (
            "rejected_policy" if broken else "accepted_by_provider"
        )
        await results.scan(self.run.scheduler, asyncio.Event(), callbacks=active)
        async with self.run.lab.db.connect() as db:
            row = (
                await db.execute(
                    text("""SELECT result_version, terminal_at IS NOT NULL,
                payload_expires_at = terminal_at + interval '168 hours',overall_status,failure_code
                FROM notify_order WHERE order_id=:o"""),
                    {"o": self.oid},
                )
            ).one()
            assert tuple(row[:3]) == (1, True, True)
            assert tuple(row[3:]) == (
                ("failed", "POST_CHECK_FAILED") if broken else ("accepted_by_provider", None)
            )

    async def publish(self, n: int = 1) -> Reference:
        async with self.run.lab.db.begin() as db:
            row = (
                await db.execute(
                    text("""UPDATE notify_outbox w SET status='published',
                next_check_at=now()+interval '1 minute' FROM notify_callback_task t
              WHERE w.resource_id=t.task_id AND t.order_id=:o AND t.result_version=:n
              AND w.status='ready' RETURNING w.id,w.resource_id,w.generation"""),
                    {"o": self.oid, "n": n},
                )
            ).one()
        return Reference(*row)

    async def attempt(self, r: Reference, cidr: str = "10.77.0.0/16") -> str:
        return await callback.deliver(
            self.cb, r, self.crypto, CallbackUrlValidator(cidr), self.sink, 5
        )

    async def state(self) -> list[tuple[object, ...]]:
        async with self.run.lab.db.connect() as db:
            return [
                tuple(row)
                for row in (
                    await db.execute(
                        text("""
                SELECT t.result_version,t.status,t.closed_reason,t.retry_count,w.status
                  FROM notify_callback_task t JOIN notify_outbox w ON w.resource_id=t.task_id
                WHERE t.order_id=:o ORDER BY t.result_version"""),
                        {"o": self.oid},
                    )
                ).all()
            ]


@pytest.fixture
async def case(run: Run) -> AsyncIterator[Case]:
    settings = run.lab.settings
    settings.callback_egress_networks = tuple(
        map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
    )
    settings.callback_egress_port_set = (443,)
    settings.environment = "test"
    password = secrets.token_hex(24)
    async with run.lab.db.begin() as db:
        can, old = (
            await db.execute(
                text("SELECT rolcanlogin,rolpassword FROM pg_authid WHERE rolname='sms_callback'")
            )
        ).one()
        oid = await db.scalar(
            text("SELECT order_id FROM notify_leg WHERE leg_id=:resource_id"), run.ref.wire()
        )
        await set_role_login(db, "sms_callback", password, True)
    eng = create_async_engine(
        run.lab.db.url.set(username="sms_callback", password=password), hide_parameters=True
    )
    try:
        yield Case(
            run,
            eng,
            CryptoService(
                aes_keys={1: secrets.token_bytes(32)},
                hmac_keys={1: secrets.token_bytes(32)},
                active_version=1,
            ),
            Sink(),
            oid,
        )
    finally:
        await eng.dispose()
        async with run.lab.db.begin() as db:
            await set_role_login(db, "sms_callback", old, can)


@pytest.mark.parametrize(("active", "enabled"), [(False, False), (True, False), (False, True)])
async def test_double_opt_in(case: Case, active: bool, enabled: bool) -> None:
    await case.close(active=active, enabled=enabled)
    async with case.run.scheduler.begin() as db:
        assert await results.aggregate(db, case.oid, callbacks=True) == 1
    assert not await case.state()


async def test_two_snapshots_once_only_and_retention_clock(case: Case) -> None:
    await case.close()
    r = await case.publish()
    assert await case.attempt(case.run.ref) == "skip"
    assert await case.attempt(Reference(r.id, r.resource_id, 2)) == "skip"
    assert await case.attempt(r) == "delivered"
    assert await case.attempt(r) == "skip"
    async with case.run.lab.db.begin() as db:
        first = await db.scalar(
            text("SELECT terminal_at FROM notify_order WHERE order_id=:id"), {"id": case.oid}
        )
        await db.execute(
            text("UPDATE notify_leg SET status='delivered' WHERE order_id=:id"), {"id": case.oid}
        )

    async def correct() -> int:
        async with case.run.scheduler.begin() as db:
            return await results.aggregate(db, case.oid, callbacks=True)

    assert await asyncio.gather(correct(), correct(), correct()) == [2, 2, 2]
    assert await case.attempt(await case.publish(2)) == "delivered"
    assert [json.loads(raw)["event_kind"] for raw, _ in case.sink.seen] == [
        "order.finished",
        "order.late_corrected",
    ]
    assert await case.state() == [
        (1, "delivered", None, 0, "done"),
        (2, "delivered", None, 0, "done"),
    ]
    async with case.run.lab.db.connect() as db:
        assert (
            await db.scalar(
                text("SELECT terminal_at FROM notify_order WHERE order_id=:id"), {"id": case.oid}
            )
            == first
        )
        assert (
            await db.scalar(
                text("SELECT count(*) FROM callback_task WHERE app_id=:id"),
                {"id": case.run.lab.aid},
            )
            == 0
        )


@pytest.mark.parametrize("action", ["url", "key", "off", "revoke"])
async def test_unstarted_claim_immediately_revoked(case: Case, action: str) -> None:
    await case.close()
    r = await case.publish()
    claim = await callback.take(case.cb, r)
    assert claim
    if action == "off":
        await case.run.lab.write("callback.rotate", enabled=False, version=2, key_version=1)
    elif action == "key":
        await case.configure(enable=False)
    else:
        sql = "status=0" if action == "revoke" else "callback_url='https://10.77.0.2/result'"
        async with case.run.lab.db.begin() as db:
            await db.execute(
                text("UPDATE app SET " + sql + " WHERE id=:id"), {"id": case.run.lab.aid}
            )
    assert await callback.begin(case.cb, claim) is None and not case.sink.seen
    assert await case.state() == [(1, "dead", "CONFIG_CHANGED", 0, "done")]


async def test_exact_retry_windows_and_dead(case: Case) -> None:
    await case.close()
    case.sink.status = 403
    for i, minutes in enumerate((1, 5, 15, 60, 240)):
        r = await case.publish()
        assert await case.attempt(r) == "retrying"
        assert await case.state() == [(1, "retrying", None, i + 1, "ready")]
        async with case.run.lab.db.begin() as db:
            remaining, aligned = (
                await db.execute(
                    text("""SELECT
               extract(epoch from t.next_retry_at-clock_timestamp()),
               t.next_retry_at=w.not_before AND w.next_check_at=w.not_before
               FROM notify_callback_task t JOIN notify_outbox w ON t.task_id=w.resource_id
               WHERE w.id=:id"""),
                    r.wire(),
                )
            ).one()
            assert aligned and minutes * 60 - 10 < remaining <= minutes * 60
            await db.execute(
                text(
                    "UPDATE notify_callback_task SET next_retry_at=now() WHERE task_id=:resource_id"
                ),
                r.wire(),
            )
            await db.execute(
                text("UPDATE notify_outbox SET not_before=now(),next_check_at=now() WHERE id=:id"),
                r.wire(),
            )
    assert await case.attempt(await case.publish()) == "dead"
    assert await case.state() == [(1, "dead", "RETRY_EXHAUSTED", 5, "done")]
    assert len(case.sink.seen) == 6 and all(pair == case.sink.seen[0] for pair in case.sink.seen)


async def test_reap_late_ack_stale_and_deadline(case: Case) -> None:
    await case.close()
    r = await case.publish()
    claim = await callback.take(case.cb, r)
    assert claim and await callback.begin(case.cb, claim)
    assert await callback.begin(case.cb, claim) is None
    async with case.run.lab.db.begin() as db:
        hours = await db.scalar(
            text("""SELECT extract(epoch FROM expires_at-not_before)/3600
                 FROM notify_outbox WHERE id=:id"""),
            r.wire(),
        )
        assert hours == 24
        await db.execute(
            text("""UPDATE notify_callback_task SET
           invoke_started_at=now()-interval '31 seconds',lease_until=now()-interval '1 second'
             WHERE task_id=:resource_id"""),
            r.wire(),
        )
    await results.scan(case.run.scheduler, asyncio.Event(), callbacks=True)
    assert await case.state() == [(1, "retrying", None, 1, "ready")]
    async with case.cb.begin() as db:
        assert await callback.apply(db, "ack", r.resource_id, claim) == "stale"
    async with case.run.lab.db.begin() as db:
        await db.execute(
            # 到期时间属于不可变身份。只在夹具内替换同一条合成工作，模拟跨日重启。
            text("""WITH snapshot AS (
                  DELETE FROM notify_outbox WHERE id=:id AND kind='notify_callback'
                    AND status='ready' RETURNING *
                )
                INSERT INTO notify_outbox(id,kind,resource_id,generation,priority_weight,
                    not_before,expires_at,status,next_check_at,created_at)
                SELECT id,kind,resource_id,generation,priority_weight,now()-interval '2 hours',
                    now()-interval '1 hour',status,now()-interval '2 hours',
                    now()-interval '25 hours'
                FROM snapshot"""),
            r.wire(),
        )
    await results.scan(case.run.scheduler, asyncio.Event(), callbacks=True)
    assert await case.state() == [(1, "dead", "DEADLINE", 1, "expired")]


async def test_cidr_both_boundaries(case: Case) -> None:
    with pytest.raises(ApiError):
        await case.configure("https://192.0.2.4/result")
    await case.close()
    assert await case.attempt(await case.publish(), "192.168.0.0/16") == "dead"
    assert not case.sink.seen and await case.state() == [(1, "dead", "PERMANENT", 0, "done")]


async def test_sealed_failure_reaches_wire(case: Case, tmp_path: Path) -> None:
    (tmp_path / "channel-private").write_bytes(base64.b64encode(secrets.token_bytes(32)))
    await case.close(broken=True)
    assert await case.attempt(await case.publish()) == "delivered"
    assert json.loads(case.sink.seen[0][0])["reason_code"] == "POST_CHECK_FAILED"
