"""真实 PostgreSQL 审计落库的高风险操作契约测试。"""

from __future__ import annotations

import base64
import json
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.audit import AuditEvent, insert_audit
from app.core.auth.accounts import SecurityPrincipal
from app.core.auth.admin_authorization import AdminAuthorization
from app.core.auth.jwt import JwtClaims
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.core.runtime_resources import bind_connection_audit_subject
from app.services.admin import ConfigUpdate, config_write_parameters
from app.services.admin_repository import SqlAdminRepository
from app.services.admin_step_up import admin_intent
from app.services.app_contract import AppCreateRequest
from app.services.app_repository import SqlAppRepository
from app.services.auth_provider import ProviderTestResult
from app.services.auth_provider_repository import SqlAuthProviderRepository
from app.services.batch_query import BatchAccessScope
from app.services.blacklist import BlacklistEntry
from app.services.blacklist_repository import SqlBlacklistRepository
from app.services.crypto import CryptoService
from app.services.export import ExportFilterSet
from app.services.export_repository import SqlExportRepository
from app.services.export_step_up import ExportStepUpService
from app.services.operations_query import SqlOperationsQueryRepository
from app.services.sensitive_repository import SqlSensitiveWordRepository
from app.services.sign_repository import SqlSignRepository
from app.services.template_repository import SqlTemplateRepository
from app.services.user_repository import SqlUserManagementRepository
from tests.integration.audit_fixtures import (
    _insert_blocked_batch,
)
from tests.integration.audit_fixtures import (
    accept_runtime as accept_runtime,
)
from tests.integration.audit_fixtures import (
    live_audit_principal as live_audit_principal,
)

pytestmark = pytest.mark.skipif(
    "SECURITY_SESSION_POSTGRES_DSN" not in os.environ,
    reason="requires isolated migrated PostgreSQL",
)


class FakeAuth:
    async def reauthenticate_current(
        self,
        claims: JwtClaims,
        password: str,
        ip: str,
    ) -> None:
        assert claims.account_id > 0
        assert password == "correct-password"
        assert ip == "127.0.0.1"


class FakeStepUpStore:
    def __init__(self) -> None:
        self.sets: list[tuple[str, str, int]] = []

    async def set(self, key: str, value: str, *, ex: int) -> None:
        self.sets.append((key, value, ex))

    async def delete(self, key: str) -> int:
        self.sets = [item for item in self.sets if item[0] != key]
        return 1

    async def eval(self, script: str, numkeys: int, *args: object) -> int:
        del script, numkeys, args
        return 0


def stable_admin() -> SecurityPrincipal:
    return SecurityPrincipal(8, 18, "audit-admin", "平台部", "admin")


@pytest.mark.asyncio
async def test_live_audit_without_stable_principal_is_rejected() -> None:
    database_url = make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"])
    engine = create_async_engine(database_url)
    try:
        with pytest.raises(DBAPIError, match="authenticated actor context"):
            async with engine.begin() as connection:
                await connection.execute(
                    text(
                        """
                        INSERT INTO audit_log(actor,action,object_type,object_id)
                        VALUES('display-only','unattributed_probe','probe','1')
                        """
                    )
                )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_export_step_up_persists_real_audit_row() -> None:
    database_url = make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"])
    engine = create_async_engine(database_url)
    public_id = uuid4()
    claims = JwtClaims(
        stable_admin().account_id,
        stable_admin().identity_id,
        "local",
        "operator01",
        "测试操作员",
        "平台部",
        "approver",
        1,
        "jti-step-up",
        "session-step-up",
    )

    async def audit_sink(event: AuditEvent) -> None:
        async with engine.begin() as connection:
            await bind_connection_audit_subject(
                connection,
                subject_kind="human",
                actor_name=event.principal.actor_name,
                account_id=event.principal.actor_account_id,
                identity_id=event.principal.actor_identity_id,
            )
            await insert_audit(connection, event)

    service = ExportStepUpService(
        FakeAuth(),
        FakeStepUpStore(),
        audit_sink=audit_sink,
    )
    try:
        principal = stable_admin()
        correlation_id = uuid4()
        with audit_principal_scope(principal), correlation_scope(correlation_id):
            token = await service.issue(
                claims=claims,
                password="correct-password",
                ip="127.0.0.1",
                public_id=public_id,
            )
        assert token
        async with engine.connect() as connection:
            row = (
                (
                    await connection.execute(
                        text(
                            """
                        SELECT action, object_type, object_id, actor_account_id, role
                        FROM audit_log
                        WHERE action='export_step_up' AND object_id=:object_id
                        """
                        ),
                        {"object_id": str(public_id)},
                    )
                )
                .mappings()
                .one()
            )
        assert row["action"] == "export_step_up"
        assert row["object_type"] == "export_task"
        assert int(row["actor_account_id"]) == stable_admin().account_id
        assert row["role"] == "approver"
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "DELETE FROM audit_log WHERE action='export_step_up' AND object_id=:object_id"
                ),
                {"object_id": str(public_id)},
            )
        await engine.dispose()


