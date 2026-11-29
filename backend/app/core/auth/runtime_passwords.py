"""认证门面的密码重认证与首次/日常改密流程。"""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable
from typing import Protocol

from app.core.auth.accounts import AccountSourceConflict, PlatformAccount
from app.core.auth.admission import AdmissionBusy
from app.core.auth.backends import (
    AuthenticatedIdentity,
    AuthenticationPurpose,
    InvalidCredentials,
    ProviderCapacityUnavailable,
    ProviderDisabled,
    ProviderUnavailable,
    SessionStateUnavailable,
)
from app.core.auth.identity import normalize_login_name
from app.core.auth.jwt import JwtClaims, JwtService
from app.core.auth.password_screening import PasswordScreeningUnavailable
from app.core.auth.passwords import PasswordPolicy, PasswordPolicyViolation
from app.core.auth.service import AccountLocked, RateLimited
from app.core.auth.users import (
    AuthContextChanged,
    PasswordChangeAuthorization,
    PasswordChangeClaim,
    PasswordChangeInProgress,
    UserRepository,
)
from app.core.bounded_executor import ExecutorBackpressure
from app.core.errors import ApiError
from app.services.user_management import LastAdminProtected


async def _run_auth_bounded[T](
    function: Callable[..., T],
    *args: object,
    timeout_s: float,
) -> T:
    import app.core.auth.runtime as runtime_module

    return await runtime_module.run_bounded(
        function,
        *args,
        timeout_s=timeout_s,
        pool="auth_hash",
    )


class AuthenticationService(Protocol):
    async def authenticate(
        self,
        provider_code: str,
        login_name: str,
        password: str,
        ip: str,
        *,
        purpose: AuthenticationPurpose = "login",
    ) -> AuthenticatedIdentity: ...

    async def record_bound_success(self, username: str) -> None: ...

    async def record_completed_success(
        self,
        identity: AuthenticatedIdentity,
        ip: str,
    ) -> None: ...


class PasswordHasher(Protocol):
    def hash(self, password: str) -> str: ...

    def verify(self, encoded: str, password: str) -> bool: ...

    def verify_or_dummy(self, encoded: str | None, password: str) -> bool: ...


