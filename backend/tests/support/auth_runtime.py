"""认证服务测试共享的账号、密码变更和会话依赖。"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from app.core.auth.accounts import LocalAccountRecord, PlatformAccount
from app.core.auth.backends import (
    AuthenticatedIdentity,
    AuthenticationPurpose,
    InvalidCredentials,
)
from app.core.auth.jwt import JwtService
from app.core.auth.runtime import (
    AuthFacade,
)
from app.core.auth.users import AuthContextChanged, PasswordChangeClaim, PasswordChangeInProgress
from tests.support.auth_session import SECRET

IP = "10.0.0.8"
TAB_ID = "b" * 32


def account(*, must_change_password: bool) -> PlatformAccount:
    return PlatformAccount(
        account_id=8,
        identity_id=18,
        provider_code="local",
        login_name="admin",
        normalized_login_name="admin",
        display_name="管理员",
        dept="平台部",
        role="admin",
        security_version=3,
        account_enabled=True,
        identity_enabled=True,
        must_change_password=must_change_password,
    )


class FakeKeyValue:
    def __init__(self) -> None:
        self.values: dict[str, object] = {}

    async def get(self, key: str) -> object | None:
        return self.values.get(key)

    async def set(self, key: str, value: object, *, ex: int) -> None:
        self.values[key] = value

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)

    async def increment(self, key: str, *, window_s: int) -> int:
        del window_s
        current = self.values.get(key, 0)
        value = (current if isinstance(current, int) else 0) + 1
        self.values[key] = value
        return value

    async def eval(self, script: str, numkeys: int, *args: object) -> object:
        from app.core.auth.jwt import eval_memory_jwt_script
        from app.core.auth.session_policy import eval_memory_session_policy

        jwt_result = eval_memory_jwt_script(self.values, script, args)
        if jwt_result is not None:
            return jwt_result
        policy_result = eval_memory_session_policy(self.values, script, args)
        if policy_result is not None or "auth-session-policy-" in script:
            return policy_result
        raise AssertionError(f"unexpected Lua script keys={numkeys}")


class FakeAuthService:
    def __init__(self, identity: AuthenticatedIdentity | Exception) -> None:
        self.identity = identity
        self.calls: list[tuple[str, str, str, str]] = []
        self.purposes: list[AuthenticationPurpose] = []
        self.bound_successes: list[str] = []

    async def authenticate(
        self,
        provider_code: str,
        login_name: str,
        password: str,
        ip: str,
        *,
        purpose: AuthenticationPurpose = "login",
    ) -> AuthenticatedIdentity:
        self.calls.append((provider_code, login_name, password, ip))
        self.purposes.append(purpose)
        if isinstance(self.identity, Exception):
            raise self.identity
        return self.identity

    async def record_bound_success(self, username: str) -> None:
        self.bound_successes.append(username)


class FakeUserRepository:
    def __init__(self, value: PlatformAccount) -> None:
        self.value = value
        self.resolved: list[tuple[AuthenticatedIdentity, str]] = []
        self.changed: list[dict[str, object]] = []
        self.password_change_tokens: dict[str, dict[str, object]] = {}
        self.refresh_audits: list[tuple[PlatformAccount, str]] = []
        self.logout_audits: list[tuple[PlatformAccount, str]] = []
        self.fail_refresh_audit = False
        self.reject_password_cas = False
        self._next_password_token_id = 1

    async def resolve_identity(
        self,
        identity: AuthenticatedIdentity,
        ip: str,
    ) -> PlatformAccount:
        self.resolved.append((identity, ip))
        return self.value

    async def find_local_account(
        self,
        normalized_login_name: str,
    ) -> LocalAccountRecord | None:
        if normalized_login_name != self.value.normalized_login_name:
            return None
        return LocalAccountRecord(self.value, "encoded-current")

    async def find_local_account_by_id(self, account_id: int) -> LocalAccountRecord | None:
        if account_id != self.value.account_id:
            return None
        return LocalAccountRecord(self.value, "encoded-current")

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
        self.password_change_tokens[token_hash] = {
            "id": self._next_password_token_id,
            "account_id": account_id,
            "identity_id": identity_id,
            "provider_code": provider_code,
            "login_name": login_name,
            "security_version": security_version,
            "expires_at": expires_at,
            "status": "available",
        }
        self._next_password_token_id += 1

    async def claim_password_change_token(
        self,
        *,
        token_hash: str,
        account_id: int,
        identity_id: int,
        provider_code: str,
        login_name: str,
    ) -> PasswordChangeClaim:
        token = self.password_change_tokens.get(token_hash)
        if token is None or token["status"] not in {"available", "processing"}:
            raise InvalidCredentials("used")
        if token["status"] == "processing":
            raise PasswordChangeInProgress("processing")
        if (
            token["account_id"] != account_id
            or token["identity_id"] != identity_id
            or token["provider_code"] != provider_code
            or token["login_name"] != login_name
            or token["security_version"] != self.value.security_version
        ):
            raise InvalidCredentials("context mismatch")
        lease_id = uuid4()
        lease_expires_at = datetime.now(UTC) + timedelta(seconds=30)
        token["status"] = "processing"
        token["lease_id"] = lease_id
        token["lease_expires_at"] = lease_expires_at
        return PasswordChangeClaim(
            token_id=int(token["id"]),
            lease_id=lease_id,
            lease_expires_at=lease_expires_at,
            current_password_hash="encoded-current",
        )

    async def release_password_change_token(
        self,
        *,
        token_id: int,
        lease_id: UUID,
    ) -> bool:
        token = next(
            (
                candidate
                for candidate in self.password_change_tokens.values()
                if candidate["id"] == token_id
            ),
            None,
        )
        if token is None or token["status"] != "processing" or token.get("lease_id") != lease_id:
            return False
        token["status"] = "available"
        token["lease_id"] = None
        token["lease_expires_at"] = None
        return True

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
        token = next(
            (
                candidate
                for candidate in self.password_change_tokens.values()
                if candidate["id"] == token_id
            ),
            None,
        )
        if token is None or token["status"] != "processing" or token.get("lease_id") != lease_id:
            raise InvalidCredentials("used")
        if (
            token["account_id"] != account_id
            or token["identity_id"] != identity_id
            or token["provider_code"] != provider_code
            or token["login_name"] != login_name
            or token["security_version"] != self.value.security_version
        ):
            raise InvalidCredentials("context mismatch")
        token["status"] = "consumed"
        token["lease_id"] = None
        token["lease_expires_at"] = None
        await self.change_local_password(
            account_id=account_id,
            identity_id=identity_id,
            password_hash=password_hash,
            actor=actor,
            ip=ip,
            expected_security_version=self.value.security_version,
            expected_credential_version=1,
        )

    async def change_local_password(
        self,
        *,
        account_id: int,
        identity_id: int,
        password_hash: str,
        actor: str,
        ip: str,
        expected_security_version: int = 1,
        expected_credential_version: int = 1,
    ) -> None:
        if self.reject_password_cas:
            raise AuthContextChanged("账号安全状态已变化")
        self.changed.append(
            {
                "account_id": account_id,
                "identity_id": identity_id,
                "password_hash": password_hash,
                "actor": actor,
                "ip": ip,
                "expected_security_version": expected_security_version,
                "expected_credential_version": expected_credential_version,
            }
        )
        self.value = replace(
            self.value,
            security_version=self.value.security_version + 1,
            must_change_password=False,
        )

    async def load_security_session(
        self,
        account_id: int,
        identity_id: int,
    ) -> PlatformAccount:
        assert account_id == self.value.account_id
        assert identity_id == self.value.identity_id
        return self.value

    async def invalidate_sessions(
        self,
        actor: PlatformAccount,
        account_id: int,
        ip: str,
    ) -> None:
        del actor, account_id, ip

    async def audit_logout(self, actor: PlatformAccount, ip: str) -> None:
        self.logout_audits.append((actor, ip))

    async def audit_refresh(self, actor: PlatformAccount, ip: str) -> None:
        if self.fail_refresh_audit:
            raise RuntimeError("audit unavailable")
        self.refresh_audits.append((actor, ip))


class FakeHasher:
    def __init__(self) -> None:
        self.hashed: list[str] = []
        self.verified: list[tuple[str | None, str]] = []

    def hash(self, password: str) -> str:
        self.hashed.append(password)
        return f"encoded:{password}"

    def verify(self, encoded: str, password: str) -> bool:
        self.verified.append((encoded, password))
        return encoded == "encoded-current" and password == "Current@Password123"

    def verify_or_dummy(self, encoded: str | None, password: str) -> bool:
        self.verified.append((encoded, password))
        return encoded == "encoded-current" and password == "Current@Password123"


def facade(
    *,
    must_change_password: bool,
) -> tuple[AuthFacade, FakeUserRepository, JwtService, FakeHasher]:
    value = account(must_change_password=must_change_password)
    identity = AuthenticatedIdentity(
        provider_code="local",
        login_name="admin",
        external_subject="local:admin",
        display_name="管理员",
        dept="平台部",
        groups=(),
        account=value,
    )
    users = FakeUserRepository(value)
    store = FakeKeyValue()
    tokens = JwtService(
        SECRET,
        store,
        clock=lambda: datetime(2026, 7, 16, 8, tzinfo=UTC),
        security_session_loader=users.load_security_session,
    )
    hasher = FakeHasher()
    return AuthFacade(FakeAuthService(identity), users, tokens, hasher), users, tokens, hasher