@pytest.mark.asyncio
async def test_app_create_and_key_rotation_persist_real_audit_rows() -> None:
    database_url = make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"])
    engine = create_async_engine(database_url)
    repository = SqlAppRepository(
        cast(
            Any,
            SimpleNamespace(
                database_url=database_url,
                database_url_for=lambda _role: database_url,
            ),
        )
    )
    app_name = f"audit-runtime-{uuid4().hex[:12]}"
    app_id: int | None = None
    try:
        principal = stable_admin()
        correlation_id = uuid4()
        values = {
            "name": app_name,
            "dept": "平台部",
            "api_key_hash": "a" * 64,
            "api_key_prefix": "aud",
            "allowed_categories": "notice",
            "default_sign": "【青鸾】",
            "daily_quota": 100,
            "rate_limit_per_min": 10,
            "recipient_limit_per_min": 6000,
            "segment_limit_per_min": 6000,
            "max_in_flight_chunks": 100,
            "allow_market_api_bulk": False,
            "ip_allowlist_exempt_until": None,
            "unlimited_quota_exempt_until": None,
            "admission_exempt_note": None,
            "blacklist_check": True,
            "freq_override": None,
            "allowed_ips": [],
            "callback_url": None,
            "callback_secret_enc": None,
            "callback_report_enabled": False,
            "actor": "audit-admin",
            "ip": "127.0.0.1",
        }
        with audit_principal_scope(principal), correlation_scope(correlation_id):
            app_id = await repository.create(
                **values,
                authorization=AdminAuthorization(
                    principal.account_id,
                    principal.identity_id,
                    1,
                    "local",
                    admin_intent(
                        "app_create",
                        "new",
                        {"config": {key: values[key] for key in AppCreateRequest.model_fields}},
                    ),
                ),
            )
            revision = (await repository.get(app_id))["updated_at"]
            await repository.rotate_key(
                app_id,
                expected_updated_at=revision,
                authorization=AdminAuthorization(
                    principal.account_id,
                    principal.identity_id,
                    1,
                    "local",
                    admin_intent("app_rotate_key", str(app_id), {"expected_updated_at": revision}),
                ),
                api_key_hash="b" * 64,
                api_key_prefix="aud",
                old_key_expires_at=datetime.now(UTC) + timedelta(hours=1),
                actor="audit-admin",
                ip="127.0.0.1",
            )
        async with engine.connect() as connection:
            rows = (
                (
                    await connection.execute(
                        text(
                            """
                        SELECT action, actor, actor_subject_kind,actor_account_id,
                          actor_identity_id,correlation_id,object_type,object_id
                        FROM audit_log
                        WHERE object_type='app'
                          AND object_id=CAST(CAST(:app_id AS bigint) AS text)
                        ORDER BY id
                        """
                        ),
                        {"app_id": app_id},
                    )
                )
                .mappings()
                .all()
            )
        actions = [str(row["action"]) for row in rows]
        assert actions == ["app_create", "app_rotate_key"]
        assert all(str(row["actor"]) == "audit-admin" for row in rows)
        assert all(str(row["actor_subject_kind"]) == "human" for row in rows)
        assert all(int(row["actor_account_id"]) == stable_admin().account_id for row in rows)
        assert all(int(row["actor_identity_id"]) == stable_admin().identity_id for row in rows)
        assert all(row["correlation_id"] == correlation_id for row in rows)
        assert all(str(row["object_type"]) == "app" for row in rows)
    finally:
        async with engine.begin() as connection:
            if app_id is not None:
                await connection.execute(
                    text(
                        "DELETE FROM audit_log "
                        "WHERE object_type='app' "
                        "AND object_id=CAST(CAST(:app_id AS bigint) AS text)"
                    ),
                    {"app_id": app_id},
                )
                await connection.execute(
                    text("DELETE FROM app WHERE id=:app_id"),
                    {"app_id": app_id},
                )
        await engine.dispose()


