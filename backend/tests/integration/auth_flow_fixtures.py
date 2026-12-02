"""认证、会话、二级验证与管理写授权的集成测试共享夹具。"""

from __future__ import annotations

import os
import secrets
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from app.core.auth.accounts import SecurityPrincipal
from app.core.auth.admin_authorization import AdminAuthorization
from app.core.auth.export_authorization import ExportDownloadAuthorization
from app.core.auth.jwt import (
    JwtClaims,
    eval_memory_jwt_script,
)
from app.core.auth.principal_context import audit_principal_scope
from app.core.auth.service import RedisKeyValue
from app.core.auth.session_policy import eval_memory_session_policy
from app.core.auth.users import SqlUserRepository
from app.core.correlation import correlation_scope
from app.core.runtime_resources import close_runtime_resources
from app.services.admin import ConfigUpdate, config_write_parameters
from app.services.admin_step_up import admin_intent
from app.services.security_daily_repository import SqlSecurityDailyRepository
from tests.integration.audit_fixtures import _create_admin

EXPORT_AUTH_POSTGRES_MARK = pytest.mark.skipif(
    "EXPORT_AUTH_POSTGRES_DSN" not in os.environ,
    reason="requires isolated migrated PostgreSQL",
)
SECURITY_SESSION_POSTGRES_MARK = pytest.mark.skipif(
    "SECURITY_SESSION_POSTGRES_DSN" not in os.environ,
    reason="requires isolated migrated PostgreSQL",
)
SYSTEM_API_KEY = bytes.fromhex("33" * 32)


class PrefixedRedisKeyValue:
    """让真实 Redis 合同测试只触碰本次随机命名空间。"""

    def __init__(self, delegate: RedisKeyValue, prefix: str) -> None:
        self.delegate = delegate
        self.prefix = prefix
        self.keys: set[str] = set()

    def _key(self, value: object) -> str:
        key = f"{self.prefix}:{value}"
        self.keys.add(key)
        return key

    async def get(self, key: str) -> Any:
        return await self.delegate.get(self._key(key))

    async def set(self, key: str, value: Any, *, ex: int) -> None:
        await self.delegate.set(self._key(key), value, ex=ex)

    async def delete(self, key: str) -> None:
        await self.delegate.delete(self._key(key))

    async def increment(self, key: str, *, window_s: int) -> int:
        return await self.delegate.increment(self._key(key), window_s=window_s)

    async def eval(self, script: str, numkeys: int, *args: Any) -> Any:
        keys = tuple(self._key(item) for item in args[:numkeys])
        return await self.delegate.eval(script, numkeys, *keys, *args[numkeys:])


class MemoryStore:
    """支持 JWT 与会话策略 Lua 脚本语义的内存键值替身。"""

    def __init__(self) -> None:
        self.values: dict[str, object] = {}

    async def get(self, key: str) -> object | None:
        return self.values.get(key)

    async def set(self, key: str, value: object, *, ex: int) -> None:
        del ex
        self.values[key] = value

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)

    async def increment(self, key: str, *, window_s: int) -> int:
        del window_s
        existing = self.values.get(key, 0)
        assert isinstance(existing, int | str)
        value = int(existing) + 1
        self.values[key] = value
        return value

    async def eval(self, script: str, numkeys: int, *args: Any) -> object:
        jwt_result = eval_memory_jwt_script(self.values, script, args)
        if jwt_result is not None:
            return jwt_result
        policy_result = eval_memory_session_policy(self.values, script, args)
        if policy_result is not None or "auth-session-policy-" in script:
            return policy_result
        raise AssertionError(f"unexpected Lua script keys={numkeys}")


def claims(projection: Any) -> JwtClaims:
    """从安全会话投影构造测试 JWT 声明。"""
    return JwtClaims(
        account_id=projection.account_id,
        identity_id=projection.identity_id,
        provider_code=projection.provider_code,
        login_name=projection.login_name,
        display_name=projection.display_name,
        dept=projection.dept,
        role=projection.role,
        security_version=projection.security_version,
    )


