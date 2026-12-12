"""应用配置、API Key/回调密钥轮换与 callback SSRF 防护。"""

from __future__ import annotations

import builtins
import ipaddress
import logging
import secrets
import socket
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import NotRequired, Protocol, TypedDict, Unpack
from urllib.parse import urlsplit

from pydantic import SecretStr

from app.core.apikey import MIN_KEY_LENGTH, issue_api_key_record
from app.core.auth.admin_authorization import AdminAuthorization
from app.core.bounded_executor import ExecutorBackpressure, run_bounded
from app.services.catalog_source import SOURCE_NOTE
from app.services.crypto import CryptoService, EncryptionContext
from app.services.runtime_policy import (
    InvalidRuntimePolicy,
    ensure_callback_cidrs_within_deployment,
    parse_private_callback_cidrs,
)

VALID_CATEGORIES = frozenset({"verify", "notice", "market"})
DEFAULT_CATEGORIES = frozenset({"notice"})
FREQ_OVERRIDE_KEYS = frozenset({"verify_per_minute", "verify_per_day", "market_per_day"})
MAX_ALLOWED_IPS = 50
MAX_EXEMPTION_DAYS = 90
LOGGER = logging.getLogger(__name__)


class InvalidAppConfig(ValueError):
    """应用字段或 callback 地址不安全，对应 INVALID_PARAM/400。"""


class AppNotFound(RuntimeError):
    """目标应用不存在。"""


class AppNameConflict(RuntimeError):
    """应用名称唯一约束冲突。"""


class CallbackValidationUnavailable(RuntimeError):
    """DNS/同步校验执行预算暂时不可用。"""


@dataclass(frozen=True, slots=True)
class AppCreate:
    name: str
    dept: str
    allowed_categories: frozenset[str] = DEFAULT_CATEGORIES
    default_sign: str | None = None
    daily_quota: int = 0
    rate_limit_per_min: int = 60
    recipient_limit_per_min: int = 10_000
    segment_limit_per_min: int = 10_000
    max_in_flight_chunks: int = 200
    allow_market_api_bulk: bool = False
    blacklist_check: bool = True
    freq_override: Mapping[str, int] | None = None
    allowed_ips: tuple[str, ...] = ()
    ip_allowlist_exempt_until: datetime | None = None
    unlimited_quota_exempt_until: datetime | None = None
    admission_exempt_note: str | None = None
    callback_url: str | None = None
    callback_report_enabled: bool = False


@dataclass(frozen=True, slots=True)
class AppUpdate:
    dept: str
    allowed_categories: frozenset[str] = DEFAULT_CATEGORIES
    default_sign: str | None = None
    daily_quota: int = 0
    rate_limit_per_min: int = 60
    recipient_limit_per_min: int = 10_000
    segment_limit_per_min: int = 10_000
    max_in_flight_chunks: int = 200
    allow_market_api_bulk: bool = False
    blacklist_check: bool = True
    freq_override: Mapping[str, int] | None = None
    allowed_ips: tuple[str, ...] = ()
    ip_allowlist_exempt_until: datetime | None = None
    unlimited_quota_exempt_until: datetime | None = None
    admission_exempt_note: str | None = None
    callback_url: str | None = None
    callback_report_enabled: bool = False
    status: int = 1


# 应用查询行：SQL 列投影（不含哈希/密文），对外形状由 API 层 AppResponse 校验。
type AppRow = dict[str, object]


class AppConfigValues(TypedDict):
    """create/update 共同写入的应用配置列（已校验、规范化）。"""

    dept: str
    allowed_categories: str
    default_sign: str | None
    daily_quota: int
    rate_limit_per_min: int
    recipient_limit_per_min: int
    segment_limit_per_min: int
    max_in_flight_chunks: int
    allow_market_api_bulk: bool
    blacklist_check: bool
    ip_allowlist_exempt_until: datetime | None
    unlimited_quota_exempt_until: datetime | None
    admission_exempt_note: str | None
    freq_override: dict[str, int] | None
    allowed_ips: tuple[str, ...]
    callback_url: str | None
    callback_report_enabled: bool


