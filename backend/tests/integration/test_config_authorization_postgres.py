"""真实 auth/accept 角色：配置授权锁、版本冲突及审计回滚。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core.auth.admin_authorization import AdminAuthorization, hold_admin_authorization
from app.core.errors import ApiError
from app.services.admin import ConfigUpdate, config_write_parameters
from app.services.admin_repository import SqlAdminRepository
from app.services.admin_step_up import admin_intent
from tests.integration.auth_flow_fixtures import (
    EXPORT_AUTH_POSTGRES_MARK,
)
from tests.integration.auth_flow_fixtures import (
    config_context as config_context,
)
from tests.integration.auth_flow_fixtures import (
    flow_owner as flow_owner,
)

pytestmark = EXPORT_AUTH_POSTGRES_MARK


async def snapshot(owner, principal):
    async with owner.connect() as c:
        config = (
            await c.execute(
                text("SELECT value,updated_at,updated_by FROM sys_config WHERE key='vendor_qps'")
            )
        ).one()
        audits = await c.scalar(
            text("SELECT count(*) FROM audit_log WHERE actor_account_id=:id"),
            {"id": principal.account_id},
        )
        return tuple(config), audits


@pytest.mark.asyncio
async def test_real_roles_commit_config_and_audit(config_context):
    owner, principal, settings, updates, grant = config_context
    await SqlAdminRepository(settings).update_configs(
        updates,
        authorization=grant,
        principal=principal,
        ip="127.0.0.1",
    )

    current, audit_count = await snapshot(owner, principal)
    assert current[0] == "8"
    assert audit_count == 1


@pytest.mark.asyncio
async def test_business_authority_function_has_narrow_runtime_permissions(flow_owner):  # noqa: F811
    """受限锁函数不授予业务角色身份表读取、写入或权限转授能力。"""
    signature = "lock_business_authorization(bigint,bigint,bigint,text,text,text,text,text)"
    roles = ("auth", "accept", "send", "callback", "export", "scheduler", "metrics")
    async with flow_owner.connect() as connection:
        for role in roles:
            allowed = await connection.scalar(
                text("SELECT has_function_privilege(:role, :signature, 'EXECUTE')"),
                {"role": "sms_" + role, "signature": signature},
            )
            assert allowed is (role in {"accept", "export"})
        for role in ("sms_accept", "sms_export"):
            for table in ("user_account", "auth_identity", "auth_provider"):
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                    assert not await connection.scalar(
                        text("SELECT has_table_privilege(:role, :table, :privilege)"),
                        {"role": role, "table": table, "privilege": privilege},
                    )
        function = (await connection.execute(text("""
            SELECT prosecdef, proconfig FROM pg_proc WHERE oid=CAST(:signature AS regprocedure)
        """), {"signature": signature})).one()
        assert function.prosecdef is True
        assert function.proconfig == ["search_path=pg_catalog"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["revision", "parameters", "revocation"])
async def test_rejected_write_has_no_business_or_audit_effect(config_context, failure):
    owner, principal, settings, updates, grant = config_context
    expected_status = 401
    if failure == "revision":
        updates = (
            ConfigUpdate("vendor_qps", "8", updates[0].expected_updated_at - timedelta(seconds=1)),
        )
        grant = AdminAuthorization(
            principal.account_id,
            principal.identity_id,
            1,
            "local",
            admin_intent("config_update", "default", config_write_parameters(updates)),
        )
        expected_status = 409
    elif failure == "parameters":
        updates = (ConfigUpdate("vendor_qps", "9", updates[0].expected_updated_at),)
    else:
        async with owner.begin() as c:
            await c.execute(
                text("UPDATE user_account SET security_version=security_version+1 WHERE id=:id"),
                {"id": principal.account_id},
            )
    before = await snapshot(owner, principal)
    with pytest.raises(ApiError) as error:
        await SqlAdminRepository(settings).update_configs(
            updates,
            authorization=grant,
            principal=principal,
            ip="127.0.0.1",
        )
    assert error.value.status_code == expected_status
    assert await snapshot(owner, principal) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("entity", ["account", "identity", "provider"])
async def test_authority_share_lock_blocks_concurrent_revocation(config_context, entity):
    owner, principal, settings, updates, grant = config_context
    statements = {
        "account": (
            "UPDATE user_account SET security_version=security_version+1 WHERE id=:id",
            principal.account_id,
        ),
        "identity": ("UPDATE auth_identity SET status=0 WHERE id=:id", principal.identity_id),
        "provider": ("UPDATE auth_provider SET enabled=false WHERE code=:id", "local"),
    }
    sql, target = statements[entity]
    async with hold_admin_authorization(
        settings,
        grant,
        operation="config_update",
        target="default",
        parameters=config_write_parameters(updates),
    ):
        # 直接修改也必须被行锁阻断，不依赖撤权方先获取应用层 advisory lock。
        with pytest.raises(DBAPIError) as error:
            async with owner.begin() as c:
                await c.execute(text("SET LOCAL lock_timeout='100ms'"))
                await c.execute(text(sql), {"id": target})
        assert getattr(error.value.orig, "sqlstate", None) == "55P03"
    async with owner.begin() as c:
        await c.execute(text("SET LOCAL lock_timeout='500ms'"))
        await c.execute(text(sql), {"id": target})
        # 只证明锁释放后可撤权，不保留共享 Provider 的变化。
        await c.rollback()


@pytest.mark.asyncio
async def test_audit_insert_failure_rolls_back_config(config_context):
    owner, principal, settings, updates, grant = config_context
    before = await snapshot(owner, principal)
    async with owner.begin() as c:
        assert await c.scalar(text("SELECT has_table_privilege('sms_accept','audit_log','INSERT')"))
        await c.execute(text("REVOKE INSERT ON audit_log FROM sms_accept"))
    try:
        with pytest.raises(ApiError) as error:
            await SqlAdminRepository(settings).update_configs(
                updates,
                authorization=grant,
                principal=principal,
                ip="127.0.0.1",
            )
        assert error.value.status_code == 503
        assert await snapshot(owner, principal) == before
    finally:
        async with owner.begin() as c:
            await c.execute(text("GRANT INSERT ON audit_log TO sms_accept"))
