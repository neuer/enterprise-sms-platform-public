"""安全日报在真实运行角色下的授权、发布意图及审计原子性。"""

import pytest
from sqlalchemy import text

from app.core.auth.admin_authorization import AdminAuthorization
from app.core.errors import ApiError
from app.services.admin_step_up import admin_intent
from app.services.security_daily import SecurityDailyConfigurationUpdate, SecurityDailyStateConflict
from app.services.security_daily.contract import security_daily_write_parameters
from tests.integration.auth_flow_fixtures import (
    EXPORT_AUTH_POSTGRES_MARK,
    daily_snapshot,
)
from tests.integration.auth_flow_fixtures import (
    config_context as config_context,
)
from tests.integration.auth_flow_fixtures import (
    daily_context as daily_context,
)
from tests.integration.auth_flow_fixtures import (
    flow_owner as flow_owner,
)

pytestmark = EXPORT_AUTH_POSTGRES_MARK


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["success", "stale", "parameters", "revoked", "audit-failure"])
async def test_daily_write_matrix(daily_context, case):
    owner, principal, repo = daily_context
    current = await repo.configuration()
    version = current.config_version + (case == "stale")
    update = SecurityDailyConfigurationUpdate(False, ("synthetic@example.test",), "")
    grant = AdminAuthorization(
        principal.account_id,
        principal.identity_id,
        1,
        "local",
        admin_intent(
            "security_daily_config_update",
            "default",
            security_daily_write_parameters(update, version),
        ),
    )
    if case == "parameters":
        update = SecurityDailyConfigurationUpdate(False, ("changed@example.test",), "")
    if case == "revoked":
        async with owner.begin() as c:
            await c.execute(
                text("UPDATE user_account SET status=0 WHERE id=:id"), {"id": principal.account_id}
            )
    if case == "audit-failure":
        async with owner.begin() as c:
            assert await c.scalar(
                text("SELECT has_table_privilege('sms_accept','audit_log','INSERT')")
            )
            await c.execute(text("REVOKE INSERT ON audit_log FROM sms_accept"))
    before = await daily_snapshot(owner, principal)
    try:

        async def write():
            return await repo.update_configuration(
                update,
                principal=principal,
                ip="127.0.0.1",
                authorization=grant,
                expected_config_version=version,
            )

        if case == "success":
            result = await write()
            assert result.config_version == version + 1
            configs, recipients, audits = await daily_snapshot(owner, principal)
            state = {row["key"]: row["value"] for row in configs}
            assert state["security_daily_config_publish_state"] == "file_pending"
            assert state["security_daily_config_operation_id"]
            assert state["security_daily_config_version"] == str(version + 1)
            assert recipients == [{"position": 1, "address": "synthetic@example.test"}]
            assert audits == before[2] + 2
        else:
            with pytest.raises(SecurityDailyStateConflict if case == "stale" else ApiError):
                await write()
            assert await daily_snapshot(owner, principal) == before
    finally:
        if case == "audit-failure":
            async with owner.begin() as c:
                await c.execute(text("GRANT INSERT ON audit_log TO sms_accept"))