class AppKeyValues(TypedDict):
    """API Key 摘要列；缺省版本/算法时仓储按历史摘要规则回填。"""

    api_key_hash: str
    api_key_prefix: str
    api_key_hash_version: NotRequired[int | None]
    api_key_hash_algorithm: NotRequired[str]


class AppCreateValues(AppConfigValues, AppKeyValues):
    name: str
    callback_secret_enc: bytes | None
    import_first_key: NotRequired[bool]


class AppUpdateValues(AppConfigValues):
    status: int


class AppKeyRotation(AppKeyValues):
    old_key_expires_at: datetime


class CreatedApp(TypedDict):
    """创建响应；明文 Key/secret 只存在于本次响应内存。"""

    id: int
    api_key: str
    callback_secret: str | None


class RotatedKey(TypedDict):
    api_key: str
    old_key_expires_at: datetime


class AppRepository(Protocol):
    async def list(self) -> builtins.list[AppRow]: ...

    async def get(self, app_id: int) -> AppRow | None: ...

    async def create(
        self,
        *,
        authorization: AdminAuthorization,
        actor: str,
        ip: str,
        **values: Unpack[AppCreateValues],
    ) -> int: ...

    async def update(
        self,
        app_id: int,
        *,
        authorization: AdminAuthorization,
        expected_updated_at: datetime,
        actor: str,
        ip: str,
        **values: Unpack[AppUpdateValues],
    ) -> AppRow: ...

    async def disable(
        self,
        app_id: int,
        actor: str,
        ip: str,
        *,
        authorization: AdminAuthorization,
        expected_updated_at: datetime,
    ) -> None: ...

    async def rotate_key(
        self,
        app_id: int,
        *,
        authorization: AdminAuthorization,
        expected_updated_at: datetime,
        actor: str,
        ip: str,
        **values: Unpack[AppKeyRotation],
    ) -> None: ...

    async def revoke_old_key(
        self,
        app_id: int,
        actor: str,
        ip: str,
        *,
        authorization: AdminAuthorization,
        expected_updated_at: datetime,
    ) -> None: ...

    async def rotate_callback_secret(
        self,
        app_id: int,
        *,
        authorization: AdminAuthorization,
        expected_updated_at: datetime,
        actor: str,
        ip: str,
        callback_secret_enc: bytes,
    ) -> None: ...


def utc_now() -> datetime:
    return datetime.now(UTC)


def generate_random_token() -> str:
    """生成至少 256 bit 随机性的一次性令牌。"""

    return secrets.token_urlsafe(32)


def _resolve_addresses(hostname: str) -> list[str]:
    records = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    return sorted({str(record[4][0]) for record in records})


@dataclass(frozen=True, slots=True)
class ApprovedCallbackTarget:
    url: str
    hostname: str
    addresses: tuple[str, ...]