async def _create_local(
    engine: Any,
    login_name: str,
    *,
    must_change: bool = False,
) -> tuple[int, int, int, int]:
    """在隔离数据库中构造本地操作员账号与凭据，返回账户/身份及双版本号。"""
    async with engine.begin() as connection:
        provider_id = int(
            (
                await connection.execute(
                    text("SELECT id FROM auth_provider WHERE code='local'")
                )
            ).scalar_one()
        )
        account_id = int(
            (
                await connection.execute(
                    text(
                        """
                        INSERT INTO user_account(display_name,dept,role,role_override,status)
                        VALUES(:display_name,'测试部','operator',TRUE,1)
                        RETURNING id
                        """
                    ),
                    {"display_name": login_name},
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
                          normalized_login_name,external_subject,status
                        ) VALUES(
                          :account_id,:provider_id,:login_name,
                          :login_name,:external_subject,1
                        ) RETURNING id
                        """
                    ),
                    {
                        "account_id": account_id,
                        "provider_id": provider_id,
                        "login_name": login_name,
                        "external_subject": f"local:{login_name}",
                    },
                )
            ).scalar_one()
        )
        await connection.execute(
            text(
                """
                INSERT INTO local_credential(
                  identity_id,password_hash,must_change_password,temporary_password_expires_at
                ) VALUES(:identity_id,'old-hash',:must_change,
                  CASE WHEN :must_change THEN now()+interval '24 hours' ELSE NULL END)
                """
            ),
            {"identity_id": identity_id, "must_change": must_change},
        )
        row = (
            await connection.execute(
                text(
                    """
                    SELECT ua.security_version,lc.credential_version
                    FROM user_account ua
                    JOIN local_credential lc ON lc.identity_id=:identity_id
                    WHERE ua.id=:account_id
                    """
                ),
                {"account_id": account_id, "identity_id": identity_id},
            )
        ).mappings().one()
    return (
        account_id,
        identity_id,
        int(row["security_version"]),
        int(row["credential_version"]),
    )


def _users() -> SqlUserRepository:
    """绑定 SECURITY_SESSION_POSTGRES_DSN 构造用户仓储。"""
    database_url = make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"])
    return SqlUserRepository(
        cast(Any, SimpleNamespace(database_url_for=lambda _role: database_url))
    )


@pytest.fixture
async def flow_owner() -> AsyncIterator[AsyncEngine]:
    """即使请求夹具初始化失败，也关闭本用例的 owner 连接池。"""
    assert os.environ.get("SMS_ISOLATED_TEST_DATABASE")
    owner = create_async_engine(
        make_url(os.environ["EXPORT_AUTH_POSTGRES_DSN"]),
        hide_parameters=True,
    )
    try:
        yield owner
    finally:
        await close_runtime_resources()
        await owner.dispose()


async def set_role_login(
    connection: Any,
    role: str,
    password: str | None,
    can_login: bool,
) -> None:
    """通过隐藏绑定参数修改测试角色登录权限，避免密码进入 SQL/日志。"""
    await connection.execute(
        text(
            """
            SELECT set_config('sms.test_role',:role,TRUE),
                   set_config('sms.test_role_password',:password,TRUE)
            """
        ),
        {"role": role, "password": password or ""},
    )
    mode = "LOGIN" if can_login else "NOLOGIN"
    await connection.execute(
        text(
            """
            DO $$ BEGIN
              EXECUTE format('ALTER ROLE %I """
            + mode
            + """ PASSWORD %L',
                current_setting('sms.test_role'),
                NULLIF(current_setting('sms.test_role_password'),''));
            END $$
            """
        )
    )


async def _restore_signing_key(
    connection: AsyncConnection,
    key_kind: str,
    prior_key: bytes | None,
) -> None:
    if prior_key is None:
        await connection.execute(
            text("DELETE FROM audit_context_signing_key WHERE key_kind=:kind"),
            {"kind": key_kind},
        )
        return
    await connection.execute(
        text(
            "UPDATE audit_context_signing_key SET key_material=:key "
            "WHERE key_kind=:kind"
        ),
        {"kind": key_kind, "key": prior_key},
    )


@pytest.fixture
async def config_context(
    flow_owner: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AsyncEngine, SecurityPrincipal, Any, tuple[ConfigUpdate, ...], Any]]:
    """临时登录权限、签名密钥、配置和合成主体均恢复原状。"""
    owner = flow_owner
    password, signing_key = secrets.token_hex(24), secrets.token_bytes(32)
    async with owner.connect() as c:
        roles = (
            await c.execute(
                text(
                    "SELECT rolname,rolcanlogin,rolpassword FROM pg_authid "
                    "WHERE rolname IN ('sms_auth','sms_accept')"
                )
            )
        ).all()
        assert len(roles) == 2
        prior_key = await c.scalar(
            text(
                "SELECT key_material FROM audit_context_signing_key "
                "WHERE key_kind='principal'"
            )
        )
        prior_system_api_key = await c.scalar(
            text(
                "SELECT key_material FROM audit_context_signing_key "
                "WHERE key_kind='system:api'"
            )
        )
        before = (
            (
                await c.execute(
                    text(
                        "SELECT value,updated_at,updated_by FROM sys_config "
                        "WHERE key='vendor_qps'"
                    )
                )
            )
            .mappings()
            .one()
        )
    alpha = uuid4().hex[:12].translate(str.maketrans("0123456789", "ghijklmnop"))
    principal = await _create_admin(owner, login="config-" + alpha)
    try:
        async with owner.begin() as c:
            for role, _, _ in roles:
                await set_role_login(c, role, password, True)
            await c.execute(
                text(
                    "INSERT INTO audit_context_signing_key(key_kind,key_material) "
                    "VALUES('principal',:key),('system:api',:key) ON CONFLICT(key_kind) "
                    "DO UPDATE SET key_material=EXCLUDED.key_material"
                ),
                {"key": signing_key},
            )
        monkeypatch.setattr(
            "app.core.runtime_resources._audit_context_key",
            lambda _: signing_key,
        )
        urls = {
            role: owner.url.set(username="sms_" + role, password=password)
            for role in ("auth", "accept")
        }
        settings = SimpleNamespace(
            database_url=urls["accept"],
            database_url_for=lambda role: urls[role],
            alert_smtp_allowed_host_set=frozenset({"smtp"}),
        )
        updates = (ConfigUpdate("vendor_qps", "8", before["updated_at"]),)
        grant = AdminAuthorization(
            principal.account_id,
            principal.identity_id,
            1,
            "local",
            admin_intent("config_update", "default", config_write_parameters(updates)),
        )
        yield owner, principal, settings, updates, grant
    finally:
        await close_runtime_resources()
        async with owner.begin() as c:
            await c.execute(
                text(
                    "UPDATE sys_config SET value=:value,updated_at=:updated_at,"
                    "updated_by=:updated_by WHERE key='vendor_qps'"
                ),
                dict(before),
            )
            await c.execute(
                text("DELETE FROM audit_log WHERE actor_account_id=:id"),
                {"id": principal.account_id},
            )
            await c.execute(
                text("DELETE FROM auth_identity WHERE id=:id"),
                {"id": principal.identity_id},
            )
            await c.execute(
                text("DELETE FROM user_account WHERE id=:id"),
                {"id": principal.account_id},
            )
            for role, can_login, prior_password in roles:
                await set_role_login(c, role, prior_password, can_login)
            await _restore_signing_key(c, "principal", prior_key)
            await _restore_signing_key(c, "system:api", prior_system_api_key)


