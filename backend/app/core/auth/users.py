"""平台主体、认证身份、本地凭据与会话版本的 PostgreSQL 仓储。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol, cast
from uuid import UUID

from sqlalchemy import RowMapping, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.auth.accounts import (
    AccountNotFound,
    LocalAccountRecord,
    PlatformAccount,
)
from app.core.auth.backends import (
    AuthenticatedIdentity,
    InvalidCredentials,
    SessionStateUnavailable,
)
from app.core.auth.department import valid_account_department
from app.core.auth.roles import Role
from app.core.auth.users_external import (
    SECURITY_SESSION_SELECT,
    _security_account,
    audit_human_login,
    synchronize_external_identity,
)
from app.core.auth.users_password_tokens import (
    PasswordChangeClaim,
    PasswordChangeInProgress,
    _SqlPasswordTokenMixin,
)
from app.core.runtime_resources import (
    ManagedAsyncEngine,
    bind_connection_audit_subject,
    database_engine,
)
from app.services.admin_invariant import lock_admin_invariant
from app.settings import Settings, get_settings

__all__ = [
    "LOCAL_ACCOUNT_SELECT",
    "SECURITY_SESSION_SELECT",
    "AuthContextChanged",
    "PasswordChangeAuthorization",
    "PasswordChangeClaim",
    "PasswordChangeInProgress",
    "SqlUserRepository",
    "UserRepository",
    "load_security_session_from_connection",
]

LOCAL_ACCOUNT_SELECT = """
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
  ap.enabled AS provider_enabled,
  lc.must_change_password,
  lc.password_hash,
  lc.credential_version,
  (lc.temporary_password_expires_at > clock_timestamp()) AS temporary_password_valid