class CallbackUrlValidator:
    """保存与出站前复用的 callback URL/DNS/CIDR 校验器。"""

    def __init__(
        self,
        allow_cidrs: str | Sequence[str],
        *,
        deployment_allow_cidrs: Sequence[ipaddress.IPv4Network | ipaddress.IPv6Network]
        | None = None,
        deployment_allow_ports: Collection[int] = (80, 443),
        resolver: Callable[[str], Sequence[str]] = _resolve_addresses,
        allow_http: bool = False,
    ) -> None:
        raw_cidrs = allow_cidrs.split(",") if isinstance(allow_cidrs, str) else allow_cidrs
        try:
            requested = ",".join(raw_cidrs)
            if deployment_allow_cidrs is None:
                self.networks = parse_private_callback_cidrs(requested)
            else:
                self.networks = ensure_callback_cidrs_within_deployment(
                    requested,
                    tuple(deployment_allow_cidrs),
                )
        except InvalidRuntimePolicy as exc:
            raise InvalidAppConfig(str(exc)) from exc
        self.allowed_ports = frozenset(deployment_allow_ports)
        if not self.allowed_ports or any(port < 1 or port > 65535 for port in self.allowed_ports):
            raise InvalidAppConfig("callback 部署端口边界无效")
        self.resolver = resolver
        self.allow_http = allow_http

    async def validate_for_save(self, url: str) -> str:
        return await self._run(self._validate, url)

    async def validate_for_outbound(self, url: str) -> ApprovedCallbackTarget:
        """出站前必须重新解析 DNS，防止保存后的 DNS rebinding。"""

        validated, hostname, addresses = await self._run(self._validated_parts, url)
        return ApprovedCallbackTarget(validated, hostname, addresses)

    @staticmethod
    async def _run[T](function: Callable[[str], T], url: str) -> T:
        try:
            return await run_bounded(function, url, timeout_s=2)
        except ExecutorBackpressure as error:
            raise CallbackValidationUnavailable("callback DNS 校验繁忙") from error
        except TimeoutError as error:
            raise CallbackValidationUnavailable("callback DNS 校验超时") from error

    def _validate(self, url: str) -> str:
        validated, _hostname, _addresses = self._validated_parts(url)
        return validated

    def _validated_parts(self, url: str) -> tuple[str, str, tuple[str, ...]]:
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError as exc:
            raise InvalidAppConfig("callback URL 格式无效") from exc
        allowed_schemes = {"https", "http"} if self.allow_http else {"https"}
        if parsed.scheme not in allowed_schemes or not parsed.hostname:
            raise InvalidAppConfig(
                "生产 callback URL 仅允许 HTTPS"
                if not self.allow_http
                else "callback URL 仅允许 http/https"
            )
        if parsed.username or parsed.password or parsed.fragment:
            raise InvalidAppConfig("callback URL 禁止凭据或 fragment")
        if port is not None and not 1 <= port <= 65535:
            raise InvalidAppConfig("callback URL 端口无效")
        effective_port = port or (443 if parsed.scheme == "https" else 80)
        if effective_port not in self.allowed_ports:
            raise InvalidAppConfig("callback URL 端口超出部署允许范围")
        if not self.networks:
            raise InvalidAppConfig("callback 出站未启用")
        try:
            addresses = self.resolver(parsed.hostname)
        except OSError as exc:
            raise InvalidAppConfig("callback URL DNS 解析失败") from exc
        if not addresses:
            raise InvalidAppConfig("callback URL DNS 无可用地址")
        for raw_address in addresses:
            try:
                address = ipaddress.ip_address(raw_address)
            except ValueError as exc:
                raise InvalidAppConfig("callback URL DNS 返回无效地址") from exc
            if not any(address in network for network in self.networks):
                raise InvalidAppConfig("callback URL 不在允许的内网 CIDR")
        return url, parsed.hostname, tuple(addresses)