async def daily_snapshot(
    owner: AsyncEngine,
    principal: SecurityPrincipal,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """读取安全日报当前配置、收件人与审计计数快照。"""
    async with owner.connect() as c:
        configs = (
            (
                await c.execute(
                    text(
                        "SELECT key,value,updated_by,updated_at FROM sys_config "
                        "WHERE starts_with(key,'security_daily_') ORDER BY key"
                    )
                )
            )
            .mappings()
            .all()
        )
        recipients = (
            (
                await c.execute(
                    text(
                        "SELECT position,address FROM security_daily_recipient "
                        "ORDER BY position"
                    )
                )
            )
            .mappings()
            .all()
        )
        audit_count = await c.scalar(
            text("SELECT count(*) FROM audit_log WHERE actor_account_id=:id"),
            {"id": principal.account_id},
        )
        return (
            [dict(row) for row in configs],
            [dict(row) for row in recipients],
            int(audit_count or 0),
        )


@pytest.fixture
async def daily_context(
    config_context: tuple[AsyncEngine, SecurityPrincipal, Any, Any, Any],
) -> AsyncIterator[tuple[AsyncEngine, SecurityPrincipal, SqlSecurityDailyRepository]]:
    """包裹安全日报仓储并在测试结束后还原 sys_config 与收件人表。"""
    owner, principal, settings, _, _ = config_context
    before = await daily_snapshot(owner, principal)
    async with owner.connect() as c:
        max_audit_id = int(
            (await c.scalar(text("SELECT COALESCE(max(id), 0) FROM audit_log"))) or 0
        )
    repo = SqlSecurityDailyRepository(cast(Any, settings))
    try:
        with audit_principal_scope(principal), correlation_scope():
            yield owner, principal, repo
    finally:
        async with owner.begin() as c:
            await c.execute(
                text(
                    "DELETE FROM audit_log WHERE id > :max_id "
                    "AND actor='security-daily-config' "
                    "AND action='security_daily_config_update'"
                ),
                {"max_id": max_audit_id},
            )
            await c.execute(
                text(
                    "DELETE FROM sys_config WHERE starts_with(key,'security_daily_') "
                    "AND NOT (key=ANY(:keys))"
                ),
                {"keys": [row["key"] for row in before[0]]},
            )
            for row in before[0]:
                await c.execute(
                    text(
                        "UPDATE sys_config SET value=:value,updated_by=:updated_by,"
                        "updated_at=:updated_at WHERE key=:key"
                    ),
                    row,
                )
            await c.execute(text("DELETE FROM security_daily_recipient"))
            for row in before[1]:
                await c.execute(
                    text(
                        "INSERT INTO security_daily_recipient(position,address) "
                        "VALUES(:position,:address)"
                    ),
                    row,
                )


@pytest.fixture
async def auth_roles(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AsyncEngine, URL, URL, Any]]:
    """授权真实 sms_auth 与 sms_accept 运行角色并注入 system:api 审计签名密钥。"""
    owner_url = make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"])
    auth_password = uuid4().hex
    accept_password = uuid4().hex
    owner = create_async_engine(owner_url)
    database = owner_url.database
    async with owner.begin() as connection:
        await connection.execute(
            text(f"ALTER ROLE sms_auth WITH LOGIN PASSWORD '{auth_password}'")
        )
        await connection.execute(
            text(f"ALTER ROLE sms_accept WITH LOGIN PASSWORD '{accept_password}'")
        )
        if database:
            await connection.execute(
                text(f'GRANT CONNECT ON DATABASE "{database}" TO sms_auth')
            )
            await connection.execute(
                text(f'GRANT CONNECT ON DATABASE "{database}" TO sms_accept')
            )
        await connection.execute(
            text(
                """
                INSERT INTO audit_context_signing_key(key_kind,key_material,updated_at)
                VALUES ('system:api',:key,now())
                ON CONFLICT (key_kind) DO UPDATE
                  SET key_material=EXCLUDED.key_material,updated_at=now()
                """
            ),
            {"key": SYSTEM_API_KEY},
        )
    monkeypatch.setattr(
        "app.core.runtime_resources._audit_context_key",
        lambda name: SYSTEM_API_KEY if name == "audit_system_api_context_key" else None,
    )
    auth_url = owner_url.set(username="sms_auth", password=auth_password)
    accept_url = owner_url.set(username="sms_accept", password=accept_password)
    settings = cast(
        Any,
        SimpleNamespace(
            database_url=accept_url,
            database_url_for=lambda role: auth_url if role == "auth" else accept_url,
        ),
    )
    try:
        yield owner, auth_url, accept_url, settings
    finally:
        await close_runtime_resources()
        await owner.dispose()


