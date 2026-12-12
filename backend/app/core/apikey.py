"""应用 API Key 候选查询、双 Key 宽限校验与请求上下文注入。"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Annotated, Protocol, TypedDict, cast

from fastapi import Depends, Security
from fastapi.security import APIKeyHeader
from sqlalchemy import RowMapping, text
from starlette.requests import Request

from app.core.auth.accounts import ApplicationPrincipal
from app.core.auth.principal_context import bind_audit_principal
from app.core.client_ip import trusted_client_ip
from app.core.errors import ApiError
from app.core.sql_repository import SqlRepositoryBase
from app.services.catalog_source import SOURCE_ACCESS_SQL
from app.services.crypto import ParsedKeyring, parse_secret_keyring
from app.settings import Settings, get_settings

PREFIX_LENGTH = 8
MIN_KEY_LENGTH = 16
MAX_ALLOWED_IPS = 50
VALID_CATEGORIES = frozenset({"verify", "notice", "market"})
LOGGER = logging.getLogger(__name__)


class UnknownPepperVersionError(RuntimeError):
    """记录绑定的 pepper 版本不在当前独立 keyring 中；必须失败关闭。"""

    def __init__(self, version: int) -> None:
        self.version = version
        super().__init__("api key pepper version is unavailable")


class UnknownDigestAlgorithmError(RuntimeError):
    """摘要算法未知或所需历史 pepper 缺失；必须失败关闭。"""

    def __init__(self) -> None:
        super().__init__("api key digest algorithm is unavailable")


API_KEY_ALGORITHMS = frozenset({"legacy_sha256", "api_pepper"})


@dataclass(frozen=True, slots=True)
class IssuedApiKeyDigest:
    digest: str
    algorithm: str
    pepper_version: int | None


def _legacy_key_digest(key: str) -> str:
    # API Key 是高熵随机令牌，不是口令；SHA-256 仅作等长摘要比对。
    return hashlib.sha256(key.encode("utf-8")).hexdigest()  # codeql[py/weak-sensitive-data-hashing]


def load_api_key_pepper_keyring(settings: Settings | None = None) -> ParsedKeyring | None:
    """读取独立 API Key pepper keyring；缺文件时由调用方决定是否回退。"""

    try:
        raw = (settings or get_settings()).credential("api_key_pepper_key")
    except (OSError, RuntimeError, ValueError, KeyError, AttributeError):
        return None
    if not raw:
        return None
    return parse_secret_keyring(raw, label="API Key pepper")


def require_api_key_pepper_keyring(settings: Settings | None = None) -> ParsedKeyring:
    """就绪检查必须能解析独立 pepper；不得回退到 data_hmac_key。"""

    ring = load_api_key_pepper_keyring(settings)
    if ring is None:
        raise RuntimeError("api key pepper keyring is unavailable")
    return ring


def parse_unclassified_algorithms(raw: str | None) -> tuple[str, ...]:
    """解析部署清单中的未分类候选算法；空清单表示不得验证未分类行。"""

    algorithms: list[str] = []
    for item in (raw or "").split(","):
        name = item.strip()
        if not name:
            continue
        if name not in API_KEY_ALGORITHMS or name == "api_pepper":
            raise UnknownDigestAlgorithmError()
        if name not in algorithms:
            algorithms.append(name)
    return tuple(algorithms)


def issue_api_key_record(
    key: str, *, settings: Settings | None = None
) -> IssuedApiKeyDigest:
    """新摘要必须绑定独立 pepper；生产缺 pepper 失败关闭。"""

    selected = settings or get_settings()
    ring = load_api_key_pepper_keyring(selected)
    if ring is None:
        if selected.is_production:
            raise RuntimeError("api key pepper keyring is unavailable")
        return IssuedApiKeyDigest(_legacy_key_digest(key), "legacy_sha256", None)
    return IssuedApiKeyDigest(
        _peppered_digest(key, ring.keys[ring.active_version]),
        "api_pepper",
        ring.active_version,
    )


def _peppered_digest(key: str, pepper: bytes) -> str:
    # HMAC-SHA256(pepper, key) 用于高熵 API Key，不是口令 KDF。
    return hmac.new(  # codeql[py/weak-sensitive-data-hashing]
        pepper, key.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _algorithm_digest(
    key: str,
    algorithm: str,
    version: int | None,
    *,
    settings: Settings | None = None,
) -> str:
    if algorithm == "legacy_sha256":
        return _legacy_key_digest(key)
    if algorithm == "api_pepper":
        if version is None:
            raise UnknownDigestAlgorithmError()
        try:
            ring = load_api_key_pepper_keyring(settings)
        except ValueError as exc:
            raise UnknownPepperVersionError(version) from exc
        if ring is None or version not in ring.keys:
            raise UnknownPepperVersionError(version)
        return _peppered_digest(key, ring.keys[version])
    raise UnknownDigestAlgorithmError()


def _digest_matches(
    key: str,
    stored: str,
    version: int | None = None,
    *,
    algorithm: str | None = None,
    unclassified_candidates: tuple[str, ...] = (),
    settings: Settings | None = None,
) -> bool:
    if not stored:
        return False
    try:
        if algorithm:
            expected = _algorithm_digest(
                key, algorithm, version, settings=settings
            )
            return hmac.compare_digest(expected, stored)
        if not unclassified_candidates:
            return False
        for candidate in unclassified_candidates:
            try:
                expected = _algorithm_digest(
                    key, candidate, None, settings=settings
                )
            except (UnknownDigestAlgorithmError, UnknownPepperVersionError):
                continue
            if hmac.compare_digest(expected, stored):
                return True
        return False
    except ValueError:
        return False


api_key_scheme = APIKeyHeader(
    name="X-Api-Key",
    scheme_name="ApiKeyAuth",
    auto_error=False,
)


class InvalidApiKey(RuntimeError):
    """统一无效 Key 错误，不泄露应用或轮换状态。"""


@dataclass(frozen=True, slots=True)
class ApiKeyCandidate:
    app_id: int
    name: str
    dept: str
    allowed_categories: str
    current_hash: str
    previous_hash: str | None
    previous_expires_at: datetime | None
    current_hash_version: int | None = None
    previous_hash_version: int | None = None
    current_hash_algorithm: str | None = None
    previous_hash_algorithm: str | None = None
    default_sign: str | None = None
    daily_quota: int = 0
    blacklist_check: bool = True
    freq_override: dict[str, int] | None = None
    rate_limit_per_min: int = 60
    allowed_ips: tuple[str, ...] = ()
    recipient_limit_per_min: int = 10_000
    segment_limit_per_min: int = 10_000
    max_in_flight_chunks: int = 200
    allow_market_api_bulk: bool = False
    ip_allowlist_exempt_until: datetime | None = None
    unlimited_quota_exempt_until: datetime | None = None
    catalog_unrestricted_source: bool = False


@dataclass(frozen=True, slots=True)
class ApiAppContext:
    app_id: int
    name: str
    dept: str
    allowed_categories: frozenset[str]
    default_sign: str | None = None
    daily_quota: int = 0
    blacklist_check: bool = True
    freq_override: dict[str, int] | None = None
    rate_limit_per_min: int = 60
    allowed_ips: tuple[str, ...] = ()
    recipient_limit_per_min: int = 10_000
    segment_limit_per_min: int = 10_000
    max_in_flight_chunks: int = 200
    allow_market_api_bulk: bool = False
    ip_allowlist_exempt_until: datetime | None = None
    unlimited_quota_exempt_until: datetime | None = None
    catalog_unrestricted_source: bool = False


class AppSendPolicy(TypedDict):
    """数据库应用发送策略行的已校验字段映射。"""

    app_id: int
    name: str
    dept: str
    allowed_categories: str
    default_sign: str | None
    daily_quota: int
    blacklist_check: bool
    freq_override: dict[str, int] | None
    rate_limit_per_min: int
    recipient_limit_per_min: int
    segment_limit_per_min: int
    max_in_flight_chunks: int
    allow_market_api_bulk: bool
    allowed_ips: tuple[str, ...]
    ip_allowlist_exempt_until: datetime | None
    unlimited_quota_exempt_until: datetime | None


# 仅发送策略列；内部重发不得复用包含 API Key 凭据的候选查询。
APP_SEND_POLICY_COLUMNS = """id, name, dept, allowed_categories, default_sign,
 daily_quota, blacklist_check, freq_override, rate_limit_per_min,
 recipient_limit_per_min, segment_limit_per_min, max_in_flight_chunks,
 allow_market_api_bulk, allowed_ips, ip_allowlist_exempt_until,
 unlimited_quota_exempt_until"""


def _policy_int(
    values: Mapping[str, object],
    key: str,
    minimum: int,
    maximum: int,
) -> int:
    value = values[key]
    if isinstance(value, bool) or not isinstance(value, int) or type(value) is not int:
        raise ValueError("invalid app send policy")
    if not minimum <= value <= maximum:
        raise ValueError("invalid app send policy")
    return value


def _policy_bool(values: Mapping[str, object], key: str) -> bool:
    value = values[key]
    if not isinstance(value, bool):
        raise ValueError("invalid app send policy")
    return value


def _policy_str(values: Mapping[str, object], key: str) -> str:
    value = values[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError("invalid app send policy")
    return value


def _optional_policy_datetime(values: Mapping[str, object], key: str) -> datetime | None:
    value = values[key]
    if value is None:
        return None
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("invalid app send policy")
    return value


def load_app_send_policy(row: RowMapping | Mapping[str, object]) -> AppSendPolicy:
    """严格映射数据库发送策略；遗漏字段与合法空值不得混淆。"""
    values = {key.strip(): row[key.strip()] for key in APP_SEND_POLICY_COLUMNS.split(",")}
    app_id = _policy_int(values, "id", 1, 2**63 - 1)
    daily_quota = _policy_int(values, "daily_quota", 0, 100_000_000)
    rate_limit_per_min = _policy_int(values, "rate_limit_per_min", 1, 60_000)
    recipient_limit_per_min = _policy_int(values, "recipient_limit_per_min", 1, 100_000_000)
    segment_limit_per_min = _policy_int(values, "segment_limit_per_min", 1, 100_000_000)
    max_in_flight_chunks = _policy_int(values, "max_in_flight_chunks", 1, 100_000)
    blacklist_check = _policy_bool(values, "blacklist_check")
    allow_market_api_bulk = _policy_bool(values, "allow_market_api_bulk")
    name = _policy_str(values, "name")
    dept = _policy_str(values, "dept")
    allowed_categories = _policy_str(values, "allowed_categories")
    categories = frozenset(item.strip() for item in allowed_categories.split(","))
    if not categories or not categories.issubset(VALID_CATEGORIES):
        raise ValueError("invalid app send policy")
    raw_override = values["freq_override"]
    freq_override: dict[str, int] | None = None
    if raw_override is not None:
        if not isinstance(raw_override, dict):
            raise ValueError("invalid app send policy")
        frequency_bounds = {
            "verify_per_minute": 100,
            "verify_per_day": 10_000,
            "market_per_day": 1_000,
        }
        parsed_override: dict[str, int] = {}
        for raw_key, raw_val in raw_override.items():
            if (
                not isinstance(raw_key, str)
                or raw_key not in frequency_bounds
                or isinstance(raw_val, bool)
                or not isinstance(raw_val, int)
                or type(raw_val) is not int
                or not 1 <= raw_val <= frequency_bounds[raw_key]
            ):
                raise ValueError("invalid app send policy")
            parsed_override[raw_key] = raw_val
        freq_override = parsed_override
    ip_allowlist_exempt_until = _optional_policy_datetime(values, "ip_allowlist_exempt_until")
    unlimited_quota_exempt_until = _optional_policy_datetime(
        values,
        "unlimited_quota_exempt_until",
    )
    default_sign = values["default_sign"]
    if default_sign is not None and not isinstance(default_sign, str):
        raise ValueError("invalid app send policy")
    raw_ips = values["allowed_ips"]
    allowed_ips: tuple[str, ...] = ()
    if raw_ips is not None:
        if not isinstance(raw_ips, (list, tuple)):
            raise ValueError("invalid app send policy")
        checked_ips: list[str] = []
        for ip in raw_ips:
            if not isinstance(ip, str):
                raise ValueError("invalid app send policy")
            checked_ips.append(ip)
        allowed_ips = tuple(checked_ips)
    return {
        "app_id": app_id,
        "name": name,
        "dept": dept,
        "allowed_categories": allowed_categories,
        "default_sign": default_sign,
        "daily_quota": daily_quota,
        "blacklist_check": blacklist_check,
        "freq_override": freq_override,
        "rate_limit_per_min": rate_limit_per_min,
        "recipient_limit_per_min": recipient_limit_per_min,
        "segment_limit_per_min": segment_limit_per_min,
        "max_in_flight_chunks": max_in_flight_chunks,
        "allow_market_api_bulk": allow_market_api_bulk,
        "allowed_ips": allowed_ips,
        "ip_allowlist_exempt_until": ip_allowlist_exempt_until,
        "unlimited_quota_exempt_until": unlimited_quota_exempt_until,
    }


def app_context_from_send_policy(policy: AppSendPolicy) -> ApiAppContext:
    """从已校验的发送策略字典构造应用上下文。"""
    categories = frozenset(item.strip() for item in policy["allowed_categories"].split(","))
    return ApiAppContext(
        app_id=policy["app_id"],
        name=policy["name"],
        dept=policy["dept"],
        allowed_categories=categories,
        default_sign=policy["default_sign"],
        daily_quota=policy["daily_quota"],
        blacklist_check=policy["blacklist_check"],
        freq_override=policy["freq_override"],
        rate_limit_per_min=policy["rate_limit_per_min"],
        allowed_ips=policy["allowed_ips"],
        recipient_limit_per_min=policy["recipient_limit_per_min"],
        segment_limit_per_min=policy["segment_limit_per_min"],
        max_in_flight_chunks=policy["max_in_flight_chunks"],
        allow_market_api_bulk=policy["allow_market_api_bulk"],
        ip_allowlist_exempt_until=policy["ip_allowlist_exempt_until"],
        unlimited_quota_exempt_until=policy["unlimited_quota_exempt_until"],
    )


class ApiKeyRepository(Protocol):
    async def find_candidates(self, prefix: str) -> list[ApiKeyCandidate]: ...

    async def unclassified_algorithms(self) -> tuple[str, ...]: ...

    async def migrate_digest(
        self,
        *,
        app_id: int,
        slot: str,
        old_digest: str,
        issued: IssuedApiKeyDigest,
    ) -> None: ...


class ApiKeyVerifier(Protocol):
    async def authenticate(self, key: str) -> ApiAppContext: ...


def utc_now() -> datetime:
    return datetime.now(UTC)


class SqlApiKeyRepository(SqlRepositoryBase):
    """仅按非敏感前缀缩小候选，哈希比较始终留在应用层。"""

    _db_role = "auth"

    async def find_candidates(self, prefix: str) -> list[ApiKeyCandidate]:
        async with self._engine().connect() as connection:
            result = await connection.execute(
                text(
                    f"""
                        SELECT {APP_SEND_POLICY_COLUMNS}, {SOURCE_ACCESS_SQL},
                               api_key_hash, api_key_prev_hash, api_key_prev_expires,
                               api_key_hash_version, api_key_prev_hash_version,
                               api_key_hash_algorithm, api_key_prev_hash_algorithm
                        FROM app
                        WHERE status = 1
                          AND usage_subject_kind = 'api_app'
                          AND (api_key_prefix = :prefix OR api_key_prev_prefix = :prefix)
                        """
                ),
                {"prefix": prefix},
            )
            return [
                ApiKeyCandidate(
                    **load_app_send_policy(row),
                    catalog_unrestricted_source=row.get("catalog_unrestricted_source") is True,
                    current_hash=str(row["api_key_hash"]),
                    previous_hash=(
                        str(row["api_key_prev_hash"])
                        if row["api_key_prev_hash"] is not None
                        else None
                    ),
                    previous_expires_at=cast(
                        datetime | None,
                        row["api_key_prev_expires"],
                    ),
                    current_hash_version=(
                        int(row["api_key_hash_version"])
                        if row["api_key_hash_version"] is not None
                        else None
                    ),
                    previous_hash_version=(
                        int(row["api_key_prev_hash_version"])
                        if row["api_key_prev_hash_version"] is not None
                        else None
                    ),
                    current_hash_algorithm=(
                        str(row["api_key_hash_algorithm"])
                        if row["api_key_hash_algorithm"] is not None
                        else None
                    ),
                    previous_hash_algorithm=(
                        str(row["api_key_prev_hash_algorithm"])
                        if row["api_key_prev_hash_algorithm"] is not None
                        else None
                    ),
                )
                for row in result.mappings()
            ]

    async def unclassified_algorithms(self) -> tuple[str, ...]:
        async with self._engine().connect() as connection:
            result = await connection.execute(
                text(
                    """
                    SELECT value FROM sys_config
                    WHERE key='api_key_unclassified_algorithms'
                    """
                )
            )
            value = result.scalar_one_or_none()
        return parse_unclassified_algorithms(
            None if value is None else str(value)
        )

    async def migrate_digest(
        self,
        *,
        app_id: int,
        slot: str,
        old_digest: str,
        issued: IssuedApiKeyDigest,
    ) -> None:
        if slot == "previous":
            sql = """
                UPDATE app SET
                  api_key_prev_hash=:digest,
                  api_key_prev_hash_version=:version,
                  api_key_prev_hash_algorithm=:algorithm,
                  api_key_prev_hash_migrated_at=now()
                WHERE id=:app_id AND api_key_prev_hash=:old_digest
            """
        else:
            sql = """
                UPDATE app SET
                  api_key_hash=:digest,
                  api_key_hash_version=:version,
                  api_key_hash_algorithm=:algorithm,
                  api_key_hash_migrated_at=now()
                WHERE id=:app_id AND api_key_hash=:old_digest
            """
        async with self._engine().begin() as connection:
            await connection.execute(
                text(sql),
                {
                    "app_id": app_id,
                    "old_digest": old_digest,
                    "digest": issued.digest,
                    "version": issued.pepper_version,
                    "algorithm": issued.algorithm,
                },
            )


@lru_cache(maxsize=256)
def _compile_allowlist(
    entries: tuple[str, ...],
) -> frozenset[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """预编译规范化 CIDR 白名单；配置损坏时 fail closed。"""

    networks: set[ipaddress.IPv4Network | ipaddress.IPv6Network] = set()
    for raw in entries:
        try:
            networks.add(ipaddress.ip_network(raw, strict=False))
        except ValueError as exc:
            raise ApiError(500, "INTERNAL_ERROR", "应用 IP 白名单配置无效", None) from exc
    return frozenset(networks)


def _ip_allowed(client_host: str, allowed_ips: tuple[str, ...]) -> bool:
    """空白名单放行；非空白名单必须命中且客户端 IP 可解析（fail closed）。"""

    if not allowed_ips:
        return True
    try:
        client_ip = ipaddress.ip_address(client_host)
    except ValueError:
        return False
    networks = _compile_allowlist(allowed_ips)
    return any(client_ip in network for network in networks)


def _empty_allowlist_permitted(context: ApiAppContext) -> bool:
    """生产只接受有效的限时豁免或已核准的原应用空名单。"""

    if get_settings().environment != "production":
        return True
    until = context.ip_allowlist_exempt_until
    if until is None:
        return context.catalog_unrestricted_source is True and context.daily_quota > 0
    return until.tzinfo is not None and until > datetime.now(UTC)


def _enforce_ip_allowlist(request: Request, context: ApiAppContext) -> None:
    client_host = trusted_client_ip(request)
    if not context.allowed_ips:
        if not _empty_allowlist_permitted(context):
            raise ApiError(403, "IP_NOT_ALLOWED", "来源 IP 不在应用白名单", None)
        LOGGER.warning(
            "api key accepted with empty ip allowlist",
            extra={"app_id": context.app_id},
        )
    if not _ip_allowed(client_host, context.allowed_ips):
        raise ApiError(403, "IP_NOT_ALLOWED", "来源 IP 不在应用白名单", None)


def _bind_app_principal(context: ApiAppContext) -> None:
    bind_audit_principal(ApplicationPrincipal(context.app_id, context.name, context.dept))


class ApiKeyAuthenticator:
    """以常量时间哈希比较验证当前 Key 或仍在宽限期的旧 Key。"""

    def __init__(
        self,
        repository: ApiKeyRepository,
        *,
        clock: Callable[[], datetime] = utc_now,
        settings: Settings | None = None,
    ) -> None:
        self.repository = repository
        self.clock = clock
        self.settings = settings

    async def authenticate(self, key: str) -> ApiAppContext:
        dummy = "0" * 64
        if len(key) < MIN_KEY_LENGTH:
            hmac.compare_digest(_legacy_key_digest(key), dummy)
            raise InvalidApiKey("API Key 无效")
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("API Key clock must return timezone-aware datetime")
        try:
            candidates = await self.repository.find_candidates(key[:PREFIX_LENGTH])
        except (KeyError, TypeError, ValueError):
            raise InvalidApiKey("API Key 无效") from None
        unclassified_loader = getattr(self.repository, "unclassified_algorithms", None)
        try:
            unclassified = (
                await unclassified_loader() if unclassified_loader is not None else ()
            )
        except UnknownDigestAlgorithmError:
            LOGGER.warning("api key digest algorithm unavailable")
            raise InvalidApiKey("API Key 无效") from None
        for candidate in candidates:
            try:
                current_matches = _digest_matches(
                    key,
                    candidate.current_hash,
                    candidate.current_hash_version,
                    algorithm=candidate.current_hash_algorithm,
                    unclassified_candidates=unclassified,
                    settings=self.settings,
                )
                previous_matches = (
                    candidate.previous_hash is not None
                    and candidate.previous_expires_at is not None
                    and candidate.previous_expires_at > now
                    and _digest_matches(
                        key,
                        candidate.previous_hash,
                        candidate.previous_hash_version,
                        algorithm=candidate.previous_hash_algorithm,
                        unclassified_candidates=unclassified,
                        settings=self.settings,
                    )
                )
            except (UnknownPepperVersionError, UnknownDigestAlgorithmError):
                LOGGER.warning("api key pepper version unavailable")
                raise InvalidApiKey("API Key 无效") from None
            if current_matches or previous_matches:
                categories = frozenset(
                    item.strip() for item in candidate.allowed_categories.split(",") if item.strip()
                )
                if not categories or not categories.issubset(VALID_CATEGORIES):
                    raise InvalidApiKey("API Key 无效")
                await self._maybe_rehash(
                    key,
                    candidate,
                    slot="current" if current_matches else "previous",
                )
                return ApiAppContext(
                    candidate.app_id,
                    candidate.name,
                    candidate.dept,
                    categories,
                    candidate.default_sign,
                    candidate.daily_quota,
                    candidate.blacklist_check,
                    candidate.freq_override,
                    candidate.rate_limit_per_min,
                    candidate.allowed_ips,
                    candidate.recipient_limit_per_min,
                    candidate.segment_limit_per_min,
                    candidate.max_in_flight_chunks,
                    candidate.allow_market_api_bulk,
                    candidate.ip_allowlist_exempt_until,
                    candidate.unlimited_quota_exempt_until,
                    candidate.catalog_unrestricted_source,
                )
        raise InvalidApiKey("API Key 无效")

    async def _maybe_rehash(
        self,
        key: str,
        candidate: ApiKeyCandidate,
        *,
        slot: str,
    ) -> None:
        migrate = getattr(self.repository, "migrate_digest", None)
        if migrate is None:
            return
        algorithm = (
            candidate.current_hash_algorithm
            if slot == "current"
            else candidate.previous_hash_algorithm
        )
        if algorithm == "api_pepper":
            return
        from sqlalchemy.exc import SQLAlchemyError

        try:
            issued = issue_api_key_record(key, settings=self.settings)
        except (OSError, RuntimeError, ValueError):
            return
        old_digest = (
            candidate.current_hash if slot == "current" else candidate.previous_hash
        )
        if not old_digest:
            return
        try:
            await migrate(
                app_id=candidate.app_id,
                slot=slot,
                old_digest=old_digest,
                issued=issued,
            )
        except (SQLAlchemyError, OSError, RuntimeError, ValueError):
            LOGGER.warning("api key digest migration skipped")


@lru_cache
def get_api_key_authenticator() -> ApiKeyAuthenticator:
    return ApiKeyAuthenticator(SqlApiKeyRepository())


async def optional_api_app(
    request: Request,
    key: Annotated[str | None, Security(api_key_scheme)],
    authenticator: Annotated[ApiKeyVerifier, Depends(get_api_key_authenticator)],
) -> ApiAppContext | None:
    """仅在路由显式声明后解析 API Key；缺少 Key 时交由 Bearer 依赖处理。"""

    existing = getattr(request.state, "sms_app", None)
    if isinstance(existing, ApiAppContext):
        _enforce_ip_allowlist(request, existing)
        _bind_app_principal(existing)
        return existing
    if not key:
        return None
    try:
        context = await authenticator.authenticate(key)
    except InvalidApiKey:
        return None
    _enforce_ip_allowlist(request, context)
    request.state.sms_app = context
    _bind_app_principal(context)
    return context


async def require_api_app(
    request: Request,
    key: Annotated[str | None, Security(api_key_scheme)],
    authenticator: Annotated[ApiKeyVerifier, Depends(get_api_key_authenticator)],
) -> ApiAppContext:
    """显式保护纯 API client 路由，认证依赖不可由路径或 Header 组合推断。"""

    existing = getattr(request.state, "sms_app", None)
    if isinstance(existing, ApiAppContext):
        _enforce_ip_allowlist(request, existing)
        _bind_app_principal(existing)
        return existing
    if not key:
        raise _unauthorized()
    try:
        context = await authenticator.authenticate(key)
    except InvalidApiKey:
        raise _unauthorized() from None
    _enforce_ip_allowlist(request, context)
    request.state.sms_app = context
    _bind_app_principal(context)
    return context


def _unauthorized() -> ApiError:
    return ApiError(401, "UNAUTHORIZED", "API Key 无效", None)