@pytest.mark.asyncio
async def test_auth_provider_lifecycle_persists_real_audit_rows() -> None:
    database_url = make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"])
    engine = create_async_engine(database_url)
    repository = SqlAuthProviderRepository(
        cast(
            Any,
            SimpleNamespace(
                database_url=database_url,
                database_url_for=lambda _role: database_url,
            ),
        )
    )
    code = f"audit-{uuid4().hex[:10]}"
    config: dict[str, object] = {
        "server": "ldaps://dc01.example.com:636",
        "base_dn": "DC=example,DC=com",
        "bind_dn": "CN=reader,DC=example,DC=com",
        "user_search_filter": "(uid={username})",
        "username_attribute": "uid",
        "display_name_attribute": "displayName",
        "dept_attribute": "department",
        "subject_attribute": "objectGUID",
        "group_attribute": "memberOf",
        "connect_timeout_s": 5.0,
        "receive_timeout_s": 10.0,
    }
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    INSERT INTO auth_provider(code,name,kind,enabled,draft_config,draft_version)
                    VALUES (:code,:name,'ldap',FALSE,'{}',1)
                    """
                ),
                {"code": code, "name": "审计测试 AD"},
            )
        with audit_principal_scope(stable_admin()), correlation_scope(uuid4()):
            saved = await repository.save_draft(
                code,
                config,
                authorization=AdminAuthorization(
                    stable_admin().account_id,
                    stable_admin().identity_id,
                    1,
                    "local",
                    admin_intent("provider_save_draft", str(code), {"config": config}),
                ),
                actor="audit-admin",
                ip="127.0.0.1",
            )
            await repository.record_test(
                code,
                saved.draft_version,
                ProviderTestResult(True, "OK"),
                actor="audit-admin",
                ip="127.0.0.1",
            )
            await repository.activate(
                code,
                authorization=AdminAuthorization(
                    stable_admin().account_id,
                    stable_admin().identity_id,
                    1,
                    "local",
                    admin_intent(
                        "provider_enable_disable",
                        str(code),
                        {"enabled": True, "draft_version": saved.draft_version},
                    ),
                ),
                actor="audit-admin",
                ip="127.0.0.1",
                expected_draft_version=saved.draft_version,
            )
            await repository.disable(
                code,
                authorization=AdminAuthorization(
                    stable_admin().account_id,
                    stable_admin().identity_id,
                    1,
                    "local",
                    admin_intent(
                        "provider_enable_disable",
                        str(code),
                        {"enabled": False, "draft_version": saved.draft_version},
                    ),
                ),
                actor="audit-admin",
                ip="127.0.0.1",
                expected_draft_version=saved.draft_version,
            )
        async with engine.connect() as connection:
            rows = (
                (
                    await connection.execute(
                        text(
                            """
                        SELECT action, actor, object_type, object_id
                        FROM audit_log
                        WHERE object_type='auth_provider' AND object_id=:code
                        ORDER BY id
                        """
                        ),
                        {"code": code},
                    )
                )
                .mappings()
                .all()
            )
        assert [str(row["action"]) for row in rows] == [
            "auth_provider_save_draft",
            "auth_provider_test",
            "auth_provider_activate",
            "auth_provider_disable",
        ]
        assert all(str(row["actor"]) == "audit-admin" for row in rows)
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                text("DELETE FROM audit_log WHERE object_type='auth_provider' AND object_id=:code"),
                {"code": code},
            )
            await connection.execute(
                text("DELETE FROM auth_provider WHERE code=:code"),
                {"code": code},
            )
        await engine.dispose()


@pytest.mark.asyncio
async def test_local_account_create_persists_real_audit_row() -> None:
    database_url = make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"])
    engine = create_async_engine(database_url)
    repository = SqlUserManagementRepository(
        cast(
            Any,
            SimpleNamespace(
                database_url=database_url,
                database_url_for=lambda _role: database_url,
            ),
        )
    )
    username = f"audit-{uuid4().hex[:12]}"
    account_id: int | None = None
    identity_id: int | None = None
    try:
        with audit_principal_scope(stable_admin()), correlation_scope(uuid4()):
            record = await repository.create_local(
                username=username,
                display_name="审计测试账号",
                dept="平台部",
                role="operator",
                password_hash="not-a-real-password-hash",
                authorization=AdminAuthorization(
                    stable_admin().account_id, stable_admin().identity_id, 1, "local", None
                ),
                actor="audit-admin",
                ip="127.0.0.1",
            )
        account_id = record.account_id
        identity_id = record.identity_id
        async with engine.connect() as connection:
            row = (
                (
                    await connection.execute(
                        text(
                            """
                        SELECT action, actor, object_type, object_id, role
                        FROM audit_log
                        WHERE action='local_account_create'
                          AND object_type='user_account'
                          AND object_id=CAST(CAST(:account_id AS bigint) AS text)
                        """
                        ),
                        {"account_id": account_id},
                    )
                )
                .mappings()
                .one()
            )
        assert row["action"] == "local_account_create"
        assert row["actor"] == "audit-admin"
        assert int(row["object_id"]) == account_id
    finally:
        async with engine.begin() as connection:
            if account_id is not None:
                await connection.execute(
                    text(
                        "DELETE FROM audit_log WHERE object_type='user_account' "
                        "AND object_id=CAST(CAST(:account_id AS bigint) AS text)"
                    ),
                    {"account_id": account_id},
                )
                if identity_id is not None:
                    await connection.execute(
                        text("DELETE FROM local_credential WHERE identity_id=:identity_id"),
                        {"identity_id": identity_id},
                    )
                    await connection.execute(
                        text("DELETE FROM auth_identity WHERE id=:identity_id"),
                        {"identity_id": identity_id},
                    )
                await connection.execute(
                    text("DELETE FROM user_account WHERE id=:account_id"),
                    {"account_id": account_id},
                )
        await engine.dispose()


@pytest.mark.asyncio
async def test_sensitive_word_add_and_delete_persist_real_audit_rows() -> None:
    database_url = make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"])
    engine = create_async_engine(database_url)
    repository = SqlSensitiveWordRepository(
        cast(
            Any,
            SimpleNamespace(
                database_url=database_url,
                database_url_for=lambda _role: database_url,
            ),
        )
    )
    word = f"audit-word-{uuid4().hex[:8]}"
    word_id: int | None = None
    try:
        with audit_principal_scope(stable_admin()), correlation_scope(uuid4()):
            result = await repository.add_many([word], actor="audit-admin")
        assert result.created
        word_id = result.created[0].id
        with audit_principal_scope(stable_admin()), correlation_scope(uuid4()):
            await repository.delete(word_id, actor="audit-admin")
        async with engine.connect() as connection:
            rows = (
                (
                    await connection.execute(
                        text(
                            """
                        SELECT action, actor, object_type
                        FROM audit_log
                        WHERE action IN ('sensitive_word_add','sensitive_word_delete')
                          AND actor='audit-admin'
                        ORDER BY id
                        """
                        )
                    )
                )
                .mappings()
                .all()
            )
        assert [str(row["action"]) for row in rows] == [
            "sensitive_word_add",
            "sensitive_word_delete",
        ]
        assert all(str(row["actor"]) == "audit-admin" for row in rows)
    finally:
        async with engine.begin() as connection:
            if word_id is not None:
                await connection.execute(
                    text("DELETE FROM sensitive_word WHERE id=:word_id"),
                    {"word_id": word_id},
                )
            await connection.execute(
                text(
                    "DELETE FROM audit_log WHERE action LIKE 'sensitive_word_%' "
                    "AND actor='audit-admin'"
                )
            )
        await engine.dispose()


@pytest.mark.asyncio
async def test_blacklist_upsert_and_delete_persist_real_audit_rows() -> None:
    database_url = make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"])
    engine = create_async_engine(database_url)
    repository = SqlBlacklistRepository(
        cast(
            Any,
            SimpleNamespace(
                database_url=database_url,
                database_url_for=lambda _role: database_url,
            ),
        )
    )
    crypto = CryptoService.from_secret_values(
        base64.b64encode(b"a" * 32).decode(),
        base64.b64encode(b"b" * 32).decode(),
    )
    phone = f"139{str(uuid4().int)[:8]}"
    protected = crypto.protect_phone(phone, table="blacklist")
    entry = BlacklistEntry(
        phone_hmac=protected.phone_hmac,
        phone_enc=protected.phone_enc,
        phone_mask=protected.phone_mask,
        key_version=protected.key_version,
        source="import",
        remark="audit-runtime",
        created_at=datetime.now(UTC),
        hmac_candidates=tuple(crypto.hmac_candidates(phone).items()),
    )
    try:
        with audit_principal_scope(stable_admin()), correlation_scope(uuid4()):
            principal = stable_admin()
            await repository.upsert_many(
                [entry],
                principal=principal,
                ip="10.0.0.8",
                source="import",
            )
            await repository.delete(
                entry.phone_hmac,
                principal=principal,
                ip="10.0.0.8",
            )
        async with engine.connect() as connection:
            rows = (
                (
                    await connection.execute(
                        text(
                            """
                        SELECT action, actor, object_type
                        FROM audit_log
                        WHERE action IN ('blacklist_add','blacklist_delete')
                          AND actor='audit-admin'
                        ORDER BY id
                        """
                        )
                    )
                )
                .mappings()
                .all()
            )
        assert [str(row["action"]) for row in rows] == [
            "blacklist_add",
            "blacklist_delete",
        ]
        assert all(str(row["actor"]) == "audit-admin" for row in rows)
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                text("DELETE FROM blacklist WHERE phone_hmac=:phone_hmac"),
                {"phone_hmac": entry.phone_hmac},
            )
            await connection.execute(
                text(
                    "DELETE FROM audit_log WHERE action LIKE 'blacklist_%' AND actor='audit-admin'"
                )
            )
        await engine.dispose()


@pytest.mark.asyncio
async def test_template_and_sign_create_delete_persist_real_audit_rows() -> None:
    database_url = make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"])
    engine = create_async_engine(database_url)
    settings = cast(
        Any,
        SimpleNamespace(
            database_url=database_url,
            database_url_for=lambda _role: database_url,
        ),
    )
    content_crypto = CryptoService(
        aes_keys={1: b"a" * 32},
        hmac_keys={1: b"b" * 32},
        active_version=1,
    )
    template_repository = SqlTemplateRepository(settings, content_crypto)
    sign_repository = SqlSignRepository(settings)
    template_id: int | None = None
    sign_id: int | None = None
    template_name = f"audit-template-{uuid4().hex[:8]}"
    sign_name = f"【审计签名{uuid4().hex[:6]}】"
    try:
        with audit_principal_scope(stable_admin()), correlation_scope(uuid4()):
            template = await template_repository.create(
                name=template_name,
                content="验证码{1}",
                var_specs=[{"index": 1, "max_len": 6}],
                dept="平台部",
                actor="audit-admin",
            )
            template_id = template.id
            sign = await sign_repository.create(
                name=sign_name,
                actor="audit-admin",
            )
            sign_id = sign.id
            await template_repository.delete(template_id, actor="audit-admin")
            await sign_repository.delete(sign_id, actor="audit-admin")
        async with engine.connect() as connection:
            rows = (
                (
                    await connection.execute(
                        text(
                            """
                        SELECT action, actor, object_type
                        FROM audit_log
                        WHERE action IN (
                          'template_create','template_delete','sign_create','sign_delete'
                        ) AND actor='audit-admin'
                        ORDER BY id
                        """
                        )
                    )
                )
                .mappings()
                .all()
            )
        assert [str(row["action"]) for row in rows] == [
            "template_create",
            "sign_create",
            "template_delete",
            "sign_delete",
        ]
    finally:
        async with engine.begin() as connection:
            if template_id is not None:
                await connection.execute(
                    text("DELETE FROM sms_template WHERE id=:template_id"),
                    {"template_id": template_id},
                )
            if sign_id is not None:
                await connection.execute(
                    text("DELETE FROM sms_sign WHERE id=:sign_id"),
                    {"sign_id": sign_id},
                )
            await connection.execute(
                text(
                    "DELETE FROM audit_log WHERE action LIKE 'template_%' "
                    "OR action LIKE 'sign_%' AND actor='audit-admin'"
                )
            )
        await engine.dispose()


@pytest.mark.asyncio
async def test_config_update_persists_real_audit_row() -> None:
    database_url = make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"])
    engine = create_async_engine(database_url)
    settings = cast(
        Any,
        SimpleNamespace(
            database_url=database_url,
            database_url_for=lambda _role: database_url,
            alert_smtp_allowed_host_set=frozenset({"smtp"}),
        ),
    )
    repository = SqlAdminRepository(settings)
    principal = SecurityPrincipal(
        account_id=stable_admin().account_id,
        identity_id=stable_admin().identity_id,
        login_name="audit-admin",
        dept="平台部",
        role="admin",
    )
    original: str | None = None
    try:
        async with engine.connect() as connection:
            before = (
                (
                    await connection.execute(
                        text("SELECT value, updated_at FROM sys_config WHERE key='vendor_qps'")
                    )
                )
                .mappings()
                .one()
            )
            original = str(before["value"])
            updates = (ConfigUpdate("vendor_qps", "8", before["updated_at"]),)
            authorization = AdminAuthorization(
                principal.account_id,
                principal.identity_id,
                1,
                "local",
                admin_intent("config_update", "default", config_write_parameters(updates)),
            )
        with correlation_scope(uuid4()):
            await repository.update_configs(
                updates,
                authorization=authorization,
                principal=principal,
                ip="127.0.0.1",
            )
        async with engine.connect() as connection:
            row = (
                (
                    await connection.execute(
                        text(
                            """
                        SELECT action, actor, actor_account_id, object_type, object_id
                        FROM audit_log
                        WHERE action='config_update'
                          AND actor='audit-admin'
                        ORDER BY id DESC
                        """
                        )
                    )
                )
                .mappings()
                .one()
            )
        assert row["action"] == "config_update"
        assert int(row["actor_account_id"]) == stable_admin().account_id
        assert row["object_type"] == "sys_config"
        assert row["object_id"] == "vendor_qps"
    finally:
        if original is not None:
            async with engine.begin() as connection:
                await connection.execute(
                    text("UPDATE sys_config SET value=:value WHERE key='vendor_qps'"),
                    {"value": original},
                )
                await connection.execute(
                    text(
                        "DELETE FROM audit_log WHERE action='config_update' AND actor='audit-admin'"
                    )
                )
        await engine.dispose()


@pytest.mark.asyncio
async def test_export_create_persists_real_audit_row() -> None:
    database_url = make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"])
    engine = create_async_engine(database_url)
    repository = SqlExportRepository(
        cast(
            Any,
            SimpleNamespace(
                database_url=database_url,
                database_url_for=lambda _role: database_url,
            ),
        )
    )
    principal = SecurityPrincipal(
        account_id=stable_admin().account_id,
        identity_id=stable_admin().identity_id,
        login_name="audit-admin",
        dept="平台部",
        role="admin",
    )
    public_id: str | None = None
    try:
        with correlation_scope(uuid4()):
            task = await repository.create(
                principal=principal,
                filters=ExportFilterSet(None, None, None, None, None, None, (), "平台部"),
                decrypted=False,
            )
        public_id = str(task.public_id)
        async with engine.connect() as connection:
            row = (
                (
                    await connection.execute(
                        text(
                            """
                        SELECT action, actor, actor_account_id, object_type, object_id
                        FROM audit_log
                        WHERE action='export_create' AND object_id=:public_id
                        """
                        ),
                        {"public_id": public_id},
                    )
                )
                .mappings()
                .one()
            )
        assert row["action"] == "export_create"
        assert int(row["actor_account_id"]) == stable_admin().account_id
        assert row["object_type"] == "export_task"
    finally:
        async with engine.begin() as connection:
            if public_id is not None:
                await connection.execute(
                    text(
                        "DELETE FROM audit_log WHERE action='export_create' "
                        "AND object_id=:public_id"
                    ),
                    {"public_id": public_id},
                )
                await connection.execute(
                    text("DELETE FROM export_task WHERE public_id=CAST(:public_id AS uuid)"),
                    {"public_id": public_id},
                )
        await engine.dispose()


PHONEISH_BATCH_NO = "0000000000000000000a12345678901b"


@pytest.mark.asyncio
async def test_message_phone_decrypt_audit_accepts_phone_like_batch_no() -> None:
    """批次号 hex 含独立 1 开头 11 位数字片段时，解密审计经应用校验与 DB 约束均可落库。"""

    database_url = make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"])
    owner = create_async_engine(database_url)
    crypto = CryptoService.from_secret_values(
        base64.b64encode(b"a" * 32).decode(),
        base64.b64encode(b"b" * 32).decode(),
    )
    protected = crypto.protect_phone("13900139000")
    repository = SqlOperationsQueryRepository(cast(Any, SimpleNamespace(database_url=database_url)))
    message_id: int | None = None
    try:
        await _insert_blocked_batch(owner, PHONEISH_BATCH_NO)
        async with owner.begin() as connection:
            message_id = int(
                (
                    await connection.execute(
                        text(
                            """
                            INSERT INTO sms_message(
                              batch_id,phone_enc,phone_hmac,phone_mask,
                              key_version,status,created_at
                            )
                            SELECT id,:enc,:hmac,:mask,:version,'sent',
                              TIMESTAMPTZ '2026-07-15 10:00:00+08:00'
                            FROM sms_batch WHERE batch_no=:batch_no
                            RETURNING id
                            """
                        ),
                        {
                            "enc": protected.phone_enc,
                            "hmac": protected.phone_hmac,
                            "mask": protected.phone_mask,
                            "version": protected.key_version,
                            "batch_no": PHONEISH_BATCH_NO,
                        },
                    )
                ).scalar_one()
            )

        material = await repository.authorized_phone(
            message_id,
            scope=BatchAccessScope(dept="平台部"),
            principal=stable_admin(),
            ip="127.0.0.1",
        )

        assert material is not None
        async with owner.connect() as connection:
            after_val = (
                await connection.execute(
                    text(
                        """
                        SELECT after_val FROM audit_log
                        WHERE action='message_phone_decrypt'
                          AND object_type='sms_message' AND object_id=:object_id
                        """
                    ),
                    {"object_id": str(message_id)},
                )
            ).scalar_one()
        assert after_val == {"count": 1, "batch_no": PHONEISH_BATCH_NO}
    finally:
        async with owner.begin() as connection:
            await connection.execute(
                text(
                    """
                    DELETE FROM sms_message WHERE batch_id IN (
                      SELECT id FROM sms_batch WHERE batch_no=:batch_no
                    )
                    """
                ),
                {"batch_no": PHONEISH_BATCH_NO},
            )
            await connection.execute(
                text("DELETE FROM sms_batch WHERE batch_no=:batch_no"),
                {"batch_no": PHONEISH_BATCH_NO},
            )
        await owner.dispose()


@pytest.mark.asyncio
async def test_audit_batch_no_exemption_stays_top_level_only() -> None:
    """应用校验与 ck_audit_payload_no_pii 都只豁免顶层 batch_no，其它位置仍拒绝。"""

    engine = create_async_engine(make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"]))
    principal = stable_admin()
    try:
        for payload in (
            {"batch_ref": PHONEISH_BATCH_NO},
            {"nested": {"batch_no": PHONEISH_BATCH_NO}},
        ):
            with pytest.raises(ValueError, match="phone number"):
                async with engine.begin() as connection:
                    await bind_connection_audit_subject(
                        connection,
                        subject_kind="human",
                        actor_name=principal.login_name,
                        account_id=principal.account_id,
                        identity_id=principal.identity_id,
                    )
                    await insert_audit(
                        connection,
                        AuditEvent(
                            principal=principal,
                            action="batch_no_exemption_probe",
                            after=payload,
                        ),
                    )
            with pytest.raises(IntegrityError, match="ck_audit_payload_no_pii"):
                async with engine.begin() as connection:
                    await bind_connection_audit_subject(
                        connection,
                        subject_kind="human",
                        actor_name=principal.login_name,
                        account_id=principal.account_id,
                        identity_id=principal.identity_id,
                    )
                    await connection.execute(
                        text(
                            """
                            INSERT INTO audit_log(
                              actor,actor_subject_kind,actor_account_id,
                              actor_identity_id,action,after_val
                            ) VALUES(
                              :actor,'human',:account_id,:identity_id,
                              'batch_no_exemption_probe',CAST(:after AS jsonb)
                            )
                            """
                        ),
                        {
                            "actor": principal.login_name,
                            "account_id": principal.account_id,
                            "identity_id": principal.identity_id,
                            "after": json.dumps(payload),
                        },
                    )
    finally:
        await engine.dispose()
