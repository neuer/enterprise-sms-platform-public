"""管理员审计查询与系统参数安全编排。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from ipaddress import IPv4Network, IPv6Network
from typing import Protocol
from uuid import UUID

from app.core.auth.accounts import SecurityPrincipal
from app.core.auth.admin_authorization import AdminAuthorization
from app.core.auth.backends import SessionStateUnavailable
from app.core.auth.session_policy import AuthSessionPolicy
from app.core.query_bounds import ensure_page_offset
from app.core.sensitive_text import PHONE_IN_TEXT
from app.services.alert import validate_alert_destinations
from app.services.app_contract import canonical_app_revision
from app.services.runtime_policy import (
    BEAT_STARTUP_ONLY_KEYS,
    CONFIG_SPECS,
    InvalidRuntimePolicy,
    RuntimePolicy,
    ensure_callback_cidrs_within_deployment,
)


class InvalidAdminQuery(ValueError):
    """管理员查询或配置值不符合安全约束。"""


@dataclass(frozen=True, slots=True)
class AuditQuery:
    actor: str | None
    action: str | None
    object_type: str | None
    start: datetime | None
    end: datetime | None
    page: int
    page_size: int
    actor_account_id: int | None = None
    correlation_id: UUID | None = None
    object_id: str | None = None
    exclude_action: str | None = None


@dataclass(frozen=True, slots=True)
class AuditRecord:
    id: int
    actor: str
    role: str | None
    ip: str | None
    action: str
    object_type: str | None
    object_id: str | None
    before_val: dict[str, object] | None
    after_val: dict[str, object] | None
    created_at: datetime
    actor_subject_kind: str = "legacy_unknown"
    actor_account_id: int | None = None
    actor_identity_id: int | None = None
    actor_app_id: int | None = None
    correlation_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class ConfigRow:
    key: str
    value: str
    value_type: str
    description: str | None
    updated_by: str | None
    updated_at: datetime | None


@dataclass(frozen=True, slots=True)
class ConfigUpdate:
    key: str
    value: str | None
    expected_updated_at: datetime


@dataclass(frozen=True, slots=True)
class ConfigItem:
    key: str
    value: str | None
    value_type: str
    description: str | None
    group: str
    sensitive: bool
    configured: bool
    beat_restart_required: bool
    updated_by: str | None
    updated_at: datetime | None
    default: str
    min_value: int | None
    max_value: int | None


class AdminRepository(Protocol):
    async def list_configs(self) -> tuple[ConfigRow, ...]: ...

    async def update_configs(
        self,
        updates: tuple[ConfigUpdate, ...],
        *,
        authorization: AdminAuthorization,
        principal: SecurityPrincipal,
        ip: str,
    ) -> tuple[ConfigRow, ...]: ...

    async def list_audits(
        self,
        query: AuditQuery,
    ) -> tuple[tuple[AuditRecord, ...], int]: ...

    async def list_audit_actions(self) -> tuple[str, ...]: ...

    async def load_auth_session_policy(self) -> AuthSessionPolicy: ...


SENSITIVE_CONFIG_KEYS = frozenset({"alert_wecom_webhook", "security_daily_resend_api_key"})
UI_ONLY_CONFIG_KEYS = frozenset(
    {
        "security_daily_enabled",
        "security_daily_config_version",
        "security_daily_config_publish_state",
        "security_daily_config_file_version",
        "security_daily_config_operation_id",
        "security_daily_recipient_count",
        "security_daily_recipient_set_digest",
        "security_daily_resend_configured",
        "security_daily_resend_api_key",
    }
)
BEAT_CONFIG_KEYS = BEAT_STARTUP_ONLY_KEYS


class AdminService:
    """对查询时间、配置类型和敏感配置回显实行 fail-closed。"""

    def __init__(
        self,
        repository: AdminRepository,
        *,
        allowed_smtp_hosts: set[str] | frozenset[str] | None = None,
        callback_egress_networks: tuple[IPv4Network | IPv6Network, ...] | None = None,
        session_policy_publisher: Callable[[AuthSessionPolicy], Awaitable[None]] | None = None,
    ) -> None:
        self.repository = repository
        if allowed_smtp_hosts is None or callback_egress_networks is None:
            from app.settings import get_settings

            settings = get_settings()
            if allowed_smtp_hosts is None:
                allowed_smtp_hosts = settings.alert_smtp_allowed_host_set
            if callback_egress_networks is None:
                callback_egress_networks = settings.callback_egress_networks
        self.allowed_smtp_hosts = frozenset(allowed_smtp_hosts)
        self.callback_egress_networks = tuple(callback_egress_networks)
        self.session_policy_publisher = session_policy_publisher

    @staticmethod
    def _item(row: ConfigRow) -> ConfigItem:
        sensitive = row.key in SENSITIVE_CONFIG_KEYS
        spec = CONFIG_SPECS.get(row.key)
        return ConfigItem(
            key=row.key,
            value=None if sensitive else row.value,
            value_type=row.value_type,
            description=row.description,
            group=spec.group if spec is not None else "发送策略",
            sensitive=sensitive,
            configured=bool(row.value),
            beat_restart_required=row.key in BEAT_CONFIG_KEYS,
            updated_by=row.updated_by,
            updated_at=row.updated_at,
            default=spec.default if spec is not None else "",
            min_value=(spec.minimum if spec is not None and spec.value_type == "int" else None),
            max_value=(spec.maximum if spec is not None and spec.value_type == "int" else None),
        )

    def _project_configs(
        self,
        rows: tuple[ConfigRow, ...] | list[ConfigRow],
    ) -> tuple[ConfigItem, ...]:
        """通用参数目录：排除安全日报专用键和内部键，敏感值仍只返回 configured。"""

        return tuple(
            self._item(row)
            for row in rows
            if row.key not in UI_ONLY_CONFIG_KEYS and not row.key.startswith("__")
        )

    async def list_configs(self) -> tuple[ConfigItem, ...]:
        return self._project_configs(await self.repository.list_configs())

    @staticmethod
    def _validate_value(row: ConfigRow, value: str) -> str:
        # 上下文绑定 AES-GCM 信封经 base64 后仍必须容纳于 sys_config.value。
        if row.key == "alert_wecom_webhook" and len(value.encode("utf-8")) > 320:
            raise InvalidAdminQuery("配置 alert_wecom_webhook 超过最大长度")
        if len(value) > 512:
            raise InvalidAdminQuery(f"配置 {row.key} 超过最大长度")
        if row.key not in SENSITIVE_CONFIG_KEYS and PHONE_IN_TEXT.search(value):
            raise InvalidAdminQuery(f"配置 {row.key} 不得包含手机号")
        if row.value_type == "int":
            try:
                number = int(value)
            except ValueError as error:
                raise InvalidAdminQuery(f"配置 {row.key} 必须为正整数") from error
            minimum = 0 if row.key == "reserved_realtime_qps" else 1
            if str(number) != value.strip() or number < minimum:
                raise InvalidAdminQuery(f"配置 {row.key} 必须为正整数")
            return str(number)
        if row.value_type == "bool":
            normalized = value.strip().lower()
            if normalized not in {"true", "false"}:
                raise InvalidAdminQuery(f"配置 {row.key} 必须为布尔值 true/false")
            return normalized
        if row.value_type == "json" and row.key == "auth_admission_policy":
            from app.core.auth.admission_policy import AdmissionLimits

            try:
                return AdmissionLimits.model_validate_json(value).model_dump_json()
            except ValueError:
                raise InvalidAdminQuery("登录准入策略格式或容量上界无效") from None
        if row.value_type != "str":
            raise InvalidAdminQuery(f"配置 {row.key} 类型不受支持")
        if row.key == "sensitive_hit_action" and value not in {"block", "audit"}:
            raise InvalidAdminQuery("敏感词策略只允许 block/audit")
        return value

    async def update_configs(
        self,
        updates: tuple[ConfigUpdate, ...],
        *,
        authorization: AdminAuthorization,
        principal: SecurityPrincipal,
        ip: str,
    ) -> tuple[ConfigItem, ...]:
        if not updates:
            raise InvalidAdminQuery("配置更新不能为空")
        keys = [item.key for item in updates]
        if len(keys) != len(set(keys)):
            raise InvalidAdminQuery("配置 key 重复")
        rows = await self.repository.list_configs()
        known = {row.key: row for row in rows}
        normalized: list[ConfigUpdate] = []
        for item in updates:
            row = known.get(item.key)
            if row is None:
                raise InvalidAdminQuery(f"未知配置: {item.key}")
            if item.key in UI_ONLY_CONFIG_KEYS:
                raise InvalidAdminQuery("安全日报 Resend Key 只能在安全日报配置页维护")
            if item.value is None:
                if item.key not in SENSITIVE_CONFIG_KEYS:
                    raise InvalidAdminQuery(f"配置 {item.key} 缺少值")
                normalized.append(item)
                continue
            normalized.append(
                ConfigUpdate(
                    item.key,
                    self._validate_value(row, item.value),
                    item.expected_updated_at,
                )
            )
        effective = {row.key: row.value for row in rows}
        effective.update({item.key: item.value for item in normalized if item.value is not None})
        if not any(
            item.key == "alert_wecom_webhook" and item.value is not None for item in normalized
        ):
            # 既有 Webhook 为密文；未替换时不解封，也不当作明文 URL 重验。
            effective["alert_wecom_webhook"] = ""
        try:
            RuntimePolicy.from_mapping(effective)
            ensure_callback_cidrs_within_deployment(
                effective["callback_allow_cidrs"],
                self.callback_egress_networks,
            )
            validate_alert_destinations(effective, self.allowed_smtp_hosts)
        except InvalidRuntimePolicy as error:
            raise InvalidAdminQuery(str(error)) from error
        except ValueError as error:
            raise InvalidAdminQuery(str(error)) from error
        changed = await self.repository.update_configs(
            tuple(normalized),
            authorization=authorization,
            principal=principal,
            ip=ip,
        )
        if self.session_policy_publisher is not None and any(
            item.key == "ad_session_max_age_minutes" for item in normalized
        ):
            policy = await self.repository.load_auth_session_policy()
            with suppress(SessionStateUnavailable):
                # PostgreSQL 权威行已提交；API 对账会在 Redis 恢复后补齐。
                await self.session_policy_publisher(policy)
        return self._project_configs(changed)

    async def list_audits(
        self,
        query: AuditQuery,
    ) -> tuple[tuple[AuditRecord, ...], int]:
        for moment in (query.start, query.end):
            if moment is not None and (moment.tzinfo is None or moment.utcoffset() is None):
                raise InvalidAdminQuery("审计时间必须包含时区")
        if query.start is not None and query.end is not None and query.start > query.end:
            raise InvalidAdminQuery("审计开始时间不得晚于结束时间")
        if query.actor_account_id is not None and query.actor_account_id < 1:
            raise InvalidAdminQuery("actor_account_id 必须为正整数")
        for label, value, limit in (
            ("actor", query.actor, 64),
            ("action", query.action, 48),
            ("object_type", query.object_type, 32),
            ("object_id", query.object_id, 64),
            ("exclude_action", query.exclude_action, 48),
        ):
            if value is not None and len(value) > limit:
                raise InvalidAdminQuery(f"{label} 过滤值过长")
        try:
            ensure_page_offset(query.page, query.page_size)
        except ValueError as error:
            raise InvalidAdminQuery("page or size is out of bounds") from error
        return await self.repository.list_audits(query)

    async def list_audit_actions(self) -> tuple[str, ...]:
        """返回审计动作清单供前端下拉，避免管理员手输未知动作。"""

        return await self.repository.list_audit_actions()


def _config_revision(value: object) -> str:
    """配置 CAS 版本使用读取时的带时区时间，不能猜测或省略。"""
    try:
        return canonical_app_revision(value)
    except (TypeError, ValueError):
        raise InvalidAdminQuery("配置版本必须为带时区时间") from None


def canonical_config_intent_items(items: object) -> list[dict[str, str]]:
    """授权白名单按键排序；敏感项只记录动作，不接收凭据摘要。"""
    if not isinstance(items, list) or not 1 <= len(items) <= 50:
        raise InvalidAdminQuery("配置更新数量无效")
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            raise InvalidAdminQuery("配置授权参数无效")
        key = item["key"]
        if key not in CONFIG_SPECS or key in UI_ONLY_CONFIG_KEYS or key in seen:
            raise InvalidAdminQuery("配置授权键无效或重复")
        seen.add(key)
        sensitive = key in SENSITIVE_CONFIG_KEYS
        field = "secret_action" if sensitive else "value"
        if set(item) != {"key", field, "expected_updated_at"}:
            raise InvalidAdminQuery("配置授权字段无效")
        value = item[field]
        if not isinstance(value, str):
            raise InvalidAdminQuery("配置授权值无效")
        if sensitive:
            if value not in {"keep", "replace", "clear"}:
                raise InvalidAdminQuery("配置凭据操作无效")
        else:
            value = AdminService._validate_value(
                ConfigRow(key, "", CONFIG_SPECS[key].value_type, None, None, None),
                value,
            )
        result.append(
            {
                "key": key,
                field: value,
                "expected_updated_at": _config_revision(item["expected_updated_at"]),
            }
        )
    return sorted(result, key=lambda item: item["key"])


def normalize_config_updates(updates: tuple[ConfigUpdate, ...]) -> tuple[ConfigUpdate, ...]:
    """服务与仓储使用同一静态注册表校验，实际存储值即授权规范值。"""
    normalized = []
    for item in updates:
        if item.key not in CONFIG_SPECS or item.key in UI_ONLY_CONFIG_KEYS:
            raise InvalidAdminQuery("配置键无效")
        value = item.value
        if value is None:
            if item.key not in SENSITIVE_CONFIG_KEYS:
                raise InvalidAdminQuery("非敏感配置必须提供值")
        elif not isinstance(value, str):
            raise InvalidAdminQuery("配置值必须为字符串")
        else:
            value = AdminService._validate_value(
                ConfigRow(item.key, "", CONFIG_SPECS[item.key].value_type, None, None, None),
                value,
            )
        normalized.append(
            ConfigUpdate(
                item.key, value, datetime.fromisoformat(_config_revision(item.expected_updated_at))
            )
        )
    return tuple(normalized)


def config_write_parameters(updates: tuple[ConfigUpdate, ...]) -> dict[str, list[dict[str, str]]]:
    """由实际变更重新构造非凭据授权参数。"""
    items = []
    for item in normalize_config_updates(updates):
        entry: dict[str, object] = {
            "key": item.key,
            "expected_updated_at": item.expected_updated_at,
        }
        if item.key in SENSITIVE_CONFIG_KEYS:
            entry["secret_action"] = (
                "keep" if item.value is None else "replace" if item.value else "clear"
            )
        else:
            entry["value"] = item.value
        items.append(entry)
    return {"items": canonical_config_intent_items(items)}
