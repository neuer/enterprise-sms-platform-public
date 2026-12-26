"""隔离集群内通过真实登录角色、业务鉴权锁和签名触发器准备通知样本。"""

from __future__ import annotations

import base64
import os
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.requests import Request

from app.core.auth.admin_authorization import AdminAuthorization
from app.core.auth.jwt import JwtClaims
from app.core.auth.notify import Scope, Subject, authenticate
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.core.runtime_resources import close_runtime_resources
from app.notify.plan import encode
from app.notify.pressure import record
from app.notify.release import disabled_flags
from app.services.admin_step_up import admin_intent
from app.services.notify.config import Handover, parse_command
from app.services.notify.management import configure, parameters
from tests.integration.audit_fixtures import _create_admin
from tests.integration.auth_flow_fixtures import _create_local, _restore_signing_key, set_role_login
from tests.integration.pipeline_postgres_fixtures import insert_app_on_conn
from tests.support.notify_channel import APPROVED_WEBHOOK


def request(key: str, ip: str = "127.0.0.1", *, mcp: bool = False) -> Request:
    header = (b"authorization", b"Bearer " + key.encode()) if mcp else (b"x-api-key", key.encode())
    return Request({"type": "http", "headers": [header], "client": (ip, 3245)})


@dataclass
class Lab:
    db: AsyncEngine
    admin: JwtClaims
    people: list[JwtClaims]
    aid: int
    pid: str
    policy: str
    cid: str
    key: SecretStr
    settings: Any

    def proposal(self, **kw: Any) -> dict[str, object]:
        return dict(
            {
                "principal_id": self.pid,
                "policy_id": self.policy,
                "channels": ["wecom_app"],
                "categories": ["notice"],
                "lanes": ["bulk"],
                "max_recipients": 1,
                "free_limit": 1,
            },
            **kw,
        )

    def bound(self) -> dict[str, object]:
        return {"principal_id": self.pid, "owner_generation": 1}

    async def write(
        self, op: str, *, actor: JwtClaims | None = None, **kw: Any
    ) -> SecretStr | None:
        user = actor or self.admin
        change = parse_command(encode({"op": op, "app_id": self.aid, **kw}))
        permit = (
            None
            if isinstance(change, Handover)
            else AdminAuthorization.from_claims(
                user, admin_intent("notify_configure", str(change.app_id), parameters(change))
            )
        )
        with correlation_scope():
            return await configure(user, change, permit)

    async def auth(
        self,
        scope: Scope = "send",
        key: SecretStr | None = None,
        *,
        mcp: bool = False,
        ip: str = "127.0.0.1",
    ) -> Subject:
        return await authenticate(
            request((key or self.key).get_secret_value(), ip, mcp=mcp),
            "mcp" if mcp else "rest",
            scope,
        )


def enable_parallel(sample: Lab) -> None:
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
    sample.settings.notify_channel_targets = encode(
        [dict(APPROVED_WEBHOOK, app_id=sample.aid)]
    ).decode()


async def refresh_leases(lab: Lab) -> None:
    """ASGITransport 不启动 lifespan，显式产生一次独立监控进程心跳。"""
    async with lab.db.begin() as db:
        await record(db, "control", (True, True))
        await record(db, "broker", (True, True))


@pytest.fixture
def channel_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> X25519PrivateKey:
    """每个用例独立生成通道密钥，仅替换本次规划所需的文件。"""
    private = X25519PrivateKey.generate()
    for name, data in (
        ("_BINDING", os.urandom(32)),
        ("_PUBLIC", private.public_key().public_bytes_raw()),
    ):
        key = tmp_path / name
        key.touch(mode=0o600)
        key.write_bytes(base64.b64encode(data))
        monkeypatch.setattr("app.services.notify.planning." + name, key)
    return private


async def counts(lab: Lab) -> dict[str, int]:
    """读取受理涉及的事实行数，供无副作用与幂等性对照。"""
    names = (
        "notify_order",
        "notify_leg",
        "notify_outbox",
        "notify_target_pacer",
        "notify_leg_target_secret",
        "notify_idempotency",
        "notify_intent_guard",
        "notify_intent_biz_map",
        "notify_order_jti",
        "sms_batch",
        "usage_reservation",
        "outbox_event",
    )
    async with lab.db.connect() as db:
        return {
            n: int((await db.execute(text("SELECT count(*) FROM " + n))).scalar_one())
            for n in names
        }