FROM user_account ua
JOIN auth_identity ai ON ai.account_id=ua.id
JOIN auth_provider ap ON ap.id=ai.provider_id
JOIN local_credential lc ON lc.identity_id=ai.id
"""


class AuthContextChanged(RuntimeError):
    """管理员处置或并发改密已使安全/凭据版本失效。"""


@dataclass(frozen=True, slots=True)
class PasswordChangeAuthorization:
    """日常改密重新认证后可提交的安全快照。"""

    account_id: int
    identity_id: int
    provider_code: Literal["local"]
    normalized_login_name: str
    expected_security_version: int
    expected_credential_version: int


async def load_security_session_from_connection(
    connection: AsyncConnection,
    account_id: int,
    identity_id: int,
) -> PlatformAccount:
    """复用调用方持有的认证事务读取权威投影，避免同池嵌套借连接。"""

    result = await connection.execute(
        text(
            f"""
            {SECURITY_SESSION_SELECT}
            WHERE ua.id=:account_id AND ai.id=:identity_id
            """
        ),
        {"account_id": account_id, "identity_id": identity_id},
    )
    row = result.mappings().one_or_none()
    if row is None:
        raise InvalidCredentials("无效或已吊销的令牌")
    return _security_account(row)


def _local_record(row: RowMapping) -> LocalAccountRecord:
    return LocalAccountRecord(
        account=PlatformAccount(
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
            must_change_password=bool(row["must_change_password"]),
        ),
        password_hash=str(row["password_hash"]),
        credential_version=int(row["credential_version"]),
        temporary_password_valid=bool(row.get("temporary_password_valid", False)),
    )


class UserRepository(Protocol):
    async def find_local_account(
        self,
        normalized_login_name: str,
    ) -> LocalAccountRecord | None: ...

    async def upgrade_local_password_hash(
        self,
        *,
        expected: LocalAccountRecord,
        password_hash: str,
    ) -> bool: ...

    async def load_security_session(
        self,
        account_id: int,
        identity_id: int,
    ) -> PlatformAccount: ...

    async def resolve_identity(
        self,
        identity: AuthenticatedIdentity,
        ip: str,
    ) -> PlatformAccount: ...

    async def find_local_account_by_id(
        self,
        account_id: int,
    ) -> LocalAccountRecord | None: ...

    async def create_password_change_token(
        self,
        *,
        token_hash: str,
        account_id: int,
        identity_id: int,
        provider_code: str,
        login_name: str,
        security_version: int,
        expires_at: datetime,
    ) -> None: ...

    async def claim_password_change_token(
        self,
        *,
        token_hash: str,
        account_id: int,
        identity_id: int,
        provider_code: str,
        login_name: str,
    ) -> PasswordChangeClaim: ...

    async def release_password_change_token(
        self,
        *,
        token_id: int,
        lease_id: UUID,
    ) -> bool: ...

    async def consume_password_change_and_update(
        self,
        *,
        token_id: int,
        lease_id: UUID,
        account_id: int,
        identity_id: int,
        provider_code: str,
        login_name: str,
        password_hash: str,
        actor: str,
        ip: str,
    ) -> None: ...

    async def change_local_password(
        self,
        *,
        account_id: int,
        identity_id: int,
        password_hash: str,
        actor: str,
        ip: str,
        expected_security_version: int,
        expected_credential_version: int,
    ) -> None: ...

    async def invalidate_sessions(
        self,
        actor: PlatformAccount,
        account_id: int,
        ip: str,
    ) -> None: ...

    async def audit_logout(self, actor: PlatformAccount, ip: str) -> None: ...

    async def audit_refresh(self, actor: PlatformAccount, ip: str) -> None: ...


class SqlUserRepository(_SqlPasswordTokenMixin):
    """账号写入、版本失效与无敏感审计均使用稳定 account_id。"""

    _audit_login = staticmethod(audit_human_login)

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def _engine(self) -> ManagedAsyncEngine:
        return database_engine(self.settings.database_url_for("auth"))

    async def find_local_account(
        self,
        normalized_login_name: str,
    ) -> LocalAccountRecord | None:
        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    f"""
                        {LOCAL_ACCOUNT_SELECT}
                        WHERE ap.code='local'
                          AND ai.normalized_login_name=:normalized_login_name
                        """
                ),
                {"normalized_login_name": normalized_login_name},
            )
            row = result.mappings().one_or_none()
            return _local_record(row) if row is not None else None

    async def upgrade_local_password_hash(
        self,
        *,
        expected: LocalAccountRecord,
        password_hash: str,
    ) -> bool:
        """锁内复核旧凭据后仅升级摘要；不改会话版本、密码期限或首次改密状态。"""

        account = expected.account
        engine = self._engine()
        try:
            async with engine.begin() as connection:
                await lock_admin_invariant(connection)
                result = await connection.execute(
                    text(f"""
                        {LOCAL_ACCOUNT_SELECT}
                        WHERE ua.id=:account_id AND ai.id=:identity_id
                          AND ap.code='local'
                        FOR UPDATE OF ua,ai,ap,lc
                    """),
                    {"account_id": account.account_id, "identity_id": account.identity_id},
                )
                row = result.mappings().one_or_none()
                if row is None:
                    return False
                current = _local_record(row)
                if (
                    current.account != account
                    or not account.active
                    or not valid_account_department(account.role, account.dept)
                    or current.password_hash != expected.password_hash
                    or current.credential_version != expected.credential_version
                ):
                    return False
                updated = await connection.execute(
                    text("""
                        UPDATE local_credential
                        SET password_hash=:password_hash,updated_at=now()
                        WHERE identity_id=:identity_id AND password_hash=:expected_hash
                          AND credential_version=:credential_version
                          AND must_change_password=:must_change
                          AND (NOT must_change_password
                               OR temporary_password_expires_at > clock_timestamp())
                        RETURNING identity_id
                    """),
                    {
                        "identity_id": account.identity_id,
                        "password_hash": password_hash,
                        "expected_hash": expected.password_hash,
                        "credential_version": expected.credential_version,
                        "must_change": account.must_change_password,
                    },
                )
                if updated.scalar_one_or_none() is None:
                    return False
                await bind_connection_audit_subject(
                    connection,
                    subject_kind="human",
                    actor_name=account.login_name,
                    account_id=account.account_id,
                    identity_id=account.identity_id,
                )
                await connection.execute(
                    text("""
                        INSERT INTO audit_log(
                          actor,actor_subject_kind,actor_account_id,actor_identity_id,
                          action,object_type,object_id,after_val
                        ) VALUES(
                          :actor,'human',:account_id,:identity_id,
                          'local_password_rehash','user_account',:object_id,
                          jsonb_build_object('provider_code','local','upgraded',TRUE)
                        )
                    """),
                    {
                        "actor": account.login_name,
                        "account_id": account.account_id,
                        "identity_id": account.identity_id,
                        "object_id": str(account.account_id),
                    },
                )
                return True
        except SQLAlchemyError:
            raise SessionStateUnavailable("本地凭据维护状态暂不可用") from None

    async def find_local_account_by_id(
        self,
        account_id: int,
    ) -> LocalAccountRecord | None:
        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    f"""
                        {LOCAL_ACCOUNT_SELECT}
                        WHERE ap.code='local' AND ua.id=:account_id
                        """
                ),
                {"account_id": account_id},
            )
            row = result.mappings().one_or_none()
            return _local_record(row) if row is not None else None

    async def resolve_identity(
        self,
        identity: AuthenticatedIdentity,
        ip: str,
    ) -> PlatformAccount:
        """把 Provider 结果解析为稳定主体；来源冲突由全局唯一名裁决。"""

        if identity.account is not None:
            if not valid_account_department(identity.account.role, identity.account.dept):
                raise InvalidCredentials("账号部门无效")
            await self._record_local_login(identity.account, ip)
            return identity.account
        return await self._synchronize_external(identity, ip)

    async def _record_local_login(self, account: PlatformAccount, ip: str) -> None:
        engine = self._engine()
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                        UPDATE user_account SET last_login_at=now(),updated_at=now()
                        WHERE id=:account_id AND status=1
                        """
                ),
                {"account_id": account.account_id},
            )
            await audit_human_login(connection, account, ip)

    async def _synchronize_external(
        self,
        identity: AuthenticatedIdentity,
        ip: str,
    ) -> PlatformAccount:
        return await synchronize_external_identity(self._engine(), identity, ip)

    async def change_local_password(
        self,
        *,
        account_id: int,
        identity_id: int,
        password_hash: str,
        actor: str,
        ip: str,
        expected_security_version: int,
        expected_credential_version: int,
    ) -> None:
        """短事务 CAS 安全版本与凭据版本；Argon2 不得在本锁内执行。"""

        engine = self._engine()
        async with engine.begin() as connection:
            await lock_admin_invariant(connection)
            cas = await connection.execute(
                text(
                    """
                        UPDATE user_account ua
                        SET security_version = ua.security_version + 1,
                            updated_at = now()
                        WHERE ua.id = :account_id
                          AND ua.status = 1
                          AND ua.security_version = :expected_security_version
                          AND EXISTS (
                            SELECT 1
                            FROM auth_identity ai
                            JOIN auth_provider ap ON ap.id = ai.provider_id
                            WHERE ai.id = :identity_id
                              AND ai.account_id = ua.id
                              AND ai.status = 1
                              AND ap.code = 'local'
                              AND ap.enabled = TRUE
                          )
                        RETURNING ua.id
                        """
                ),
                {
                    "account_id": account_id,
                    "identity_id": identity_id,
                    "expected_security_version": expected_security_version,
                },
            )
            if cas.scalar_one_or_none() is None:
                raise AuthContextChanged("账号安全状态已变化")
            updated = await connection.execute(
                text(
                    """
                        UPDATE local_credential
                        SET password_hash = :password_hash,
                            must_change_password = FALSE,
                            temporary_password_expires_at = NULL,
                            credential_version = credential_version + 1,
                            password_changed_at = now(),
                            updated_at = now()
                        WHERE identity_id = :identity_id
                          AND credential_version = :expected_credential_version
                          AND must_change_password = FALSE
                        RETURNING identity_id
                        """
                ),
                {
                    "identity_id": identity_id,
                    "password_hash": password_hash,
                    "expected_credential_version": expected_credential_version,
                },
            )
            if updated.scalar_one_or_none() is None:
                raise AuthContextChanged("账号安全状态已变化")
            await bind_connection_audit_subject(
                connection,
                subject_kind="human",
                actor_name=actor,
                account_id=account_id,
                identity_id=identity_id,
            )
            await connection.execute(
                text(
                    """
                        INSERT INTO audit_log(
                          actor,actor_subject_kind,actor_account_id,actor_identity_id,
                          role,ip,action,object_type,object_id,after_val
                        ) VALUES(
                          :actor,'human',:account_id,:identity_id,
                          NULL,CAST(:ip AS inet),'local_password_change',
                          'user_account',:object_id,
                          jsonb_build_object('provider_code','local')
                        )
                        """
                ),
                {
                    "actor": actor,
                    "account_id": account_id,
                    "identity_id": identity_id,
                    "ip": ip,
                    "object_id": str(account_id),
                },
            )

    async def load_security_session(
        self,
        account_id: int,
        identity_id: int,
    ) -> PlatformAccount:
        engine = self._engine()
        async with engine.connect() as connection:
            return await load_security_session_from_connection(
                connection,
                account_id,
                identity_id,
            )

    async def invalidate_sessions(
        self,
        actor: PlatformAccount,
        account_id: int,
        ip: str,
    ) -> None:
        engine = self._engine()
        async with engine.begin() as connection:
            await lock_admin_invariant(connection)
            updated = await connection.execute(
                text(
                    """
                        UPDATE user_account SET security_version = security_version + 1,
                          updated_at=now() WHERE id=:account_id RETURNING id
                        """
                ),
                {"account_id": account_id},
            )
            if updated.scalar_one_or_none() is None:
                raise AccountNotFound(account_id)
            await connection.execute(
                text(
                    """
                        INSERT INTO audit_log(
                          actor,actor_subject_kind,actor_account_id,actor_identity_id,
                          role,ip,action,object_type,object_id
                        ) VALUES(
                          :actor,'human',:actor_account_id,:actor_identity_id,
                          :role,CAST(:ip AS inet),'force_logout',
                          'user_account',:object_id
                        )
                        """
                ),
                {
                    "actor": actor.login_name,
                    "actor_account_id": actor.account_id,
                    "actor_identity_id": actor.identity_id,
                    "role": actor.role,
                    "ip": ip,
                    "object_id": str(account_id),
                },
            )

    async def audit_logout(self, actor: PlatformAccount, ip: str) -> None:
        engine = self._engine()
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                        INSERT INTO audit_log(
                          actor,actor_subject_kind,actor_account_id,actor_identity_id,
                          role,ip,action,object_type,object_id
                        ) VALUES(
                          :actor,'human',:actor_account_id,:actor_identity_id,
                          :role,CAST(:ip AS inet),'logout',
                          'user_account',:object_id
                        )
                        """
                ),
                {
                    "actor": actor.login_name,
                    "actor_account_id": actor.account_id,
                    "actor_identity_id": actor.identity_id,
                    "role": actor.role,
                    "ip": ip,
                    "object_id": str(actor.account_id),
                },
            )

    async def audit_refresh(self, actor: PlatformAccount, ip: str) -> None:
        """持久化成功 refresh 事件；失败必须由调用方吊销新会话。"""

        engine = self._engine()
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                        INSERT INTO audit_log(
                          actor,actor_subject_kind,actor_account_id,actor_identity_id,
                          role,ip,action,object_type,object_id
                        ) VALUES(
                          :actor,'human',:actor_account_id,:actor_identity_id,
                          :role,CAST(:ip AS inet),'session_refresh',
                          'user_account',:object_id
                        )
                        """
                ),
                {
                    "actor": actor.login_name,
                    "actor_account_id": actor.account_id,
                    "actor_identity_id": actor.identity_id,
                    "role": actor.role,
                    "ip": ip,
                    "object_id": str(actor.account_id),
                },
            )