class _AuthPasswordLifecycleMixin:
    """封装当前主体二次密码重验、首次强制改密与本地账号日常改密。"""

    auth: AuthenticationService
    users: UserRepository
    tokens: JwtService
    passwords: PasswordHasher
    policy: PasswordPolicy

    async def _record_bound_success(self, account: PlatformAccount) -> None:
        raise NotImplementedError

    async def _record_completed_success(
        self,
        identity: AuthenticatedIdentity,
        ip: str,
    ) -> None:
        raise NotImplementedError

    @staticmethod
    def _admission_busy(error: AdmissionBusy) -> ApiError:
        raise NotImplementedError

    async def verify(
        self,
        token: str,
        *,
        security_session_loader: Callable[[int, int], Awaitable[PlatformAccount]] | None = None,
    ) -> JwtClaims:
        raise NotImplementedError

    async def reauthenticate_current(
        self,
        claims: JwtClaims,
        password: str,
        ip: str,
    ) -> PasswordChangeAuthorization | None:
        """只用当前显式 Provider 重验密码，并拒绝认证身份切换。"""

        try:
            identity = await self.auth.authenticate(
                claims.provider_code,
                claims.login_name,
                password,
                ip,
                purpose="reauthentication",
            )
        except AdmissionBusy as error:
            raise self._admission_busy(error) from None
        except AccountLocked:
            raise ApiError(
                423,
                "ACCOUNT_LOCKED",
                "账号失败次数已达阈值，请使用正确凭据重试",
                None,
            ) from None
        except RateLimited as error:
            raise ApiError(429, "RATE_LIMITED", str(error), None) from None
        except ProviderCapacityUnavailable:
            raise ApiError(
                503,
                "AUTH_PROVIDER_UNAVAILABLE",
                "认证源容量暂不可用，请稍后重试",
                None,
            ) from None
        except SessionStateUnavailable:
            raise ApiError(
                503,
                "AUTH_SESSION_UNAVAILABLE",
                "会话权威状态暂不可用，请稍后重试",
                None,
            ) from None
        except ProviderUnavailable:
            raise ApiError(
                503,
                "AUTH_PROVIDER_UNAVAILABLE",
                "认证源暂不可用，请稍后重试",
                None,
            ) from None
        except (InvalidCredentials, ProviderDisabled):
            raise ApiError(401, "STEP_UP_REQUIRED", "二次认证失败", None) from None
        same_identity = identity.provider_code == claims.provider_code and normalize_login_name(
            identity.login_name
        ) == normalize_login_name(claims.login_name)
        try:
            account = (
                identity.account
                if identity.account is not None
                else await self.users.resolve_identity(identity, ip)
            )
        except (AccountSourceConflict, InvalidCredentials, LastAdminProtected):
            raise ApiError(401, "STEP_UP_REQUIRED", "二次认证失败", None) from None
        same_identity = same_identity and (
            account.account_id == claims.account_id
            and account.identity_id == claims.identity_id
            and account.provider_code == claims.provider_code
            and normalize_login_name(account.login_name) == normalize_login_name(claims.login_name)
            and account.dept == claims.dept
            and account.role == claims.role
            and account.security_version == claims.security_version
        )
        if not same_identity:
            raise ApiError(401, "STEP_UP_REQUIRED", "二次认证失败", None)
        await self._record_bound_success(account)
        if claims.provider_code != "local":
            await self._record_completed_success(identity, ip)
            return None
        record = await self.users.find_local_account(account.normalized_login_name)
        if record is None or record.account.account_id != account.account_id:
            raise ApiError(401, "STEP_UP_REQUIRED", "二次认证失败", None)
        authorization = PasswordChangeAuthorization(
            account_id=account.account_id,
            identity_id=account.identity_id,
            provider_code="local",
            normalized_login_name=account.normalized_login_name,
            expected_security_version=account.security_version,
            expected_credential_version=record.credential_version,
        )
        await self._record_completed_success(identity, ip)
        return authorization

    async def change_initial_password(
        self,
        change_token: str,
        new_password: str,
        ip: str = "0.0.0.0",
    ) -> None:
        try:
            claims = self.tokens.read_password_change(change_token)
            self.policy.validate(new_password, username=claims.login_name)
            claim = await self.users.claim_password_change_token(
                token_hash=self.tokens.password_change_digest(change_token),
                account_id=claims.account_id,
                identity_id=claims.identity_id,
                provider_code=claims.provider_code,
                login_name=normalize_login_name(claims.login_name),
            )
            try:
                same_password = await _run_auth_bounded(
                    self.passwords.verify,
                    claim.current_password_hash,
                    new_password,
                    timeout_s=5,
                )
            except ExecutorBackpressure:
                await self._release_password_change_claim(claim)
                raise ApiError(
                    503,
                    "AUTH_PROVIDER_UNAVAILABLE",
                    "认证源容量暂不可用，请稍后重试",
                    None,
                ) from None
            except TimeoutError:
                raise ApiError(
                    503,
                    "AUTH_PROVIDER_UNAVAILABLE",
                    "认证源容量暂不可用，请稍后重试",
                    None,
                ) from None
            if same_password:
                await self._release_password_change_claim(claim)
                raise PasswordPolicyViolation("新密码不能与当前密码相同")
            try:
                password_hash = await _run_auth_bounded(
                    self.passwords.hash,
                    new_password,
                    timeout_s=5,
                )
            except ExecutorBackpressure:
                await self._release_password_change_claim(claim)
                raise ApiError(
                    503,
                    "AUTH_PROVIDER_UNAVAILABLE",
                    "认证源容量暂不可用，请稍后重试",
                    None,
                ) from None
            except TimeoutError:
                raise ApiError(
                    503,
                    "AUTH_PROVIDER_UNAVAILABLE",
                    "认证源容量暂不可用，请稍后重试",
                    None,
                ) from None
            await self.users.consume_password_change_and_update(
                token_id=claim.token_id,
                lease_id=claim.lease_id,
                account_id=claims.account_id,
                identity_id=claims.identity_id,
                provider_code=claims.provider_code,
                login_name=normalize_login_name(claims.login_name),
                password_hash=password_hash,
                actor=claims.login_name,
                ip=ip,
            )
        except PasswordScreeningUnavailable:
            raise ApiError(
                503,
                "AUTH_PROVIDER_UNAVAILABLE",
                "密码安全检查暂不可用，请联系管理员",
                None,
            ) from None
        except PasswordPolicyViolation as error:
            raise ApiError(
                422,
                "PASSWORD_POLICY_VIOLATION",
                str(error),
                None,
            ) from None
        except PasswordChangeInProgress:
            raise ApiError(
                409,
                "STATE_CONFLICT",
                "改密请求处理中，请稍后重试",
                None,
            ) from None
        except InvalidCredentials:
            raise ApiError(
                401,
                "UNAUTHORIZED",
                "改密令牌无效、已过期或已使用",
                None,
            ) from None
        except SessionStateUnavailable:
            raise ApiError(
                503,
                "AUTH_SESSION_UNAVAILABLE",
                "会话权威状态暂不可用，请稍后重试",
                None,
            ) from None

    async def _release_password_change_claim(
        self,
        claim: PasswordChangeClaim,
    ) -> None:
        released = await self.users.release_password_change_token(
            token_id=claim.token_id,
            lease_id=claim.lease_id,
        )
        if not released:
            raise PasswordChangeInProgress("改密租约已变化")

    async def change_password(
        self,
        token: str,
        current_password: str,
        new_password: str,
        ip: str,
    ) -> None:
        claims = await self.verify(token)
        if claims.provider_code != "local":
            raise ApiError(
                409,
                "STATE_CONFLICT",
                "仅本地账号支持修改密码",
                None,
            )
        try:
            authorization = await self.reauthenticate_current(claims, current_password, ip)
        except ApiError as error:
            if error.code == "STEP_UP_REQUIRED":
                raise ApiError(401, "UNAUTHORIZED", "当前密码错误", None) from None
            raise
        if authorization is None:
            raise ApiError(409, "STATE_CONFLICT", "仅本地账号支持修改密码", None)
        if secrets.compare_digest(
            current_password.encode("utf-8"),
            new_password.encode("utf-8"),
        ):
            raise ApiError(
                422,
                "PASSWORD_POLICY_VIOLATION",
                "新密码不能与当前密码相同",
                None,
            )
        try:
            self.policy.validate(new_password, username=claims.login_name)
        except PasswordScreeningUnavailable:
            raise ApiError(
                503,
                "AUTH_PROVIDER_UNAVAILABLE",
                "密码安全检查暂不可用，请联系管理员",
                None,
            ) from None
        except PasswordPolicyViolation as error:
            raise ApiError(
                422,
                "PASSWORD_POLICY_VIOLATION",
                str(error),
                None,
            ) from None
        try:
            password_hash = await _run_auth_bounded(
                self.passwords.hash,
                new_password,
                timeout_s=5,
            )
        except (ExecutorBackpressure, TimeoutError):
            raise ApiError(
                503,
                "AUTH_PROVIDER_UNAVAILABLE",
                "认证源容量暂不可用，请稍后重试",
                None,
            ) from None
        try:
            await self.users.change_local_password(
                account_id=authorization.account_id,
                identity_id=authorization.identity_id,
                password_hash=password_hash,
                actor=claims.login_name,
                ip=ip,
                expected_security_version=authorization.expected_security_version,
                expected_credential_version=authorization.expected_credential_version,
            )
        except AuthContextChanged:
            raise ApiError(
                409,
                "AUTH_CONTEXT_CHANGED",
                "账号安全状态已变化，请重新登录后重试",
                None,
            ) from None
