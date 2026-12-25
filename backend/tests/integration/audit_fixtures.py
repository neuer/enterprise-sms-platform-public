"""真实审计与 sms_accept/sms_send 运行角色共享夹具（不依赖固定数据库 ID）。"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from app.core.auth.accounts import SecurityPrincipal
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.core.runtime_resources import (
    bind_connection_system_audit,
    close_runtime_resources,
)
from scripts_support.maintain_partitions import maintain
from tests.support.crypto_fixtures import make_crypto

PRINCIPAL_KEY = bytes.fromhex("11" * 32)
SYSTEM_REALTIME_KEY = bytes.fromhex("22" * 32)
RAW_REPLAY_PRINCIPAL_KEY = bytes.fromhex("33" * 32)
_ROOT = Path(__file__).resolve().parents[3]


def _system_audit_function_sql() -> str:
    """从 schema.sql 取出当前触发器函数，供快照库尚未升到 0078 时安装。"""
    schema = (_ROOT / "schema.sql").read_text(encoding="utf-8")
    start = schema.index("CREATE OR REPLACE FUNCTION enforce_live_audit_principal()")
    end = schema.index("REVOKE ALL ON FUNCTION enforce_live_audit_principal()")
    return schema[start:end].rstrip().rstrip(";")


async def _create_admin(owner: AsyncEngine, login: str) -> SecurityPrincipal:
    """为需要独立提交的管理写入场景创建合成主体。"""
    async with owner.begin() as connection:
        return await insert_admin_on_conn(connection, login)


async def insert_admin_on_conn(connection: AsyncConnection, login: str) -> SecurityPrincipal:
    """在调用方的事务内插入本地管理员，账户与关联业务记录一并生效。"""
    normalized = login.lower()
    account_id = int(
        (
            await connection.execute(
                text(
                    """
                    INSERT INTO user_account(display_name,dept,role)
                    VALUES(:login,'平台部','admin') RETURNING id
                    """
                ),
                {"login": login},
            )
        ).scalar_one()
    )
    provider_id = int(
        (
            await connection.execute(
                text("SELECT id FROM auth_provider WHERE code='local'")
            )
        ).scalar_one()
    )
    identity_id = int(
        (
            await connection.execute(
                text(
                    """
                    INSERT INTO auth_identity(
                      account_id,provider_id,login_name,
                      normalized_login_name,external_subject
                    ) VALUES(
                      :account_id,:provider_id,:login,:login,:external_subject
                    ) RETURNING id
                    """
                ),
                {
                    "account_id": account_id,
                    "provider_id": provider_id,
                    "login": normalized,
                    "external_subject": f"local:{normalized}",
                },
            )
        ).scalar_one()
    )
    return SecurityPrincipal(account_id, identity_id, login, "平台部", "admin")


async def _insert_blocked_batch(owner: AsyncEngine, batch_no: str) -> None:
    """构造处于 balance_blocked 状态的测试批次。"""
    async with owner.begin() as connection:
        await connection.execute(
            text(
                """
                INSERT INTO sms_batch(
                  batch_no,category,channel,dept,content,
                  display_content_enc,send_content_enc,status
                ) VALUES(
                  :batch_no,'notice','web','平台部','[encrypted]',
                  :ciphertext,:ciphertext,'balance_blocked'
                )
                """
            ),
            {"batch_no": batch_no, "ciphertext": b"ciphertext-only"},
        )


@pytest.fixture
async def accept_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AsyncEngine, URL]]:
    """授权真实 sms_accept 登录并绑定人类审计签名密钥。"""
    owner_url = make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"])
    password = uuid4().hex
    owner = create_async_engine(owner_url)
    database = owner_url.database
    async with owner.begin() as connection:
        await connection.execute(
            text(f"ALTER ROLE sms_accept WITH LOGIN PASSWORD '{password}'")
        )
        if database:
            await connection.execute(
                text(f'GRANT CONNECT ON DATABASE "{database}" TO sms_accept')
            )
        existing = await connection.scalar(
            text(
                """
                SELECT key_material FROM audit_context_signing_key
                WHERE key_kind='principal'
                """
            )
        )
        if existing is None:
            await connection.execute(
                text(
                    """
                    INSERT INTO audit_context_signing_key(key_kind,key_material,updated_at)
                    VALUES ('principal',:key,now())
                    """
                ),
                {"key": PRINCIPAL_KEY},
            )
            principal_key = PRINCIPAL_KEY
        else:
            principal_key = bytes(existing)
    monkeypatch.setattr(
        "app.core.runtime_resources._audit_context_key",
        lambda name: principal_key if name == "audit_context_key" else None,
    )
    accept_url = owner_url.set(username="sms_accept", password=password)
    try:
        yield owner, accept_url
    finally:
        await close_runtime_resources()
        await owner.dispose()


@pytest.fixture
async def send_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AsyncEngine, URL]]:
    """授权真实 sms_send 登录并绑定 realtime 系统审计签名密钥。"""
    owner_url = make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"])
    password = uuid4().hex
    owner = create_async_engine(owner_url)
    database = owner_url.database
    async with owner.begin() as connection:
        await connection.execute(
            text(f"ALTER ROLE sms_send WITH LOGIN PASSWORD '{password}'")
        )
        if database:
            await connection.execute(
                text(f'GRANT CONNECT ON DATABASE "{database}" TO sms_send')
            )
        await connection.execute(
            text(
                """
                INSERT INTO audit_context_signing_key(key_kind,key_material,updated_at)
                VALUES ('system:realtime',:key,now())
                ON CONFLICT (key_kind) DO UPDATE
                  SET key_material=EXCLUDED.key_material,updated_at=now()
                """
            ),
            {"key": SYSTEM_REALTIME_KEY},
        )
        await connection.exec_driver_sql(_system_audit_function_sql())
        await connection.execute(text("GRANT INSERT ON audit_log TO sms_send"))
        await connection.execute(
            text("GRANT USAGE, SELECT ON SEQUENCE audit_log_id_seq TO sms_send")
        )
    monkeypatch.setattr(
        "app.core.runtime_resources._audit_context_key",
        lambda name: (
            SYSTEM_REALTIME_KEY
            if name == "audit_system_realtime_context_key"
            else PRINCIPAL_KEY
            if name == "audit_context_key"
            else None
        ),
    )
    send_url = owner_url.set(username="sms_send", password=password)
    try:
        yield owner, send_url
    finally:
        await close_runtime_resources()
        await owner.dispose()


@pytest.fixture(autouse=True)
async def live_audit_principal(
    accept_runtime: tuple[AsyncEngine, URL],
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> AsyncIterator[SecurityPrincipal]:
    """为导入本夹具的模块自动绑定真实可验证的管理员审计主体。"""
    owner, _ = accept_runtime
    principal = await _create_admin(owner, login="audit-admin")
    if hasattr(request.module, "stable_admin"):
        monkeypatch.setattr(request.module, "stable_admin", lambda: principal)
    async with owner.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO "
                "local_credential(identity_id,password_hash,must_change_password) "
                "VALUES(:id,'synthetic-hash',false)"
            ),
            {"id": principal.identity_id},
        )
    try:
        with audit_principal_scope(principal), correlation_scope():
            yield principal
    finally:
        async with owner.begin() as connection:
            await connection.execute(
                text("DELETE FROM local_credential WHERE identity_id=:id"),
                {"id": principal.identity_id},
            )
            await connection.execute(
                text("DELETE FROM audit_log WHERE actor_account_id=:id"),
                {"id": principal.account_id},
            )
            await connection.execute(
                text("DELETE FROM auth_identity WHERE id=:id"),
                {"id": principal.identity_id},
            )
            await connection.execute(
                text("DELETE FROM user_account WHERE id=:id"),
                {"id": principal.account_id},
            )


@pytest.fixture
async def accept_world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """构造含分区维护与三名合成管理员的 sms_accept 运行环境。"""
    owner_url = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
    password = uuid4().hex
    owner = create_async_engine(owner_url)
    database = owner_url.database
    async with owner.begin() as connection:
        await connection.execute(
            text(f"ALTER ROLE sms_accept WITH LOGIN PASSWORD '{password}'")
        )
        if database:
            await connection.execute(
                text(f'GRANT CONNECT ON DATABASE "{database}" TO sms_accept')
            )
        await connection.execute(
            text(
                """
                INSERT INTO audit_context_signing_key(key_kind,key_material,updated_at)
                VALUES ('principal',:key,now())
                ON CONFLICT (key_kind) DO UPDATE
                  SET key_material=EXCLUDED.key_material, updated_at=now()
                """
            ),
            {"key": RAW_REPLAY_PRINCIPAL_KEY},
        )
        await bind_connection_system_audit(
            connection,
            actor_name="partition-maintenance",
            action="partition.maintenance",
            producer_domain="api",
        )
        await maintain(connection, future_months=3)
    monkeypatch.setattr(
        "app.core.runtime_resources._audit_context_key",
        lambda name: RAW_REPLAY_PRINCIPAL_KEY if name == "audit_context_key" else None,
    )
    accept_url = owner_url.set(username="sms_accept", password=password)
    nonce = uuid4().hex
    proposer = await _create_admin(owner, f"raw-p-{nonce[:8]}")
    confirmer = await _create_admin(owner, f"raw-c-{nonce[:8]}")
    revoked = await _create_admin(owner, f"raw-r-{nonce[:8]}")
    world = SimpleNamespace(
        owner=owner,
        accept_url=accept_url,
        crypto=make_crypto(b"e"),
        nonce=nonce,
        proposer=proposer,
        confirmer=confirmer,
        revoked=revoked,
        settings=cast(Any, SimpleNamespace(database_url=accept_url)),
    )
    try:
        yield world
    finally:
        await close_runtime_resources()
        await owner.dispose()