@pytest.fixture
async def context() -> AsyncIterator[tuple[AsyncEngine, SecurityPrincipal, int, str, Any]]:
    """管理写入授权测试夹具：创建双合成管理员与测试 LDAP provider 并在退出时清理。"""
    engine = create_async_engine(make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"]))
    # 随机主体仍保持唯一，但不能偶然构成被审计隐私约束拒绝的数字串。
    suffix = uuid4().hex.translate(str.maketrans("0123456789", "ghijklmnop"))
    accounts: list[int] = []
    identities: list[int] = []
    async with engine.begin() as c:
        provider = await c.scalar(
            text("SELECT id FROM auth_provider WHERE code='local'")
        )
        for index in range(2):
            account = await c.scalar(
                text(
                    "INSERT INTO user_account(role,role_override) "
                    "VALUES('admin',true) RETURNING id"
                )
            )
            identity = await c.scalar(
                text(
                    "INSERT INTO "
                    "auth_identity(account_id,provider_id,login_name,normalized_login_name,"
                    "external_subject) VALUES(:a,:p,:n,:n,:n) RETURNING id"
                ),
                {"a": account, "p": provider, "n": suffix + str(index)},
            )
            await c.execute(
                text(
                    "INSERT INTO "
                    "local_credential(identity_id,password_hash,must_change_password) "
                    "VALUES(:i,'synthetic-hash',false)"
                ),
                {"i": identity},
            )
            assert account is not None and identity is not None
            accounts.append(int(account))
            identities.append(int(identity))
        await c.execute(
            text(
                "INSERT INTO "
                "auth_provider(code,name,kind,enabled,draft_config,draft_version,tested_version) "
                "VALUES(:code,'synthetic','ldap',false,'{}',1,1)"
            ),
            {"code": suffix},
        )
    principal = SecurityPrincipal(accounts[0], identities[0], suffix + "0", "", "admin")
    settings = cast(Any, SimpleNamespace(database_url_for=lambda _: engine.url))
    try:
        yield engine, principal, accounts[1], suffix, settings
    finally:
        async with engine.begin() as c:
            await c.execute(
                text("DELETE FROM audit_log WHERE actor_account_id=:a"),
                {"a": principal.account_id},
            )
            await c.execute(
                text(
                    "DELETE FROM external_role_mapping WHERE provider_id=(SELECT id FROM "
                    "auth_provider WHERE code=:code)"
                ),
                {"code": suffix},
            )
            await c.execute(
                text("DELETE FROM auth_provider WHERE code=:code"),
                {"code": suffix},
            )
            await c.execute(
                text(
                    "DELETE FROM local_credential WHERE identity_id IN (SELECT id FROM "
                    "auth_identity WHERE normalized_login_name LIKE :prefix)"
                ),
                {"prefix": suffix + "%"},
            )
            await c.execute(
                text("DELETE FROM auth_identity WHERE normalized_login_name LIKE :prefix"),
                {"prefix": suffix + "%"},
            )
            await c.execute(
                text("DELETE FROM user_account WHERE id=ANY(:ids) OR display_name=:name"),
                {"ids": accounts, "name": suffix},
            )
        await engine.dispose()


async def authorized_download(
    repository: Any,
    public_id: Any,
    *,
    principal: SecurityPrincipal,
    ip: str,
    retention_days: int,
) -> Any:
    """旧 ACL 矩阵也通过生产最终授权；JWT/Redis 联合边界另有流式测试。"""
    expected = await repository.precheck_downloadable(
        public_id,
        principal=principal,
        retention_days=retention_days,
    )
    if expected is None:
        return None
    snapshot = await SqlUserRepository(repository.settings).load_security_session(
        principal.account_id,
        principal.identity_id,
    )
    assert snapshot is not None

    async def recheck(_connection: Any) -> None:
        pass

    return await repository.get_downloadable_and_audit(
        public_id,
        authorization=ExportDownloadAuthorization(
            principal,
            snapshot.security_version,
            snapshot.provider_code,
        ),
        expected=expected,
        check_file=lambda: None,
        recheck_session=recheck,
        ip=ip,
        retention_days=retention_days,
    )
