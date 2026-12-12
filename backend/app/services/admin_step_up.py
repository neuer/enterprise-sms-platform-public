"""管理员高风险操作的当前 Provider 重认证与用途绑定单次授权。"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import Literal, Protocol

from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app.core.audit import AuditEvent
from app.core.auth.admin_authorization import AdminAuthorization
from app.core.auth.identity import validate_local_login_name
from app.core.auth.jwt import JwtClaims
from app.core.errors import ApiError
from app.core.sensitive_text import PHONE_IN_TEXT
from app.services.auth_provider import LdapProviderConfig
from app.services.export_step_up import ReauthenticationFacade, StepUpStore

ADMIN_STEP_UP_TTL_SECONDS = 300
AdminOperation = Literal[
    "config_update",
    "security_daily_config_update",
    "app_create",
    "app_update",
    "app_disable",
    "app_rotate_key",
    "app_revoke_old_key",
    "app_rotate_callback_secret",
    "user_create_admin",
    "user_role_change",
    "user_password_reset",
    "user_status_change",
    "provider_role_mapping_change",
    "provider_save_draft",
    "provider_enable_disable",
]
_CONSUME_LUA = """
local stored = redis.call('GET', KEYS[1])
if not stored then return 0 end
redis.call('DEL', KEYS[1])
if stored ~= ARGV[1] then return -1 end
return 1
"""
_FIELDS = {
    "catalog_import": {"sha256"},
    "config_update": {"items"},
    "security_daily_config_update": {
        "enabled",
        "recipients",
        "api_key_action",
        "expected_config_version",
    },
    "app_create": {"config"},
    "app_update": {"config", "expected_updated_at"},
    "app_disable": {"expected_updated_at"},
    "app_rotate_key": {"expected_updated_at"},
    "app_revoke_old_key": {"expected_updated_at"},
    "app_rotate_callback_secret": {"expected_updated_at"},
    "user_create_admin": {"username", "display_name", "dept", "role"},
    "user_role_change": {"role", "role_override"},
    "user_password_reset": {"action"},
    "user_status_change": {"status"},
    "provider_role_mapping_change": {"mappings", "expected_revision"},
    "provider_save_draft": {"config"},
    "provider_enable_disable": {"enabled", "draft_version"},
}


@dataclass(frozen=True, slots=True)
class AdminIntent:
    operation: AdminOperation | Literal["catalog_import"]
    target_id: str
    fingerprint: str


_UNAVAILABLE_ERRORS = (RedisError, SQLAlchemyError, OSError, TimeoutError)


def _unavailable_error() -> ApiError:
    return ApiError(503, "AUTH_SESSION_UNAVAILABLE", "二次认证授权暂不可用", None)


def _normalize_role_mappings(mappings: object, roles: set[str]) -> list[dict[str, str]]:
    """对齐认证源角色映射校验：非空长度、禁止手机号及大小写无关去重。"""

    if not isinstance(mappings, list) or len(mappings) > 100:
        raise ApiError(422, "INVALID_PARAM", "映射授权参数无效", None)
    normalized: list[dict[str, str]] = []
    seen_groups: set[str] = set()
    for item in mappings:
        if not isinstance(item, dict) or set(item) != {"external_group", "role", "dept"}:
            raise ApiError(422, "INVALID_PARAM", "映射授权参数无效", None)
        if (
            not isinstance(item["role"], str)
            or item["role"] not in roles
            or not isinstance(item["external_group"], str)
            or not isinstance(item["dept"], str)
        ):
            raise ApiError(422, "INVALID_PARAM", "映射授权参数无效", None)
        raw_group = item["external_group"]
        group = raw_group.strip()
        raw_dept = item["dept"]
        dept = raw_dept.strip()
        group_key = group.casefold()
        if (
            not 1 <= len(group) <= 255
            or PHONE_IN_TEXT.search(raw_group) is not None
            or group_key in seen_groups
            or not 1 <= len(dept) <= 128
            or PHONE_IN_TEXT.search(raw_dept) is not None
        ):
            raise ValueError("invalid role mapping parameters")
        seen_groups.add(group_key)
        normalized.append({"external_group": group, "role": item["role"], "dept": dept})
    return sorted(normalized, key=lambda item: item["external_group"])


def admin_intent(
    operation: AdminOperation | Literal["catalog_import"],
    target_id: str,
    parameters: Mapping[str, object],
) -> AdminIntent:
    """仅对服务器允许的非凭据参数规范化，不接受客户端自行声明的摘要。"""
    first_app_import = (
        operation == "app_create"
        and parameters.get("key_source") == "existing"
        and set(parameters) == {"config", "key_source"}
    )
    if operation not in _FIELDS or (not first_app_import and set(parameters) != _FIELDS[operation]):
        raise ApiError(422, "INVALID_PARAM", "二次认证操作参数不完整或包含未知字段", None)
    values: dict[str, object] = dict(parameters)
    if operation == "catalog_import":
        # 仅宿主交互工具使用，不扩展 HTTP 请求契约 AdminOperation。
        digest = values["sha256"]
        if (
            target_id != "first-app" or not isinstance(digest, str) or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
        ):
            raise ApiError(422, "INVALID_PARAM", "迁移清单无效", None)
    if operation.startswith("app_"):
        from app.services.app_contract import canonical_app_parameters, canonical_app_revision

        try:
            if operation == "app_create":
                if target_id != "new":
                    raise ValueError("invalid target")
            else:
                if not target_id.isascii() or not target_id.isdecimal() or int(target_id) <= 0:
                    raise ValueError("invalid target")
                target_id = str(int(target_id))
                values["expected_updated_at"] = canonical_app_revision(
                    values["expected_updated_at"]
                )
            if "config" in values:
                if not isinstance(values["config"], dict):
                    raise ValueError("invalid configuration")
                values["config"] = canonical_app_parameters(
                    values["config"],
                    create=operation == "app_create",
                )
        except (TypeError, ValueError):
            raise ApiError(422, "INVALID_PARAM", "应用二次认证参数无效", None) from None
    if operation == "security_daily_config_update":
        from app.services.security_daily.contract import validate_resend_recipients

        try:
            raw_recipients = values["recipients"]
            if (
                target_id != "default"
                or type(values["enabled"]) is not bool
                or not isinstance(values["api_key_action"], str)
                or values["api_key_action"] not in {"keep", "replace", "clear"}
                or type(values["expected_config_version"]) is not int
                or not 1 <= values["expected_config_version"] < 9007199254740991
                or not isinstance(raw_recipients, list)
            ):
                raise ValueError("invalid configuration")
            recipient_strs = [item for item in raw_recipients if isinstance(item, str)]
            if len(recipient_strs) != len(raw_recipients):
                raise ValueError("invalid configuration")
            values["recipients"] = list(validate_resend_recipients(recipient_strs))
        except (TypeError, ValueError):
            raise ApiError(422, "INVALID_PARAM", "安全日报二次认证参数无效", None) from None
    if operation == "config_update":
        from app.services.admin import canonical_config_intent_items

        try:
            if target_id != "default":
                raise ValueError("invalid target")
            values["items"] = canonical_config_intent_items(values["items"])
        except (TypeError, ValueError):
            raise ApiError(422, "INVALID_PARAM", "全局配置二次认证参数无效", None) from None
    roles = {"admin", "approver", "operator", "viewer"}
    if "role" in values and (not isinstance(values["role"], str) or values["role"] not in roles):
        raise ApiError(422, "INVALID_PARAM", "授权角色无效", None)
    if "role_override" in values and type(values["role_override"]) is not bool:
        raise ApiError(422, "INVALID_PARAM", "授权覆盖状态无效", None)
    if operation == "user_password_reset" and values["action"] != "reset":
        raise ApiError(422, "INVALID_PARAM", "凭据操作无效", None)
    if operation == "user_status_change" and (
        type(values["status"]) is not int or values["status"] not in {0, 1}
    ):
        raise ApiError(422, "INVALID_PARAM", "账号授权状态无效", None)
    if operation == "provider_enable_disable" and (
        type(values["enabled"]) is not bool
        or type(values["draft_version"]) is not int
        or not 1 <= values["draft_version"] <= 2147483647
    ):
        raise ApiError(422, "INVALID_PARAM", "认证源授权版本无效", None)
    if operation == "user_create_admin":
        if target_id != "new" or values["role"] != "admin":
            raise ApiError(422, "INVALID_PARAM", "创建管理员的授权目标无效", None)
        raw_username = values["username"]
        raw_display = values["display_name"]
        raw_dept = values["dept"]
        if (
            not isinstance(raw_username, str)
            or len(raw_username) > 64
            or not isinstance(raw_display, str)
            or len(raw_display) > 128
            or not isinstance(raw_dept, str)
            or len(raw_dept) > 128
        ):
            raise ApiError(422, "INVALID_PARAM", "账号授权参数无效", None)
        values["username"] = validate_local_login_name(raw_username)
        values["display_name"] = raw_display.strip()
        values["dept"] = raw_dept.strip()
    elif operation.startswith("user_"):
        if not target_id.isascii() or not target_id.isdecimal() or int(target_id) <= 0:
            raise ApiError(422, "INVALID_PARAM", "账号授权目标无效", None)
        target_id = str(int(target_id))
    elif not target_id or len(target_id) > 64:
        raise ApiError(422, "INVALID_PARAM", "认证源授权目标无效", None)
    if operation == "provider_save_draft":
        provider_cfg = values["config"]
        if not isinstance(provider_cfg, Mapping) or any(
            not isinstance(key, str) for key in provider_cfg
        ):
            raise ApiError(422, "INVALID_PARAM", "认证源授权配置无效", None)
        values["config"] = LdapProviderConfig.from_mapping(
            {key: val for key, val in provider_cfg.items() if isinstance(key, str)}
        ).to_mapping()
    if operation == "provider_role_mapping_change":
        revision = values["expected_revision"]
        if (
            not isinstance(revision, str)
            or len(revision) != 64
            or any(c not in "0123456789abcdef" for c in revision)
        ):
            raise ApiError(422, "INVALID_PARAM", "映射授权版本无效", None)
        values["mappings"] = _normalize_role_mappings(values["mappings"], roles)
    encoded = json.dumps(
        values, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    if len(encoded) > 65536:
        raise ApiError(422, "INVALID_PARAM", "二次认证操作参数过大", None)
    return AdminIntent(operation, target_id, hashlib.sha256(encoded.encode()).hexdigest())


def _binding(claims: JwtClaims, ip: str, intent: AdminIntent) -> str:
    return json.dumps(
        {
            "account_id": claims.account_id,
            "identity_id": claims.identity_id,
            "provider_code": claims.provider_code,
            "security_version": claims.security_version,
            "jti": claims.jti,
            "ip": ip,
            "operation": intent.operation,
            "target_id": intent.target_id,
            "fingerprint": intent.fingerprint,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _key(token: str) -> str:
    return "auth:admin-step-up:" + hashlib.sha256(token.encode()).hexdigest()


class AdminReauthenticationFacade(ReauthenticationFacade, Protocol):
    async def verify(self, token: str) -> JwtClaims: ...


class AdminStepUpService:
    """签发和消费均失败关闭；消费先于业务副作用，失败后不恢复令牌。"""

    def __init__(
        self,
        auth: AdminReauthenticationFacade,
        store: StepUpStore,
        audit_sink: Callable[[AuditEvent], Awaitable[None]],
    ) -> None:
        self.auth = auth
        self.store = store
        self.audit_sink = audit_sink

    @staticmethod
    def _require_admin(claims: JwtClaims) -> None:
        if (
            claims.role != "admin"
            or claims.account_id <= 0
            or claims.identity_id <= 0
            or not claims.jti
        ):
            raise ApiError(403, "FORBIDDEN", "仅当前有效管理员可操作", None)

    async def _audit(self, claims: JwtClaims, ip: str, intent: AdminIntent, result: str) -> None:
        await self.audit_sink(
            AuditEvent(
                principal=claims.principal,
                action="admin_step_up",
                object_type="admin_operation",
                object_id=intent.target_id,
                role=claims.role,
                ip=ip,
                after={"operation": intent.operation, "result": result},
            )
        )

    async def _audit_fail_closed(
        self, claims: JwtClaims, ip: str, intent: AdminIntent, result: str
    ) -> None:
        try:
            await self._audit(claims, ip, intent, result)
        except _UNAVAILABLE_ERRORS:
            raise _unavailable_error() from None

    async def issue(self, *, claims: JwtClaims, password: str, ip: str, intent: AdminIntent) -> str:
        self._require_admin(claims)
        try:
            await self.auth.reauthenticate_current(claims, password, ip)
        except Exception as error:
            try:
                await self._audit(claims, ip, intent, "reauthentication_failed")
            except _UNAVAILABLE_ERRORS:
                if isinstance(error, ApiError) and error.status_code >= 500:
                    raise error from None
                raise _unavailable_error() from None
            if isinstance(error, _UNAVAILABLE_ERRORS):
                raise _unavailable_error() from None
            raise
        token = secrets.token_urlsafe(32)
        key = _key(token)
        try:
            if not await self.store.set(
                key, _binding(claims, ip, intent), ex=ADMIN_STEP_UP_TTL_SECONDS
            ):
                raise RuntimeError("step-up store unavailable")
            await self._audit(claims, ip, intent, "issued")
        except (*_UNAVAILABLE_ERRORS, RuntimeError, ValueError, TypeError):
            with suppress(RedisError, OSError, TimeoutError, RuntimeError):
                await self.store.delete(key)
            raise _unavailable_error() from None
        return token

    async def consume(
        self,
        token: str | None,
        *,
        claims: JwtClaims,
        access_token: str,
        ip: str,
        intent: AdminIntent,
    ) -> AdminAuthorization:
        self._require_admin(claims)
        if not token:
            await self._audit_fail_closed(claims, ip, intent, "required")
            raise ApiError(401, "STEP_UP_REQUIRED", "该操作需要重新验证当前账号", None)
        try:
            result = await self.store.eval(
                _CONSUME_LUA, 1, _key(token), _binding(claims, ip, intent)
            )
        except (*_UNAVAILABLE_ERRORS, RuntimeError, ValueError, TypeError):
            await self._audit_fail_closed(claims, ip, intent, "unavailable")
            raise _unavailable_error() from None
        if int(result) != 1:
            await self._audit_fail_closed(claims, ip, intent, "rejected")
            raise ApiError(401, "STEP_UP_REQUIRED", "二次认证已失效，请重新验证当前账号", None)
        await self._audit_fail_closed(claims, ip, intent, "consumed")
        try:
            current = await self.auth.verify(access_token)
        except _UNAVAILABLE_ERRORS:
            raise _unavailable_error() from None
        self._require_admin(current)
        if _binding(current, ip, intent) != _binding(claims, ip, intent):
            raise ApiError(401, "STEP_UP_REQUIRED", "二次认证主体已变化", None)

        return AdminAuthorization.from_claims(current, intent)
