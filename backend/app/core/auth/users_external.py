"""外部目录身份同步、组映射解析与账号来源冲突审计。"""

from __future__ import annotations

from typing import cast

from sqlalchemy import RowMapping, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.auth.accounts import AccountSourceConflict, PlatformAccount
from app.core.auth.backends import AuthenticatedIdentity, InvalidCredentials
from app.core.auth.identity import normalize_login_name
from app.core.auth.roles import ExistingUser, Role, RoleResolver
from app.core.runtime_resources import (
    ManagedAsyncEngine,
    bind_connection_audit_subject,
    bind_connection_system_audit,
)
from app.services.admin_invariant import ensure_effective_admin, lock_admin_invariant

SECURITY_SESSION_SELECT = """
SELECT
  ua.id AS account_id,
  ai.id AS identity_id,
  ap.code AS provider_code,
  ai.login_name,
  ai.normalized_login_name,
  ua.display_name,
  ua.dept,
  ua.role,
  ua.security_version,
  ua.status AS account_status,
  ai.status AS identity_status,
  ap.enabled AS provider_enabled
FROM user_account ua
JOIN auth_identity ai ON ai.account_id=ua.id
JOIN auth_provider ap ON ap.id=ai.provider_id
"""


def _security_account(row: RowMapping) -> PlatformAccount:
    return PlatformAccount(
        account_id=int(row["account_id"]),
        identity_id=int(row["identity_id"]),
        provider_code=str(row["provider_code"]),
        login_name=str(row["login_name"]),
        normalized_login_name=str(row["normalized_login_name"]),
        display_name=str(row["display_name"]),
        dept=str(row["dept"]),
        role=cast(Role, row["role"]),
        security_version=int(row["security_version"]),
        account_enabled=int(row["account_status"]) == 1,
        identity_enabled=int(row["identity_status"]) == 1,
        provider_enabled=bool(row["provider_enabled"]),
    )


async def audit_human_login(
    connection: AsyncConnection,
    account: PlatformAccount,
    ip: str,
) -> None:
    await bind_connection_audit_subject(
        connection,
        subject_kind="human",
        actor_name=account.login_name,
        account_id=account.account_id,
        identity_id=account.identity_id,
    )
    await connection.execute(
        text(
            """
            INSERT INTO audit_log(
              actor,actor_subject_kind,actor_account_id,actor_identity_id,
              role,ip,action,object_type,object_id,after_val
            ) VALUES(
              :actor,'human',:actor_account_id,:actor_identity_id,
              CAST(:role AS text),CAST(:ip AS inet),'login',
              'user_account',:object_id,
              jsonb_build_object(
                'provider_code',CAST(:provider_code AS text),
                'role',CAST(:role AS text)
              )
            )
            """
        ),
        {
            "actor": account.login_name,
            "actor_account_id": account.account_id,
            "actor_identity_id": account.identity_id,
            "role": account.role,
            "ip": ip,
            "object_id": str(account.account_id),
            "provider_code": account.provider_code,
        },
    )