class AppManagementService:
    """保证明文密钥只存在于当前响应内存中，持久层只接收哈希或密文。"""

    def __init__(
        self,
        repository: AppRepository,
        crypto: CryptoService,
        callback_validator: CallbackUrlValidator,
        *,
        token_factory: Callable[[], str] = generate_random_token,
        clock: Callable[[], datetime] = utc_now,
        key_grace: timedelta = timedelta(hours=72),
    ) -> None:
        self.repository = repository
        self.crypto = crypto
        self.callback_validator = callback_validator
        self.token_factory = token_factory
        self.clock = clock
        self.key_grace = key_grace

    def _validate(self, config: AppCreate | AppUpdate, *, catalog_source: bool = False) -> None:
        if isinstance(config, AppCreate) and (not config.name or len(config.name) > 64):
            raise InvalidAppConfig("应用名称长度无效")
        if config.default_sign is not None and len(config.default_sign) > 32:
            raise InvalidAppConfig("默认签名最长 32 字")
        if config.callback_url is not None and len(config.callback_url) > 256:
            raise InvalidAppConfig("回调 URL 最长 256 字")
        if not config.dept or len(config.dept) > 128:
            raise InvalidAppConfig("部门长度无效")
        if not config.allowed_categories or not config.allowed_categories.issubset(
            VALID_CATEGORIES
        ):
            raise InvalidAppConfig("allowed_categories 无效")
        if (
            not 0 <= config.daily_quota <= 100_000_000
            or not 1 <= config.rate_limit_per_min <= 60_000
            or not 1 <= config.recipient_limit_per_min <= 100_000_000
            or not 1 <= config.segment_limit_per_min <= 100_000_000
            or not 1 <= config.max_in_flight_chunks <= 100_000
        ):
            raise InvalidAppConfig("配额或限流参数无效")
        if config.admission_exempt_note is not None and len(config.admission_exempt_note) > 200:
            raise InvalidAppConfig("豁免原因最长 200 字")
        self._validate_production_admission(config, catalog_source=catalog_source)
        if config.freq_override is not None and (
            not set(config.freq_override).issubset(FREQ_OVERRIDE_KEYS)
            or any(
                not isinstance(value, int) or isinstance(value, bool) or value < 1
                for value in config.freq_override.values()
            )
            or config.freq_override.get("verify_per_minute", 1) > 100
            or config.freq_override.get("verify_per_day", 1) > 10_000
            or config.freq_override.get("market_per_day", 1) > 1_000
        ):
            raise InvalidAppConfig("freq_override 无效")
        if config.callback_report_enabled and not config.callback_url:
            raise InvalidAppConfig("启用明细回调前必须配置 callback_url")
        if isinstance(config, AppUpdate) and config.status not in {0, 1}:
            raise InvalidAppConfig("应用状态无效")

    def _validate_production_admission(
        self, config: AppCreate | AppUpdate, *, catalog_source: bool = False,
    ) -> None:
        """生产保存必须显式配额/来源网段，豁免须未过期且可审计。"""

        from app.settings import get_settings

        if get_settings().environment != "production":
            return
        now = self.clock()
        note = (config.admission_exempt_note or "").strip()
        if config.daily_quota == 0:
            until = config.unlimited_quota_exempt_until
            if until is None or until.tzinfo is None or until <= now:
                raise InvalidAppConfig("生产应用必须设置非零日配额，或填写未过期豁免")
            if until > now + timedelta(days=MAX_EXEMPTION_DAYS):
                raise InvalidAppConfig("无限配额豁免最长 90 天")
            if not note:
                raise InvalidAppConfig("无限配额豁免必须填写原因")
        if not config.allowed_ips:
            until = config.ip_allowlist_exempt_until
            if catalog_source and until is None and note and config.daily_quota > 0:
                return
            if until is None or until.tzinfo is None or until <= now:
                raise InvalidAppConfig("生产应用必须配置来源 IP 白名单，或填写未过期豁免")
            if until > now + timedelta(days=MAX_EXEMPTION_DAYS):
                raise InvalidAppConfig("空白名单豁免最长 90 天")
            if not note:
                raise InvalidAppConfig("空白名单豁免必须填写原因")

    @staticmethod
    def _key_values(plaintext: str) -> AppKeyValues:
        if len(plaintext) < 16:
            raise InvalidAppConfig("生成的密钥长度不足")
        issued = issue_api_key_record(plaintext)
        return {
            "api_key_hash": issued.digest,
            "api_key_prefix": plaintext[:8],
            "api_key_hash_version": issued.pepper_version,
            "api_key_hash_algorithm": issued.algorithm,
        }

    @staticmethod
    def _normalize_allowed_ips(entries: Sequence[str]) -> tuple[str, ...]:
        """校验并规范化来源 IP/CIDR 白名单：单 IP 归一化为 /32 或 /128，排序去重。"""

        if len(entries) > MAX_ALLOWED_IPS:
            raise InvalidAppConfig(f"IP 白名单最多 {MAX_ALLOWED_IPS} 条")
        normalized: set[str] = set()
        for raw in entries:
            if not isinstance(raw, str) or not raw.strip() or len(raw) > 64:
                raise InvalidAppConfig("IP 白名单条目必须为合法 IP 或 CIDR")
            try:
                network = ipaddress.ip_network(raw.strip(), strict=False)
            except ValueError as exc:
                raise InvalidAppConfig("IP 白名单条目必须为合法 IP 或 CIDR") from exc
            normalized.add(str(network))
        return tuple(sorted(normalized))

    @staticmethod
    def _callback_secret_context(app_name: str) -> EncryptionContext:
        """应用名创建后不可变，可作为 callback secret 的稳定对象标识。"""

        return EncryptionContext(
            domain="callback-secret",
            table="app",
            column="callback_secret_enc",
            object_id=app_name,
        )

    async def _config_values(
        self,
        config: AppCreate | AppUpdate,
        *,
        catalog_source: bool = False,
    ) -> AppConfigValues:
        self._validate(config, catalog_source=catalog_source)
        callback_url = (
            await self.callback_validator.validate_for_save(config.callback_url)
            if config.callback_url
            else None
        )
        values: AppConfigValues = {
            "dept": config.dept,
            "allowed_categories": ",".join(sorted(config.allowed_categories)),
            "default_sign": config.default_sign,
            "daily_quota": config.daily_quota,
            "rate_limit_per_min": config.rate_limit_per_min,
            "recipient_limit_per_min": config.recipient_limit_per_min,
            "segment_limit_per_min": config.segment_limit_per_min,
            "max_in_flight_chunks": config.max_in_flight_chunks,
            "allow_market_api_bulk": config.allow_market_api_bulk,
            "blacklist_check": config.blacklist_check,
            "ip_allowlist_exempt_until": config.ip_allowlist_exempt_until,
            "unlimited_quota_exempt_until": config.unlimited_quota_exempt_until,
            "admission_exempt_note": (
                (config.admission_exempt_note.strip() or None)
                if config.admission_exempt_note
                else None
            ),
            "freq_override": dict(config.freq_override) if config.freq_override else None,
            "allowed_ips": self._normalize_allowed_ips(config.allowed_ips),
            "callback_url": callback_url,
            "callback_report_enabled": config.callback_report_enabled,
        }
        if not values["allowed_ips"]:
            LOGGER.warning(
                "app ip allowlist is empty; source authorization required in production",
                extra={"app_name": getattr(config, "name", None)},
            )
        return values

    async def list(self) -> builtins.list[AppRow]:
        return await self.repository.list()

    async def get(self, app_id: int) -> AppRow:
        app = await self.repository.get(app_id)
        if app is None:
            raise AppNotFound("应用不存在")
        return app

    async def create(
        self, config: AppCreate, *, actor: str, ip: str, authorization: AdminAuthorization,
        existing_key: SecretStr | None = None,
    ) -> CreatedApp:
        # 原 Key 首次登记可先写入空名单。认证仍拒绝，直至同一应用完成验签、导入和审计。
        config_values = await self._config_values(
            config,
            catalog_source=existing_key is not None and config.admission_exempt_note == SOURCE_NOTE,
        )
        issued_token = (
            self.token_factory() if existing_key is None else existing_key.get_secret_value()
        )
        if existing_key is not None and (
            not MIN_KEY_LENGTH <= len(issued_token) <= 8192
            or not issued_token.isascii()
            or not all("!" <= char <= "~" for char in issued_token)
        ):
            raise InvalidAppConfig("原 API Key 格式无效")
        key_values = self._key_values(issued_token)
        if existing_key is not None and key_values.get("api_key_hash_algorithm") != "api_pepper":
            raise InvalidAppConfig("导入原 Key 需要配置专用 API Key pepper")
        callback_secret: str | None = None
        callback_secret_enc: bytes | None = None
        if config.callback_url:
            callback_secret = self.token_factory()
            callback_secret_enc = self.crypto.encrypt_bound_packed_text(
                callback_secret,
                self._callback_secret_context(config.name),
            )
        values: AppCreateValues = {
            **config_values,
            "name": config.name,
            **key_values,
            "callback_secret_enc": callback_secret_enc,
            "import_first_key": existing_key is not None,
        }
        app_id = await self.repository.create(
            **values, actor=actor, ip=ip, authorization=authorization
        )
        return {"id": app_id, "api_key": issued_token, "callback_secret": callback_secret}

    async def update(
        self,
        app_id: int,
        config: AppUpdate,
        *,
        actor: str,
        ip: str,
        authorization: AdminAuthorization,
        expected_updated_at: datetime,
    ) -> AppRow:
        retain_source = False
        if not config.allowed_ips and config.ip_allowlist_exempt_until is None and (
            config.admission_exempt_note and config.daily_quota > 0
        ):
            current_app = await self.get(app_id)
            retain_source = current_app.get("catalog_unrestricted_source") is True
        config_values = await self._config_values(config, catalog_source=retain_source)
        values: AppUpdateValues = {**config_values, "status": config.status}
        if config.callback_url:
            current = await self.repository.get(app_id)
            if current is None:
                raise AppNotFound("应用不存在")
            if not current.get("callback_secret_configured"):
                raise InvalidAppConfig("请先轮换 callback secret 再配置 callback URL")
        return await self.repository.update(
            app_id,
            **values,
            actor=actor,
            ip=ip,
            authorization=authorization,
            expected_updated_at=expected_updated_at,
        )

    async def disable(
        self,
        app_id: int,
        *,
        actor: str,
        ip: str,
        authorization: AdminAuthorization,
        expected_updated_at: datetime,
    ) -> None:
        await self.repository.disable(
            app_id,
            actor,
            ip,
            authorization=authorization,
            expected_updated_at=expected_updated_at,
        )

    async def rotate_key(
        self,
        app_id: int,
        *,
        actor: str,
        ip: str,
        authorization: AdminAuthorization,
        expected_updated_at: datetime,
    ) -> RotatedKey:
        issued_token = self.token_factory()
        expires_at = self.clock() + self.key_grace
        await self.repository.rotate_key(
            app_id,
            **self._key_values(issued_token),
            old_key_expires_at=expires_at,
            actor=actor,
            ip=ip,
            authorization=authorization,
            expected_updated_at=expected_updated_at,
        )
        return {"api_key": issued_token, "old_key_expires_at": expires_at}

    async def revoke_old_key(
        self,
        app_id: int,
        *,
        actor: str,
        ip: str,
        authorization: AdminAuthorization,
        expected_updated_at: datetime,
    ) -> None:
        await self.repository.revoke_old_key(
            app_id,
            actor,
            ip,
            authorization=authorization,
            expected_updated_at=expected_updated_at,
        )

    async def rotate_callback_secret(
        self,
        app_id: int,
        *,
        actor: str,
        ip: str,
        authorization: AdminAuthorization,
        expected_updated_at: datetime,
    ) -> dict[str, str]:
        callback_secret = self.token_factory()
        current = await self.repository.get(app_id)
        if current is None:
            raise AppNotFound("应用不存在")
        await self.repository.rotate_callback_secret(
            app_id,
            callback_secret_enc=self.crypto.encrypt_bound_packed_text(
                callback_secret,
                self._callback_secret_context(str(current["name"])),
            ),
            actor=actor,
            ip=ip,
            authorization=authorization,
            expected_updated_at=expected_updated_at,
        )
        return {"callback_secret": callback_secret}