async def _actor(owner: AsyncEngine, role: str, dept: str) -> JwtClaims:
    login = "ql-" + uuid4().hex[:12]
    aid, iid, _, _ = await _create_local(owner, login)
    async with owner.begin() as c:
        version = await c.scalar(
            text("""UPDATE user_account SET role=:role,dept=:dept
          WHERE id=:id RETURNING security_version"""),
            {"role": role, "dept": dept, "id": aid},
        )
    return JwtClaims(aid, iid, "local", login, dept=dept, role=role, security_version=version)


@pytest.fixture
async def lab(
    flow_owner: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Lab]:
    assert os.environ["SMS_ISOLATED_TEST_DATABASE"]
    owner = flow_owner
    password = secrets.token_hex(24)
    signing = secrets.token_bytes(32)
    pepper = tmp_path / "pepper"

    pepper.touch(mode=0o600)
    pepper.write_bytes(base64.b64encode(secrets.token_bytes(32)))
    monkeypatch.setattr("app.core.auth.notify._PEPPER", pepper)
    monkeypatch.setattr("app.core.runtime_resources._audit_context_key", lambda _: signing)
    urls = {
        role: owner.url.set(username="sms_" + role, password=password)
        for role in ("auth", "accept")
    }
    settings = SimpleNamespace(database_url=urls["accept"], database_url_for=urls.__getitem__)
    monkeypatch.setattr("app.core.auth.notify.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.notify.management.get_settings", lambda: settings)
    principal = await _create_admin(owner, login="admin-" + uuid4().hex[:12])
    async with owner.begin() as db:
        roles = (
            await db.execute(
                text("""SELECT rolname,rolcanlogin,rolpassword FROM pg_authid
                  WHERE rolname IN ('sms_auth','sms_accept')""")
            )
        ).all()
        assert len(roles) == 2
        for role, _, _ in roles:
            await set_role_login(db, role, password, True)
        old = await db.scalar(
            text("SELECT key_material FROM audit_context_signing_key WHERE key_kind='principal'")
        )
        await db.execute(
            text("""INSERT INTO audit_context_signing_key(key_kind,key_material)
                  VALUES ('principal',:key) ON CONFLICT(key_kind)
                  DO UPDATE SET key_material=excluded.key_material"""),
            {"key": signing},
        )
        aid = await insert_app_on_conn(db, uuid4().hex, api_key_hash=secrets.token_hex(32))
        await db.execute(
            text("""UPDATE app SET dept='测试部',allowed_ips=ARRAY['127.0.0.1/32'],
                  allowed_categories='verify,notice',daily_quota=2000 WHERE id=:aid"""),
            {"aid": aid},
        )
        version = await db.scalar(
            text("SELECT security_version FROM user_account WHERE id=:id"),
            {"id": principal.account_id},
        )
    try:
        admin = JwtClaims(
            principal.account_id,
            principal.identity_id,
            "local",
            principal.login_name,
            role="admin",
            dept=principal.dept,
            security_version=version,
        )
        people = [
            await _actor(owner, role, dept)
            for role, dept in [
                ("operator", "测试部"),
                ("operator", "测试部"),
                ("approver", "测试部"),
                ("approver", "测试部"),
                ("approver", "外部"),
            ]
        ]
        sample = Lab(
            owner,
            admin,
            people,
            aid,
            str(uuid4()),
            str(uuid4()),
            str(uuid4()),
            SecretStr(""),
            settings,
        )
        with audit_principal_scope(), correlation_scope():
            await sample.write("budget.advance", version=1, daily_segments=100)
            await sample.write(
                "principal.create",
                **sample.proposal(),
                kind="standard_service",
                name="service",
                owner_id=people[0].account_id,
            )
            secret = await sample.write(
                "credential.create",
                **sample.bound(),
                credential_id=sample.cid,
                scopes=["discover", "templates", "preview", "send", "query"],
                ttl_seconds=900,
            )
            assert secret is not None
            sample.key = secret
            await sample.write(
                "template.create",
                template_id=1,
                version=1,
                channel="wecom_app",
                category="notice",
                source="测试通知 {1}",
                variables=[{"name": "code", "pos": 1, "max_len": 30, "source": "text"}],
            )
            yield sample
    finally:
        await close_runtime_resources()
        async with owner.begin() as db:
            for role, can, previous in roles:
                await set_role_login(db, role, previous, can)
            await _restore_signing_key(db, "principal", old)
        pepper.unlink(missing_ok=True)
