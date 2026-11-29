"""首次强制改密单次令牌的创建、fencing 租约抢占/释放与原子消费仓储辅助。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.auth.backends import InvalidCredentials, SessionStateUnavailable
from app.core.runtime_resources import ManagedAsyncEngine, bind_connection_audit_subject
from app.services.admin_invariant import lock_admin_invariant


class PasswordChangeInProgress(RuntimeError):
    """同一首次改密令牌已被另一个未过期租约占用。"""


@dataclass(frozen=True, slots=True)
class PasswordChangeClaim:
    """首次改密高成本计算前取得的数据库 fencing 租约。"""

    token_id: int
    lease_id: UUID
    lease_expires_at: datetime
    current_password_hash: str
    issued_credential_version: int = 1


class _SqlPasswordTokenMixin:
    """封装首次改密单次令牌的数据库状态转换。"""

    def _engine(self) -> ManagedAsyncEngine:
        raise NotImplementedError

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
    ) -> None:
        """只持久化令牌指纹，并绑定签发时的本地主体安全上下文。"""

        engine = self._engine()
        async with engine.begin() as connection:
            inserted = await connection.execute(
                text(
                    """
                        INSERT INTO password_change_token(
                          token_hash,account_id,identity_id,provider_code,purpose,
                          normalized_login_name,issued_security_version,
                          issued_credential_version,status,expires_at
                        )
                        SELECT
                          :token_hash,ua.id,ai.id,ap.code,'initial_password',
                          ai.normalized_login_name,ua.security_version,
                          lc.credential_version,'available',:expires_at
                        FROM user_account ua
                        JOIN auth_identity ai ON ai.account_id=ua.id
                        JOIN auth_provider ap ON ap.id=ai.provider_id
                        JOIN local_credential lc ON lc.identity_id=ai.id
                        WHERE ua.id=:account_id
                          AND ai.id=:identity_id
                          AND ap.code=:provider_code
                          AND ai.normalized_login_name=:login_name
                          AND ua.security_version=:security_version
                          AND ua.status=1 AND ai.status=1 AND ap.enabled=TRUE
                          AND lc.must_change_password=TRUE
                          AND lc.temporary_password_expires_at > clock_timestamp()
                        RETURNING id
                        """
                ),
                {
                    "token_hash": token_hash,
                    "account_id": account_id,
                    "identity_id": identity_id,
                    "provider_code": provider_code,
                    "login_name": login_name,
                    "security_version": security_version,
                    "expires_at": expires_at,
                },
            )
            if inserted.scalar_one_or_none() is None:
                raise InvalidCredentials("本地改密上下文已失效")

    async def claim_password_change_token(
        self,
        *,
        token_hash: str,
        account_id: int,
        identity_id: int,
        provider_code: str,
        login_name: str,
    ) -> PasswordChangeClaim:
        """短事务取得首次改密租约；昂贵 Argon2 不在事务内执行。"""

        lease_id = uuid4()
        engine = self._engine()
        try:
            async with engine.begin() as connection:
                await lock_admin_invariant(connection)
                selected = await connection.execute(
                    text(
                        """
                        SELECT pct.id,pct.status,
                               pct.processing_lease_expires_at,
                               pct.processing_lease_expires_at>now() AS lease_active,
                               lc.password_hash
                        FROM password_change_token pct
                        JOIN user_account ua ON ua.id=pct.account_id
                        JOIN auth_identity ai
                          ON ai.id=pct.identity_id AND ai.account_id=ua.id
                        JOIN auth_provider ap ON ap.id=ai.provider_id
                        JOIN local_credential lc ON lc.identity_id=ai.id
                        WHERE pct.token_hash=:token_hash
                          AND pct.account_id=:account_id
                          AND pct.identity_id=:identity_id
                          AND pct.provider_code=:provider_code
                          AND pct.purpose='initial_password'
                          AND pct.normalized_login_name=:login_name
                          AND pct.expires_at>now()
                          AND pct.issued_security_version=ua.security_version
                          AND pct.issued_credential_version=lc.credential_version
                          AND ua.status=1 AND ai.status=1 AND ap.enabled=TRUE
                          AND ap.code=:provider_code
                          AND ai.normalized_login_name=:login_name
                          AND lc.must_change_password=TRUE
                        FOR UPDATE OF pct,ua
                        """
                    ),
                    {
                        "token_hash": token_hash,
                        "account_id": account_id,
                        "identity_id": identity_id,
                        "provider_code": provider_code,
                        "login_name": login_name,
                    },
                )
                row = selected.mappings().one_or_none()
                if row is None:
                    raise InvalidCredentials("改密令牌无效、已过期或已使用")
                status = str(row["status"])
                if status == "processing" and bool(row["lease_active"]):
                    raise PasswordChangeInProgress("改密请求处理中")
                if status not in {"available", "processing"}:
                    raise InvalidCredentials("改密令牌无效、已过期或已使用")
                claimed = await connection.execute(
                    text(
                        """
                        UPDATE password_change_token SET
                          status='processing',
                          processing_lease_id=:lease_id,
                          processing_lease_expires_at=now()+INTERVAL '30 seconds'
                        WHERE id=:token_id
                        RETURNING processing_lease_expires_at
                        """
                    ),
                    {"token_id": int(row["id"]), "lease_id": lease_id},
                )
                lease_expires_at = claimed.scalar_one()
                return PasswordChangeClaim(
                    token_id=int(row["id"]),
                    lease_id=lease_id,
                    lease_expires_at=lease_expires_at,
                    current_password_hash=str(row["password_hash"]),
                )
        except SQLAlchemyError as error:
            raise SessionStateUnavailable("改密令牌状态暂不可用") from error

    async def release_password_change_token(
        self,
        *,
        token_id: int,
        lease_id: UUID,
    ) -> bool:
        """仅持有当前 fencing UUID 的请求可以释放首次改密租约。"""

        engine = self._engine()
        try:
            async with engine.begin() as connection:
                released = await connection.execute(
                    text(
                        """
                        UPDATE password_change_token SET
                          status='available',
                          processing_lease_id=NULL,
                          processing_lease_expires_at=NULL
                        WHERE id=:token_id
                          AND status='processing'
                          AND processing_lease_id=:lease_id
                        RETURNING id
                        """
                    ),
                    {"token_id": token_id, "lease_id": lease_id},
                )
                return released.scalar_one_or_none() is not None
        except SQLAlchemyError as error:
            raise SessionStateUnavailable("改密令牌状态暂不可用") from error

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
    ) -> None:
        """在一个 PostgreSQL 事务内消费首次改密令牌、改密、撤权并审计。"""

        engine = self._engine()
        try:
            async with engine.begin() as connection:
                await lock_admin_invariant(connection)
                locked = await connection.execute(
                    text(
                        """
                        SELECT pct.id
                        FROM password_change_token pct
                        JOIN user_account ua ON ua.id=pct.account_id
                        JOIN auth_identity ai
                          ON ai.id=pct.identity_id AND ai.account_id=ua.id
                        JOIN auth_provider ap ON ap.id=ai.provider_id
                        JOIN local_credential lc ON lc.identity_id=ai.id
                        WHERE pct.id=:token_id
                          AND pct.account_id=:account_id
                          AND pct.identity_id=:identity_id
                          AND pct.provider_code=:provider_code
                          AND pct.purpose='initial_password'
                          AND pct.normalized_login_name=:login_name
                          AND pct.status='processing'
                          AND pct.processing_lease_id=:lease_id
                          AND pct.processing_lease_expires_at>now()
                          AND pct.expires_at>now()
                          AND pct.issued_security_version=ua.security_version
                          AND pct.issued_credential_version=lc.credential_version
                          AND ua.status=1 AND ai.status=1 AND ap.enabled=TRUE
                          AND ap.code=:provider_code
                          AND ai.normalized_login_name=:login_name
                          AND lc.must_change_password=TRUE
                        FOR UPDATE OF pct,ua
                        """
                    ),
                    {
                        "token_id": token_id,
                        "lease_id": lease_id,
                        "account_id": account_id,
                        "identity_id": identity_id,
                        "provider_code": provider_code,
                        "login_name": login_name,
                    },
                )
                if locked.scalar_one_or_none() is None:
                    raise InvalidCredentials("改密令牌无效、已过期或已使用")
                updated = await connection.execute(
                    text(
                        """
                        UPDATE local_credential SET
                          password_hash=:password_hash,
                          must_change_password=FALSE,
                          temporary_password_expires_at=NULL,
                          credential_version=credential_version+1,
                          password_changed_at=now(),updated_at=now()
                        WHERE identity_id=:identity_id
                          AND must_change_password=TRUE
                        RETURNING identity_id
                        """
                    ),
                    {
                        "identity_id": identity_id,
                        "password_hash": password_hash,
                    },
                )
                if updated.scalar_one_or_none() is None:
                    raise InvalidCredentials("本地改密上下文已失效")
                await connection.execute(
                    text(
                        """
                        UPDATE user_account SET security_version=security_version+1,
                          updated_at=now() WHERE id=:account_id
                        """
                    ),
                    {"account_id": account_id},
                )
                await connection.execute(
                    text(
                        """
                        UPDATE password_change_token SET
                          status=CASE WHEN id=:token_id THEN 'consumed' ELSE 'revoked' END,
                          consumed_at=CASE WHEN id=:token_id THEN now() ELSE NULL END,
                          processing_lease_id=NULL,
                          processing_lease_expires_at=NULL
                        WHERE account_id=:account_id
                          AND status IN ('available','processing')
                        """
                    ),
                    {"token_id": int(token_id), "account_id": account_id},
                )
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
        except SQLAlchemyError as error:
            raise SessionStateUnavailable("改密事务状态暂不可用") from error
