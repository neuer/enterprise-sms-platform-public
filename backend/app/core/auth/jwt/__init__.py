"""数据库权威安全上下文、短访问令牌与单次轮换 refresh token。"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta
from uuid import uuid4

from app.core.auth.accounts import PlatformAccount
from app.core.auth.backends import InvalidCredentials, SessionStateUnavailable
from app.core.auth.department import valid_account_department
from app.core.auth.jwt.codec import _float_field, _int_field, _JwtCodecMixin
from app.core.auth.jwt.revocation import (
    _REVOKE_SESSION_LUA,
    _ROTATE_REFRESH_LUA,
    ROTATE_REFRESH_LUA_TAG,
    eval_memory_jwt_script,
)
from app.core.auth.jwt.tokens import (
    ACCESS_TOKEN_TTL,
    ACCESS_TOKEN_TYPE,
    JWT_AUDIENCE,
    JWT_ISSUER,
    MAX_VALID_ACCESS_LIFETIME_MS,
    PASSWORD_CHANGE_TOKEN_TYPE,
    REFRESH_GRACE_SECONDS,
    REFRESH_TAB_ID_PATTERN,
    REFRESH_TOKEN_TTL,
    REFRESH_TOKEN_TYPE,
    IssuedTokenPair,
    JwtClaims,
    PasswordChangeClaims,
    ReauthenticationRequired,
    SessionMode,
    max_valid_access_lifetime_ms,
    parse_jwt_keyring,
    utc_now,
)
from app.core.auth.observability import (
    observe_access_only_refresh_block,
    observe_token_issue_denied,
    observe_token_issue_policy_load,
    observe_token_issue_policy_mismatch,
    observe_token_issue_policy_revision,
)
from app.core.auth.service import AsyncKeyValue
from app.core.auth.session_policy import (
    AuthSessionPolicy,
    effective_ad_deadline,
    load_auth_session_policy,
    publish_auth_session_policy,
)

__all__ = [
    "ACCESS_TOKEN_TYPE",
    "IssuedTokenPair",
    "JWT_AUDIENCE",
    "JWT_ISSUER",
    "JwtClaims",
    "JwtService",
    "MAX_VALID_ACCESS_LIFETIME_MS",
    "REFRESH_GRACE_SECONDS",
    "ROTATE_REFRESH_LUA_TAG",
    "ReauthenticationRequired",
    "SessionMode",
    "eval_memory_jwt_script",
    "max_valid_access_lifetime_ms",
    "parse_jwt_keyring",
]


class JwtService(_JwtCodecMixin):
    """短期 HS256 访问令牌与服务端单次轮换 refresh token。"""

    def __init__(
        self,
        secret: str,
        store: AsyncKeyValue,
        *,
        accept_legacy: bool = False,
        clock: Callable[[], datetime] = utc_now,
        ttl: timedelta = ACCESS_TOKEN_TTL,
        refresh_ttl: timedelta = REFRESH_TOKEN_TTL,
        security_session_loader: (Callable[[int, int], Awaitable[PlatformAccount]] | None) = None,
        session_policy_loader: Callable[[], Awaitable[AuthSessionPolicy]] | None = None,
    ) -> None:
        if ttl.total_seconds() <= 0 or ttl > timedelta(minutes=15):
            raise ValueError("JWT access ttl must be between 1 second and 15 minutes")
        if refresh_ttl < timedelta(minutes=1) or refresh_ttl > timedelta(days=7):
            raise ValueError("JWT refresh ttl must be between 1 minute and 7 days")
        self.secret = secret
        self._keyring = parse_jwt_keyring(secret)
        self.accept_legacy = accept_legacy
        self.store = store
        self.clock = clock
        self.ttl = ttl
        self.refresh_ttl = refresh_ttl
        self.security_session_loader = security_session_loader
        self.session_policy_loader = session_policy_loader

    async def publish_ad_session_policy(
        self,
        max_age_minutes: int,
        version: int = 1,
        *,
        min_accepted_policy_revision: int = 1,
    ) -> None:
        """测试/管理面发布入口；登录签发路径不得调用。"""

        await publish_auth_session_policy(
            self.store,
            AuthSessionPolicy(
                int(version),
                int(max_age_minutes),
                int(self.clock().timestamp()),
                int(min_accepted_policy_revision),
            ),
        )

    async def _current_ad_session_policy(self) -> AuthSessionPolicy:
        """签发、Access 与 Refresh 共用的 AuthSessionPolicyLoader 合同。"""

        try:
            if self.session_policy_loader is not None:
                return await self.session_policy_loader()
            return await load_auth_session_policy(self.store)
        except SessionStateUnavailable:
            raise
        except Exception:
            raise SessionStateUnavailable("AD session policy unavailable") from None

    async def _bind_ad_deadline(self, claims: JwtClaims) -> JwtClaims:
        """用当前权威策略快照绑定首次 AD 签发，禁止 480 回退或请求侧发布。"""

        if claims.provider_code != "ad":
            return claims
        try:
            policy = await self._current_ad_session_policy()
        except SessionStateUnavailable:
            observe_token_issue_policy_load("unavailable")
            observe_token_issue_denied("policy_unavailable")
            raise
        observe_token_issue_policy_load("success")
        observe_token_issue_policy_revision("ad", policy.revision)
        if claims.auth_policy_version is not None and claims.auth_policy_version != policy.revision:
            observe_token_issue_policy_mismatch("revision")
        auth_time = (
            float(claims.auth_time) if claims.auth_time is not None else self.clock().timestamp()
        )
        if claims.auth_time is not None and claims.reauth_deadline is not None:
            deadline = float(claims.reauth_deadline)
        else:
            deadline = auth_time + policy.ad_session_max_age_minutes * 60
        return JwtClaims(
            account_id=claims.account_id,
            identity_id=claims.identity_id,
            provider_code=claims.provider_code,
            login_name=claims.login_name,
            display_name=claims.display_name,
            dept=claims.dept,
            role=claims.role,
            security_version=claims.security_version,
            jti=claims.jti,
            session_id=claims.session_id,
            auth_time=auth_time,
            reauth_deadline=deadline,
            auth_policy_version=policy.revision,
            session_mode=claims.session_mode,
        )

    def _reject_expired_access(self, payload: Mapping[str, object]) -> None:
        """所有 Access Token 在 now >= exp 时失效；AD 截止优先在此之前判定。"""

        try:
            expires_at = _int_field(payload["exp"])
        except (KeyError, TypeError, ValueError):
            raise InvalidCredentials("无效或已吊销的令牌") from None
        if expires_at <= int(self.clock().timestamp()):
            raise InvalidCredentials("无效或已吊销的令牌")

    async def _enforce_ad_access_deadline(
        self,
        claims: JwtClaims,
        payload: Mapping[str, object],
    ) -> None:
        if claims.provider_code != "ad":
            return
        if claims.auth_time is None or claims.reauth_deadline is None:
            raise ReauthenticationRequired("AD 会话已到期，请重新登录")
        policy = await self._current_ad_session_policy()
        exp_value = _int_field(payload.get("exp", 0))
        if (
            claims.auth_policy_version is None
            or claims.auth_policy_version < policy.min_accepted_policy_revision
        ):
            remaining = max(1, exp_value - int(self.clock().timestamp()))
            await self._revoke_ad_family(claims, remaining)
            raise ReauthenticationRequired("AD 会话已到期，请重新登录")
        deadline = effective_ad_deadline(
            float(claims.auth_time),
            float(claims.reauth_deadline),
            policy,
        )
        if self.clock().timestamp() < deadline:
            return
        remaining = max(1, exp_value - int(self.clock().timestamp()))
        await self._revoke_ad_family(
            claims,
            remaining,
            session_ttl=max(1, int(self.ttl.total_seconds())),
        )
        raise ReauthenticationRequired("AD 会话已到期，请重新登录")

    def _remaining_ms(self, expires_at: int) -> int:
        return max(1, (int(expires_at) - int(self.clock().timestamp())) * 1000)

    async def _apply_session_revocation(
        self,
        *,
        jti: str,
        session_id: str,
        jti_requested_ms: int,
        session_requested_ms: int,
        unavailable_message: str = "JWT revocation state unavailable",
    ) -> None:
        """原子写入 JTI/Session 撤销并删除 Family；期限只延长不缩短。"""

        try:
            result = await self.store.eval(
                _REVOKE_SESSION_LUA,
                3,
                f"auth:jwt:revoked:{jti}",
                f"auth:jwt:session-revoked:{session_id}",
                self._refresh_key(session_id),
                str(max(1, jti_requested_ms)),
                str(max(1, session_requested_ms)),
                str(max_valid_access_lifetime_ms()),
            )
        except SessionStateUnavailable:
            raise
        except Exception:
            raise SessionStateUnavailable(unavailable_message) from None
        try:
            status = _int_field(result)
        except (TypeError, ValueError):
            raise SessionStateUnavailable(unavailable_message) from None
        if status != 1:
            raise SessionStateUnavailable(unavailable_message)

    async def _revoke_ad_family(
        self,
        claims: JwtClaims,
        remaining: int,
        *,
        session_ttl: int | None = None,
    ) -> None:
        session_requested_ms = max(1, remaining if session_ttl is None else session_ttl) * 1000
        await self._apply_session_revocation(
            jti=claims.jti,
            session_id=claims.session_id,
            jti_requested_ms=max(1, remaining) * 1000,
            session_requested_ms=session_requested_ms,
            unavailable_message="AD session revocation unavailable",
        )

    async def issue_pair(self, claims: JwtClaims, tab_id: str) -> IssuedTokenPair:
        if REFRESH_TAB_ID_PATTERN.fullmatch(tab_id) is None:
            raise ValueError("refresh token requires a 32-hex tab binding")
        claims = await self._bind_ad_deadline(claims)
        session_id = uuid4().hex
        access_token = self._encode_access(claims, session_id)
        family_expires_at = int((self.clock() + self.refresh_ttl).timestamp())
        refresh_token, refresh_payload = self._encode_refresh(
            claims,
            session_id,
            family_expires_at,
            tab_id,
        )
        remaining = max(1, family_expires_at - int(self.clock().timestamp()))
        try:
            await self.store.set(
                self._refresh_key(session_id),
                self._refresh_binding(refresh_payload),
                ex=remaining,
            )
        except Exception:
            raise SessionStateUnavailable("refresh token state unavailable") from None
        access_ttl = self._access_ttl_for(claims)
        return IssuedTokenPair(
            access_token,
            refresh_token,
            expires_in=max(1, min(900, int(access_ttl.total_seconds()))),
            refresh_expires_in=remaining,
        )

    async def issue_access_only(self, claims: JwtClaims) -> IssuedTokenPair:
        """只签发短期 Access，不创建 Refresh Family、Rotation Binding 或 Cookie 密文。"""

        claims = await self._bind_ad_deadline(
            JwtClaims(
                account_id=claims.account_id,
                identity_id=claims.identity_id,
                provider_code=claims.provider_code,
                login_name=claims.login_name,
                display_name=claims.display_name,
                dept=claims.dept,
                role=claims.role,
                security_version=claims.security_version,
                jti=claims.jti,
                session_id=claims.session_id,
                auth_time=claims.auth_time,
                reauth_deadline=claims.reauth_deadline,
                auth_policy_version=claims.auth_policy_version,
                session_mode="access_only",
            )
        )
        session_id = uuid4().hex
        access_token = self._encode_access(claims, session_id)
        access_ttl = self._access_ttl_for(claims)
        remaining = max(1, min(900, int(access_ttl.total_seconds())))
        try:
            await self.store.set(
                self._session_mode_key(session_id),
                "access_only",
                ex=remaining,
            )
        except Exception:
            raise SessionStateUnavailable("session mode projection unavailable") from None
        return IssuedTokenPair(
            access_token,
            "",
            expires_in=remaining,
            refresh_expires_in=0,
        )

    async def _authoritative(
        self,
        claims: JwtClaims,
        security_session_loader: Callable[[int, int], Awaitable[PlatformAccount]] | None = None,
    ) -> JwtClaims:
        if not valid_account_department(claims.role, claims.dept):
            raise InvalidCredentials("无效或已吊销的令牌")
        loader = security_session_loader or self.security_session_loader
        if loader is None:
            return claims
        try:
            current = await loader(
                claims.account_id,
                claims.identity_id,
            )
        except (InvalidCredentials, LookupError):
            raise InvalidCredentials("无效或已吊销的令牌") from None
        except SessionStateUnavailable:
            raise
        except Exception:
            raise SessionStateUnavailable("security session projection unavailable") from None
        if (
            not current.active
            or not valid_account_department(current.role, current.dept)
            or current.account_id != claims.account_id
            or current.identity_id != claims.identity_id
            or current.provider_code != claims.provider_code
            or current.login_name != claims.login_name
            or current.dept != claims.dept
            or current.role != claims.role
            or current.security_version != claims.security_version
        ):
            raise InvalidCredentials("无效或已吊销的令牌")
        return JwtClaims(
            account_id=current.account_id,
            identity_id=current.identity_id,
            provider_code=current.provider_code,
            login_name=current.login_name,
            display_name=current.display_name,
            dept=current.dept,
            role=current.role,
            security_version=current.security_version,
            jti=claims.jti,
            session_id=claims.session_id,
            auth_time=claims.auth_time,
            reauth_deadline=claims.reauth_deadline,
            auth_policy_version=claims.auth_policy_version,
            session_mode=claims.session_mode,
        )

    async def _ensure_account_not_revoked(
        self,
        payload: Mapping[str, object],
        claims: JwtClaims,
    ) -> None:
        try:
            revoked_after = await self.store.get(f"auth:jwt:account-revoked:{claims.account_id}")
            revoked_at = _float_field(revoked_after) if revoked_after is not None else None
            issued_at = _float_field(payload["iat"])
        except Exception:
            raise SessionStateUnavailable("JWT revocation state unavailable") from None
        if revoked_at is not None and issued_at <= revoked_at:
            raise InvalidCredentials("无效或已吊销的令牌")

    async def _ensure_session_not_revoked(self, claims: JwtClaims) -> None:
        try:
            state = await self.store.get(f"auth:jwt:session-revoked:{claims.session_id}")
        except Exception:
            raise SessionStateUnavailable("JWT revocation state unavailable") from None
        if state is None:
            return
        if self._refresh_grace_bindings(state) is not None:
            return
        if state in {"1", b"1"}:
            raise InvalidCredentials("无效或已吊销的令牌")
        raise SessionStateUnavailable("JWT revocation state unavailable")

    async def verify(
        self,
        token: str,
        *,
        security_session_loader: Callable[[int, int], Awaitable[PlatformAccount]] | None = None,
    ) -> JwtClaims:
        """验证签名、期限及全部撤销状态；事务内可复用受信任的权威投影读取器。"""
        payload = self._decode(token)
        if payload["token_type"] != ACCESS_TOKEN_TYPE:
            raise InvalidCredentials("无效或已吊销的令牌")
        claims = self._claims(payload)
        await self._enforce_ad_access_deadline(claims, payload)
        self._reject_expired_access(payload)
        try:
            if await self.store.get(f"auth:jwt:revoked:{claims.jti}") is not None:
                raise InvalidCredentials("无效或已吊销的令牌")
        except InvalidCredentials:
            raise
        except Exception:
            raise SessionStateUnavailable("JWT revocation state unavailable") from None
        await self._ensure_session_not_revoked(claims)
        await self._ensure_account_not_revoked(payload, claims)
        return await self._authoritative(claims, security_session_loader)

    async def rotate_refresh(self, token: str, tab_id: str) -> IssuedTokenPair:
        payload = self._decode(token)
        if payload["token_type"] != REFRESH_TOKEN_TYPE:
            raise InvalidCredentials("无效或已使用的刷新令牌")
        bound_tab_id = payload.get("tab_id")
        if (
            not isinstance(bound_tab_id, str)
            or REFRESH_TAB_ID_PATTERN.fullmatch(tab_id) is None
            or not hmac.compare_digest(bound_tab_id, tab_id)
        ):
            raise InvalidCredentials("刷新令牌与当前标签页不匹配")
        try:
            family_expires_at = _int_field(payload["family_exp"])
        except (KeyError, TypeError, ValueError):
            raise InvalidCredentials("无效或已使用的刷新令牌") from None
        remaining = family_expires_at - int(self.clock().timestamp())
        if family_expires_at != _int_field(payload["exp"]) or remaining < 1:
            raise InvalidCredentials("无效或已使用的刷新令牌")
        claims = self._claims(payload)
        if claims.session_mode == "access_only":
            observe_access_only_refresh_block("refresh_endpoint")
            raise InvalidCredentials("无效或已使用的刷新令牌")
        await self._ensure_session_not_revoked(claims)
        await self._ensure_account_not_revoked(payload, claims)
        claims = await self._authoritative(claims)
        session_id = claims.session_id
        await self._enforce_ad_session_max_age(
            payload,
            claims,
            remaining=remaining,
        )
        new_access = self._encode_access(claims, session_id)
        new_refresh, new_payload = self._encode_refresh_replacement(
            claims,
            session_id,
            family_expires_at,
            tab_id,
            predecessor_token=token,
            predecessor_payload=payload,
            key_version=self._keyring.active_version,
        )
        expected_binding = self._refresh_binding(payload)
        replacement_binding = self._refresh_binding(new_payload)
        try:
            result = await self.store.eval(
                _ROTATE_REFRESH_LUA,
                2,
                self._refresh_key(session_id),
                f"auth:jwt:session-revoked:{session_id}",
                expected_binding,
                replacement_binding,
                str(remaining),
                str(max(1, int(self.ttl.total_seconds()))),
                str(max_valid_access_lifetime_ms()),
            )
        except Exception:
            raise SessionStateUnavailable("refresh token state unavailable") from None
        if not isinstance(result, list | tuple) or len(result) != 2:
            raise SessionStateUnavailable("refresh token state unavailable")
        try:
            status = _int_field(result[0])
            returned_binding = self._redis_text(result[1])
        except (TypeError, ValueError):
            raise SessionStateUnavailable("refresh token state unavailable") from None
        if status == 1:
            if not hmac.compare_digest(
                returned_binding,
                replacement_binding,
            ):
                raise SessionStateUnavailable("refresh token state unavailable")
            selected_refresh = new_refresh
        elif status == 2:
            if not returned_binding:
                raise SessionStateUnavailable("refresh token state unavailable")
            selected_refresh = self._refresh_for_binding(
                returned_binding,
                claims=claims,
                session_id=session_id,
                family_expires_at=family_expires_at,
                tab_id=tab_id,
                predecessor_token=token,
                predecessor_payload=payload,
            )
        elif status == -2:
            raise SessionStateUnavailable("refresh token state unavailable")
        elif status in {-1, 0}:
            raise InvalidCredentials("无效或已使用的刷新令牌")
        else:
            raise SessionStateUnavailable("refresh token state unavailable")
        access_ttl = self._access_ttl_for(claims)
        return IssuedTokenPair(
            new_access,
            selected_refresh,
            expires_in=max(1, min(900, int(access_ttl.total_seconds()))),
            refresh_expires_in=remaining,
        )

    async def _enforce_ad_session_max_age(
        self,
        payload: Mapping[str, object],
        claims: JwtClaims,
        *,
        remaining: int,
    ) -> None:
        """AD family 只沿用最初密码认证时间，超期后原子吊销并要求重登。"""

        del payload
        if claims.provider_code != "ad":
            return
        if claims.auth_time is None or claims.reauth_deadline is None:
            raise ReauthenticationRequired("AD 会话已到期，请重新登录")
        policy = await self._current_ad_session_policy()
        if (
            claims.auth_policy_version is None
            or claims.auth_policy_version < policy.min_accepted_policy_revision
        ):
            await self._revoke_ad_family(claims, remaining)
            raise ReauthenticationRequired("AD 会话已到期，请重新登录")
        deadline = effective_ad_deadline(
            float(claims.auth_time),
            float(claims.reauth_deadline),
            policy,
        )
        if self.clock().timestamp() < deadline:
            return
        await self._revoke_ad_family(claims, remaining)
        raise ReauthenticationRequired("AD 会话已到期，请重新登录")

    def read_password_change(self, token: str) -> PasswordChangeClaims:
        payload = self._decode(token)
        required = {"identity_id", "provider_code", "login_name"}
        if payload["token_type"] != PASSWORD_CHANGE_TOKEN_TYPE or not required.issubset(payload):
            raise InvalidCredentials("无效或已使用的改密令牌")
        account_id, identity_id = self._stable_ids(payload)
        if str(payload["provider_code"]) != "local":
            raise InvalidCredentials("无效或已使用的改密令牌")
        return PasswordChangeClaims(
            account_id=account_id,
            identity_id=identity_id,
            provider_code="local",
            login_name=str(payload["login_name"]),
            jti=str(payload["jti"]),
            expires_at=_int_field(payload["exp"]),
        )

    @staticmethod
    def password_change_digest(token: str) -> str:
        """只返回已签名短期改密 JWT 的不可逆 SHA-256 指纹，供数据库单次状态绑定。"""

        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    async def revoke_token(self, token: str) -> None:
        """仅用经签名的 access sid 吊销 family，过期令牌不因此获得认证能力。"""

        payload = self._decode(token, allow_expired=True)
        if payload["token_type"] != ACCESS_TOKEN_TYPE:
            raise InvalidCredentials("无效或已吊销的令牌")
        claims = self._claims(payload)
        remaining_ms = self._remaining_ms(_int_field(payload["exp"]))
        session_requested_ms = max(
            remaining_ms,
            max(1, int(self.ttl.total_seconds() * 1000)),
        )
        await self._apply_session_revocation(
            jti=claims.jti,
            session_id=claims.session_id,
            jti_requested_ms=remaining_ms,
            session_requested_ms=session_requested_ms,
        )

    async def revoke_refresh_token(self, token: str) -> JwtClaims:
        """用仍可验证的 refresh token 吊销整个 family，支持 access 已过期的登出。"""

        payload = self._decode(token)
        if payload["token_type"] != REFRESH_TOKEN_TYPE:
            raise InvalidCredentials("无效或已使用的刷新令牌")
        claims = self._claims(payload)
        remaining_ms = self._remaining_ms(_int_field(payload["exp"]))
        await self._apply_session_revocation(
            jti=claims.jti,
            session_id=claims.session_id,
            jti_requested_ms=remaining_ms,
            session_requested_ms=remaining_ms,
        )
        return claims

    async def revoke_user(self, account_id: int) -> None:
        try:
            await self.store.set(
                f"auth:jwt:account-revoked:{account_id}",
                self.clock().timestamp(),
                ex=max(1, int(self.refresh_ttl.total_seconds())),
            )
        except Exception:
            raise SessionStateUnavailable("JWT revocation state unavailable") from None
