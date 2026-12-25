"""通知回调的模拟接收端与隔离角色，按用例申请和恢复。"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.channels.reference import Reference
from app.notify import callback, results
from app.notify.callback_wire import FIELDS
from app.services.app_management import CallbackUrlValidator
from app.services.crypto import CryptoService, EncryptionContext
from tests.integration.auth_flow_fixtures import set_role_login
from tests.integration.notify_delivery_fixtures import Run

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