async def synchronize_external_identity(
    engine: ManagedAsyncEngine,
    identity: AuthenticatedIdentity,
    ip: str,
) -> PlatformAccount:
    normalized = normalize_login_name(identity.login_name)
    if not normalized or len(normalized) > 64 or not identity.external_subject:
        raise InvalidCredentials("目录身份缺少平台所需属性")
    try:
        async with engine.begin() as connection:
            await lock_admin_invariant(connection)
            provider_result = await connection.execute(
                text(
                    """
                        SELECT id FROM auth_provider
                        WHERE code=:provider_code AND enabled=TRUE
                          AND id=:authenticated_provider_id
                          AND active_version IS NOT DISTINCT FROM
                              :authenticated_provider_version
                        FOR SHARE
                        """
                ),
                {
                    "provider_code": identity.provider_code,
                    "authenticated_provider_id": identity.provider_id,
                    "authenticated_provider_version": identity.provider_version,
                },
            )
            provider_id = provider_result.scalar_one_or_none()
            if provider_id is None:
                raise InvalidCredentials("认证源未启用")
            current_result = await connection.execute(
                text(
                    """
                        SELECT
                          ua.id AS account_id,ai.id AS identity_id,
                          ua.role,ua.role_override,ua.security_version,
                          ua.status AS account_status,ai.status AS identity_status
                        FROM auth_identity ai
                        JOIN user_account ua ON ua.id=ai.account_id
                        WHERE ai.provider_id=:provider_id
                          AND ai.external_subject=:external_subject
                        FOR UPDATE
                        """
                ),
                {
                    "provider_id": int(provider_id),
                    "external_subject": identity.external_subject,
                },
            )
            current = current_result.mappings().one_or_none()
            if current is None:
                conflict = await connection.execute(
                    text(
                        """
                            SELECT id FROM auth_identity
                            WHERE normalized_login_name=:normalized_login_name
                            FOR UPDATE
                            """
                    ),
                    {"normalized_login_name": normalized},
                )
                if conflict.scalar_one_or_none() is not None:
                    raise AccountSourceConflict("登录名已被其他认证身份占用")
            elif int(current["account_status"]) != 1 or int(current["identity_status"]) != 1:
                raise InvalidCredentials("用户名或密码错误")
            mapping_result = await connection.execute(
                text(
                    """
                        SELECT external_group,role,dept FROM external_role_mapping
                        WHERE provider_id=:provider_id
                          AND external_group=ANY(CAST(:groups AS text[]))
                        """
                ),
                {
                    "provider_id": int(provider_id),
                    "groups": list(identity.groups),
                },
            )
            mapping_rows = list(mapping_result.mappings())
            mappings = {str(row["external_group"]): str(row["role"]) for row in mapping_rows}
            mapped_departments = {
                str(row["dept"]).strip()
                for row in mapping_rows
                if row["dept"] is not None and str(row["dept"]).strip()
            }
            if len(mapped_departments) != 1:
                raise InvalidCredentials("目录组未映射到唯一授权部门")
            mapped_dept = mapped_departments.pop()
            existing = (
                ExistingUser(
                    role=cast(Role, current["role"]),
                    role_override=bool(current["role_override"]),
                )
                if current is not None
                else None
            )
            role = RoleResolver().resolve(identity, existing, mappings).role
            if current is None:
                account_result = await connection.execute(
                    text(
                        """
                            INSERT INTO user_account(
                              display_name,dept,role,role_override,status,last_login_at
                            ) VALUES(
                              :display_name,:dept,:role,FALSE,1,now()
                            ) RETURNING id
                            """
                    ),
                    {
                        "display_name": identity.display_name,
                        "dept": mapped_dept,
                        "role": role,
                    },
                )
                created = account_result.mappings().one()
                account_id = int(created["id"])
                identity_result = await connection.execute(
                    text(
                        """
                            INSERT INTO auth_identity(
                              account_id,provider_id,login_name,
                              normalized_login_name,external_subject,status,
                              source_groups,last_synced_at
                            ) VALUES(
                              :account_id,:provider_id,:login_name,
                              :normalized_login_name,:external_subject,1,
                              CAST(:source_groups AS text[]),now()
                            ) RETURNING id
                            """
                    ),
                    {
                        "account_id": account_id,
                        "provider_id": int(provider_id),
                        "login_name": normalized,
                        "normalized_login_name": normalized,
                        "external_subject": identity.external_subject,
                        "source_groups": list(identity.groups),
                    },
                )
                identity_id = int(identity_result.scalar_one())
            else:
                account_id = int(current["account_id"])
                identity_id = int(current["identity_id"])
                await connection.execute(
                    text(
                        """
                            UPDATE user_account SET
                              display_name=CAST(:display_name AS varchar(128)),
                              dept=CAST(:dept AS varchar(128)),
                              security_version=security_version+CASE
                                WHEN role IS DISTINCT FROM
                                       CAST(:role AS varchar(16))
                                  OR dept IS DISTINCT FROM
                                       CAST(:dept AS varchar(128))
                                THEN 1 ELSE 0 END,
                              role=CAST(:role AS varchar(16)),
                              last_login_at=now(),updated_at=now()
                            WHERE id=:account_id
                            """
                    ),
                    {
                        "account_id": account_id,
                        "display_name": identity.display_name,
                        "dept": mapped_dept,
                        "role": role,
                    },
                )
                await connection.execute(
                    text(
                        """
                            UPDATE auth_identity SET
                              login_name=:login_name,
                              normalized_login_name=:normalized_login_name,
                              source_groups=CAST(:source_groups AS text[]),
                              last_synced_at=now(),updated_at=now()
                            WHERE id=:identity_id
                            """
                    ),
                    {
                        "identity_id": identity_id,
                        "login_name": normalized,
                        "normalized_login_name": normalized,
                        "source_groups": list(identity.groups),
                    },
                )
                await ensure_effective_admin(connection)
            authoritative = await connection.execute(
                text(
                    f"""
                        {SECURITY_SESSION_SELECT}
                        WHERE ua.id=:account_id AND ai.id=:identity_id
                        """
                ),
                {"account_id": account_id, "identity_id": identity_id},
            )
            session = authoritative.mappings().one()
            account = _security_account(session)
            await audit_human_login(connection, account, ip)
            return account
    except (AccountSourceConflict, IntegrityError):
        async with engine.begin() as audit_connection:
            await bind_connection_system_audit(
                audit_connection,
                actor_name="auth-system",
                action="account_source_conflict",
            )
            await audit_connection.execute(
                text(
                    """
                        INSERT INTO audit_log(
                          actor,actor_subject_kind,role,ip,action,object_type,
                          object_id,after_val
                        ) VALUES(
                          'auth-system','system',NULL,CAST(:ip AS inet),
                          'account_source_conflict',
                          'auth_identity',:object_id,
                          jsonb_build_object(
                            'provider_code',CAST(:provider_code AS text),
                            'result_code','ACCOUNT_SOURCE_CONFLICT'
                          )
                        )
                        """
                ),
                {
                    "ip": ip,
                    "object_id": normalized,
                    "provider_code": identity.provider_code,
                },
            )
        raise AccountSourceConflict("登录名已被其他认证身份占用") from None
