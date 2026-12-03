"""JWT 签名、解码、声明校验与确定性轮换绑定编解码辅助。"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from uuid import uuid4

import jwt

from app.core.auth.backends import InvalidCredentials, SessionStateUnavailable
from app.core.auth.jwt.tokens import (
    ACCESS_TOKEN_TYPE,
    JWT_AUDIENCE,
    JWT_ISSUER,
    PASSWORD_CHANGE_TOKEN_TYPE,
    PASSWORD_CHANGE_TTL,
    REFRESH_TOKEN_TYPE,
    SESSION_MODES,
    JwtClaims,
    JwtKeyring,
    ReauthenticationRequired,
    _read_session_mode,
)
from app.core.auth.roles import is_role

LOGGER = logging.getLogger(__name__)


def _int_field(value: object) -> int:
    if isinstance(value, int | float | str | bytes | bytearray):
        return int(value)
    raise TypeError("invalid integer claim")


def _float_field(value: object) -> float:
    if isinstance(value, int | float | str | bytes | bytearray):
        return float(value)
    raise TypeError("invalid float claim")


class _JwtCodecMixin:
    """无 IO 的 JWT/Refresh 载荷编解码与格式核验逻辑。"""

    _keyring: JwtKeyring
    accept_legacy: bool
    clock: Callable[[], datetime]
    ttl: timedelta
    refresh_ttl: timedelta

    @staticmethod
    def _require_stable(claims: JwtClaims) -> None:
        if (
            claims.account_id < 1
            or claims.identity_id < 1
            or not claims.provider_code
            or not claims.login_name
            or claims.security_version < 1
        ):
            raise ValueError("token requires stable account, identity and security claims")

    def _common_payload(
        self,
        claims: JwtClaims,
        *,
        token_type: str,
        session_id: str,
        ttl: timedelta,
    ) -> dict[str, object]:
        self._require_stable(claims)
        now = self.clock()
        payload: dict[str, object] = {
            "iss": JWT_ISSUER,
            "aud": JWT_AUDIENCE,
            "sub": str(claims.account_id),
            "identity_id": claims.identity_id,
            "provider_code": claims.provider_code,
            "login_name": claims.login_name,
            "display_name": claims.display_name,
            "dept": claims.dept,
            "role": claims.role,
            "security_version": claims.security_version,
            "token_type": token_type,
            "sid": session_id,
            "jti": uuid4().hex,
            "iat": now.timestamp(),
            "exp": int((now + ttl).timestamp()),
            "session_mode": (
                claims.session_mode if claims.session_mode in SESSION_MODES else "refresh"
            ),
        }
        if claims.provider_code == "ad":
            if (
                claims.auth_time is None
                or claims.reauth_deadline is None
                or claims.auth_policy_version is None
            ):
                raise ReauthenticationRequired("AD 会话已到期，请重新登录")
            payload["auth_time"] = float(claims.auth_time)
            payload["reauth_deadline"] = float(claims.reauth_deadline)
            payload["auth_policy_version"] = int(claims.auth_policy_version)
        return payload

    def _access_ttl_for(self, claims: JwtClaims) -> timedelta:
        if claims.provider_code != "ad" or claims.reauth_deadline is None:
            return self.ttl
        remaining = float(claims.reauth_deadline) - self.clock().timestamp()
        if remaining <= 0:
            raise ReauthenticationRequired("AD 会话已到期，请重新登录")
        return min(self.ttl, timedelta(seconds=remaining))

    def _encode_access(self, claims: JwtClaims, session_id: str) -> str:
        selected_ttl = self._access_ttl_for(claims)
        return jwt.encode(
            self._common_payload(
                claims,
                token_type=ACCESS_TOKEN_TYPE,
                session_id=session_id,
                ttl=selected_ttl,
            ),
            self._signing_key(),
            algorithm="HS256",
            headers={"kid": str(self._keyring.active_version)},
        )

    def _encode_refresh(
        self,
        claims: JwtClaims,
        session_id: str,
        family_expires_at: int,
        tab_id: str,
    ) -> tuple[str, dict[str, object]]:
        payload = self._common_payload(
            claims,
            token_type=REFRESH_TOKEN_TYPE,
            session_id=session_id,
            ttl=self.refresh_ttl,
        )
        payload["family_exp"] = family_expires_at
        payload["exp"] = family_expires_at
        payload["tab_id"] = tab_id
        return (
            jwt.encode(
                payload,
                self._signing_key(),
                algorithm="HS256",
                headers={"kid": str(self._keyring.active_version)},
            ),
            payload,
        )

    def _encode_refresh_replacement(
        self,
        claims: JwtClaims,
        session_id: str,
        family_expires_at: int,
        tab_id: str,
        *,
        predecessor_token: str,
        predecessor_payload: Mapping[str, object],
        key_version: int,
    ) -> tuple[str, dict[str, object]]:
        """按前序 token 确定性生成下一代 refresh，便于 grace 安全重建。"""

        try:
            issued_at = _float_field(predecessor_payload["iat"])
            key = self._keyring.keys[key_version]
        except (KeyError, TypeError, ValueError):
            raise InvalidCredentials("无效或已使用的刷新令牌") from None
        payload = self._common_payload(
            claims,
            token_type=REFRESH_TOKEN_TYPE,
            session_id=session_id,
            ttl=self.refresh_ttl,
        )
        # display_name 不参与权威匹配，可能在不递增 security_version 时变化；
        # 轮换结果必须仅由前序 token 决定，保证响应丢失重试可重建同一 token。
        payload["display_name"] = str(predecessor_payload["display_name"])
        payload["iat"] = issued_at
        payload["jti"] = hmac.new(
            key,
            b"refresh-rotation\x00" + predecessor_token.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:32]
        payload["family_exp"] = family_expires_at
        payload["exp"] = family_expires_at
        payload["tab_id"] = tab_id
        if str(predecessor_payload.get("provider_code")) == "ad":
            try:
                payload["auth_time"] = _float_field(predecessor_payload["auth_time"])
                payload["reauth_deadline"] = _float_field(predecessor_payload["reauth_deadline"])
                payload["auth_policy_version"] = _int_field(
                    predecessor_payload["auth_policy_version"]
                )
            except (KeyError, TypeError, ValueError):
                raise ReauthenticationRequired("AD 会话已到期，请重新登录") from None
        return (
            jwt.encode(
                payload,
                key,
                algorithm="HS256",
                headers={"kid": str(key_version)},
            ),
            payload,
        )

    def _signing_key(self) -> bytes:
        """当前活动签名 key；旧版本仅保留在验证 keyring 中。"""

        return self._keyring.keys[self._keyring.active_version]

    def issue(self, claims: JwtClaims) -> str:
        """仅供不需要 refresh 的内部测试/窄流程签发短访问令牌。"""

        return self._encode_access(claims, uuid4().hex)

    @staticmethod
    def _refresh_key(session_id: str) -> str:
        return f"auth:jwt:refresh-family:{session_id}"

    @staticmethod
    def _refresh_binding(payload: Mapping[str, object]) -> str:
        return json.dumps(
            {
                "account_id": _int_field(payload["sub"]),
                "identity_id": _int_field(payload["identity_id"]),
                "jti": str(payload["jti"]),
                "provider_code": str(payload["provider_code"]),
                "security_version": _int_field(payload["security_version"]),
                "family_exp": _int_field(payload["family_exp"]),
                "tab_id": str(payload["tab_id"]),
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    @staticmethod
    def _session_mode_key(session_id: str) -> str:
        return f"auth:jwt:session-mode:{session_id}"

    def issue_change_challenge(
        self,
        *,
        account_id: int,
        identity_id: int,
        provider_code: str,
        login_name: str,
    ) -> str:
        """签发本地账号首次改密的一次性 HS256 挑战令牌（非明文口令）。"""
        if account_id < 1 or identity_id < 1 or provider_code != "local":
            raise ValueError("password change token requires a local identity")
        now = self.clock()
        payload: dict[str, object] = {
            "iss": JWT_ISSUER,
            "aud": JWT_AUDIENCE,
            "sub": str(account_id),
            "identity_id": identity_id,
            "provider_code": provider_code,
            "login_name": login_name,
            "token_type": PASSWORD_CHANGE_TOKEN_TYPE,
            "jti": uuid4().hex,
            "iat": now.timestamp(),
            "exp": int((now + PASSWORD_CHANGE_TTL).timestamp()),
        }
        return jwt.encode(
            payload,
            self._signing_key(),
            algorithm="HS256",
            headers={"kid": str(self._keyring.active_version)},
        )

    def _decode(
        self,
        token: str,
        *,
        allow_expired: bool = False,
    ) -> dict[str, object]:
        # Bound attacker-controlled input before Base64/JSON parsing.
        if (
            not isinstance(token, str)
            or not 1 <= len(token) <= 8192
            or not token.isascii()
            or len(token.partition(".")[0]) > 1024
        ):
            raise InvalidCredentials("无效或已吊销的令牌")
        try:
            header = jwt.get_unverified_header(token)
        except (jwt.PyJWTError, RecursionError):
            raise InvalidCredentials("无效或已吊销的令牌") from None
        kid = header.get("kid")
        if kid is None:
            if not self.accept_legacy:
                raise InvalidCredentials("无效或已吊销的令牌")
            key = self._keyring.keys.get(1) or self._keyring.keys[self._keyring.active_version]
            LOGGER.warning("legacy JWT without kid accepted")
        else:
            try:
                raw_kid = str(kid)
                if not raw_kid.isdigit() or str(int(raw_kid)) != raw_kid:
                    raise ValueError("invalid kid")
                key = self._keyring.keys[int(raw_kid)]
            except (TypeError, ValueError, KeyError):
                raise InvalidCredentials("无效或已吊销的令牌") from None
        try:
            payload: dict[str, object] = dict(
                jwt.decode(
                    token,
                    key,
                    algorithms=["HS256"],
                    options={
                        "verify_exp": False,
                        "verify_iat": False,
                        "verify_aud": False,
                        "verify_iss": False,
                    },
                )
            )
        except (jwt.PyJWTError, RecursionError):
            raise InvalidCredentials("无效或已吊销的令牌") from None
        if payload.get("iss") != JWT_ISSUER or payload.get("aud") != JWT_AUDIENCE:
            raise InvalidCredentials("无效或已吊销的令牌")
        if not {"sub", "token_type", "jti", "iat", "exp"}.issubset(payload):
            raise InvalidCredentials("无效或已吊销的令牌")
        try:
            expires_at = _int_field(payload["exp"])
        except (TypeError, ValueError):
            raise InvalidCredentials("无效或已吊销的令牌") from None
        # Access 过期交给 verify()：AD 完整重认证截止必须优先于普通 exp。
        if (
            not allow_expired
            and expires_at <= int(self.clock().timestamp())
            and payload.get("token_type") != ACCESS_TOKEN_TYPE
        ):
            raise InvalidCredentials("无效或已吊销的令牌")
        return payload

    @staticmethod
    def _stable_ids(payload: Mapping[str, object]) -> tuple[int, int]:
        try:
            account_id = _int_field(payload["sub"])
            identity_id = _int_field(payload["identity_id"])
        except (KeyError, TypeError, ValueError):
            raise InvalidCredentials("无效或已吊销的令牌") from None
        if account_id < 1 or identity_id < 1:
            raise InvalidCredentials("无效或已吊销的令牌")
        return account_id, identity_id

    def _claims(self, payload: Mapping[str, object]) -> JwtClaims:
        required = {
            "identity_id",
            "provider_code",
            "login_name",
            "display_name",
            "dept",
            "role",
            "security_version",
            "sid",
        }
        if not required.issubset(payload):
            raise InvalidCredentials("无效或已吊销的令牌")
        account_id, identity_id = self._stable_ids(payload)
        role = str(payload["role"])
        if not is_role(role):
            raise InvalidCredentials("无效或已吊销的令牌")
        try:
            security_version = _int_field(payload["security_version"])
        except (TypeError, ValueError):
            raise InvalidCredentials("无效或已吊销的令牌") from None
        session_id = str(payload["sid"])
        if security_version < 1 or not session_id:
            raise InvalidCredentials("无效或已吊销的令牌")
        auth_time = None
        reauth_deadline = None
        auth_policy_version = None
        if str(payload["provider_code"]) == "ad":
            try:
                auth_time = _float_field(payload["auth_time"])
                reauth_deadline = _float_field(payload["reauth_deadline"])
                auth_policy_version = _int_field(payload["auth_policy_version"])
            except (KeyError, TypeError, ValueError):
                raise ReauthenticationRequired("AD 会话已到期，请重新登录") from None
            if auth_policy_version < 1:
                raise ReauthenticationRequired("AD 会话已到期，请重新登录")
        return JwtClaims(
            account_id=account_id,
            identity_id=identity_id,
            provider_code=str(payload["provider_code"]),
            login_name=str(payload["login_name"]),
            display_name=str(payload["display_name"]),
            dept=str(payload["dept"]),
            role=role,
            security_version=security_version,
            jti=str(payload["jti"]),
            session_id=session_id,
            auth_time=auth_time,
            reauth_deadline=reauth_deadline,
            auth_policy_version=auth_policy_version,
            session_mode=_read_session_mode(payload),
        )

    @staticmethod
    def _refresh_grace_bindings(state: object) -> tuple[str, str] | None:
        if isinstance(state, bytes):
            try:
                state = state.decode("utf-8")
            except UnicodeError:
                return None
        if not isinstance(state, str):
            return None
        parts = state.split("\n", 2)
        if len(parts) != 3 or parts[0] != "grace" or not parts[1] or not parts[2]:
            return None
        return parts[1], parts[2]

    @staticmethod
    def _redis_text(value: object) -> str:
        if isinstance(value, bytes):
            try:
                return value.decode("utf-8")
            except UnicodeError:
                raise SessionStateUnavailable("refresh token state unavailable") from None
        if isinstance(value, str):
            return value
        raise SessionStateUnavailable("refresh token state unavailable")

    def _refresh_for_binding(
        self,
        binding: str,
        *,
        claims: JwtClaims,
        session_id: str,
        family_expires_at: int,
        tab_id: str,
        predecessor_token: str,
        predecessor_payload: Mapping[str, object],
    ) -> str:
        """从受限 keyring 重建 Lua 已确认的 replacement，不在 Redis 保存 token。"""

        for key_version in sorted(self._keyring.keys):
            candidate, candidate_payload = self._encode_refresh_replacement(
                claims,
                session_id,
                family_expires_at,
                tab_id,
                predecessor_token=predecessor_token,
                predecessor_payload=predecessor_payload,
                key_version=key_version,
            )
            candidate_binding = self._refresh_binding(candidate_payload)
            if hmac.compare_digest(candidate_binding, binding):
                return candidate
        raise SessionStateUnavailable("refresh token state unavailable")
