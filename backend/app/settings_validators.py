"""运行配置边界校验与资源预算常量。"""

from __future__ import annotations

import re
from ipaddress import IPv4Network, IPv6Network
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

# 与 raw_spill.capture_reservation_bytes 对齐：固定 64KiB 内部帧合同。
# 不得 import raw_spill（raw_spill → crypto → settings 会成环）。
RAW_SPILL_RECOVERY_CAPTURE_BYTES = 64 * 1024 * 1024
RAW_SPILL_INTERNAL_FRAME_SIZE = 64 * 1024
RAW_SPILL_MAX_INTERNAL_FRAMES = (
    RAW_SPILL_RECOVERY_CAPTURE_BYTES // RAW_SPILL_INTERNAL_FRAME_SIZE
)
RAW_SPILL_DATA_FRAME_OVERHEAD_BYTES = 36
RAW_SPILL_STREAM_HEADER_BUDGET_BYTES = 256
RAW_SPILL_CONTROL_FRAME_COUNT = 2
RAW_SPILL_CONTROL_FRAME_BUDGET_BYTES = 256
RAW_SPILL_DIRECTORY_METADATA_BYTES = 768
RAW_SPILL_CAPTURE_OVERHEAD_BYTES = (
    RAW_SPILL_MAX_INTERNAL_FRAMES * RAW_SPILL_DATA_FRAME_OVERHEAD_BYTES
    + RAW_SPILL_STREAM_HEADER_BUDGET_BYTES
    + RAW_SPILL_CONTROL_FRAME_COUNT * RAW_SPILL_CONTROL_FRAME_BUDGET_BYTES
    + RAW_SPILL_DIRECTORY_METADATA_BYTES
)
RAW_SPILL_MIN_TOTAL_BYTES = (
    RAW_SPILL_RECOVERY_CAPTURE_BYTES + RAW_SPILL_CAPTURE_OVERHEAD_BYTES
)
# 与 deploy/docker-compose.yml worker-realtime mem_limit: 768m、-c 2 对齐。
WORKER_RSS_LIMIT_BYTES_DEFAULT = 768 * 1024 * 1024
RAW_SPILL_RECOVER_CONCURRENCY_DEFAULT = 2
RAW_SPILL_RECOVER_FILE_RSS_BYTES = 2 * RAW_SPILL_RECOVERY_CAPTURE_BYTES
RAW_SPILL_RECOVER_MAX_FILES_DEFAULT = 8
RAW_SPILL_RECOVER_MAX_SECONDS_DEFAULT = 8.0
RAW_SPILL_RECLAIM_MAX_FILES_DEFAULT = 16
RAW_SPILL_RECLAIM_MAX_SECONDS_DEFAULT = 2.0
RAW_SPILL_RECLAIM_MAX_HEADER_BYTES_DEFAULT = 64 * 1024


def _require_readable_file(path: Path, label: str) -> None:
    """确认挂载的 CA 文件存在且当前进程可读。"""

    if not path.is_file():
        raise ValueError(f"{label} must be a readable CA file")
    try:
        with path.open("rb"):
            pass
    except OSError as exc:
        raise ValueError(f"{label} must be a readable CA file") from exc


class _SettingsBoundaryValidationMixin:
    """Settings 启动边界与跨字段预算校验混入类。"""

    environment: Literal["development", "test", "production"]
    debug: bool
    auth_mock: bool
    vendor_mock: bool
    vendor_base_url: str
    redis_ha_mode: Literal["standalone", "isolated-standalone", "managed"]
    jwt_accept_legacy: bool
    trusted_hosts: str
    ldap_ca_certs_file: Path
    callback_mtls_cert_file: Path | None
    callback_mtls_key_file: Path | None
    callback_ca_certs_file: Path | None
    redis_broker_host: str
    redis_auth_host: str
    redis_control_host: str
    redis_broker_port: int
    redis_auth_port: int
    redis_control_port: int
    redis_broker_db: int
    redis_auth_db: int
    redis_control_db: int
    redis_broker_password_file: Path
    redis_auth_password_file: Path
    redis_control_password_file: Path
    db_api_pool_size: int
    db_worker_pool_size: int
    db_beat_pool_size: int
    db_metrics_pool_size: int
    db_background_pool_size: int
    db_api_max_overflow: int
    db_worker_max_overflow: int
    db_beat_max_overflow: int
    db_metrics_max_overflow: int
    db_background_max_overflow: int
    db_pool_timeout_seconds: float
    db_connect_timeout_seconds: float
    db_api_statement_timeout_ms: int
    db_worker_statement_timeout_ms: int
    db_beat_statement_timeout_ms: int
    db_metrics_statement_timeout_ms: int
    db_background_statement_timeout_ms: int
    readiness_timeout_seconds: float
    readiness_queue_timeout_seconds: float
    readiness_max_concurrency: int
    readiness_future_months: int
    metrics_collection_timeout_seconds: float
    metrics_snapshot_ttl_seconds: float
    auth_session_policy_refresh_interval_s: float
    auth_session_policy_max_staleness_s: float
    auth_session_policy_reconcile_timeout_s: float
    raw_spill_max_total_bytes: int
    raw_spill_max_pending_files: int
    worker_rss_limit_bytes: int
    raw_spill_recover_concurrency: int
    raw_spill_recover_max_files: int
    raw_spill_recover_max_plaintext_bytes: int
    raw_spill_recover_max_seconds: float
    raw_spill_reclaim_max_files: int
    raw_spill_reclaim_max_seconds: float
    raw_spill_reclaim_max_header_bytes: int
    raw_spill_max_cipherq_files: int
    raw_spill_max_cipherq_bytes: int
    raw_spill_cipherq_retention_s: float

    @property
    def is_production(self) -> bool:
        raise NotImplementedError

    @property
    def redis_ca_bundle_file(self) -> Path:
        raise NotImplementedError

    @property
    def callback_egress_networks(self) -> tuple[IPv4Network | IPv6Network, ...]:
        raise NotImplementedError

    @property
    def callback_egress_port_set(self) -> frozenset[int]:
        raise NotImplementedError

    @property
    def alert_smtp_allowed_host_set(self) -> frozenset[str]:
        raise NotImplementedError

    @property
    def metrics_allowed_networks(self) -> tuple[IPv4Network | IPv6Network, ...]:
        raise NotImplementedError

    def _validate_runtime_mode(self) -> None:
        """生产禁止 DEBUG/Mock/通配主机；开发测试必须显式启用 Mock。"""

        if self.environment == "production":
            unsafe = {
                "DEBUG": self.debug,
                "AUTH_MOCK": self.auth_mock,
                "VENDOR_MOCK": self.vendor_mock,
            }
            if any(unsafe.values()):
                raise ValueError(
                    "production requires DEBUG=0, AUTH_MOCK=0 and VENDOR_MOCK=0"
                )
            if self.redis_ha_mode not in {"isolated-standalone", "managed"}:
                raise ValueError(
                    "production requires REDIS_HA_MODE=managed or isolated-standalone"
                )
            if self.jwt_accept_legacy:
                raise ValueError("production forbids JWT_ACCEPT_LEGACY")
            hosts = [item.strip() for item in self.trusted_hosts.split(",") if item.strip()]
            if not hosts or "*" in hosts:
                raise ValueError("production forbids TRUSTED_HOSTS=*")
        else:
            if not self.debug or not self.auth_mock:
                raise ValueError(
                    "development/test requires DEBUG=1 and AUTH_MOCK=1"
                )
            if not self.vendor_mock:
                raise ValueError("development/test requires VENDOR_MOCK=1")

    def _validate_mounted_files(self) -> None:
        """生产 CA 必须可读；callback mTLS 成对配置；出站上限可解析。"""

        if self.is_production:
            _require_readable_file(self.ldap_ca_certs_file, "LDAP_CA_CERTS_FILE")
            _require_readable_file(self.redis_ca_bundle_file, "REDIS_CA_CERTS_FILE")
        if (self.callback_mtls_cert_file is None) != (
            self.callback_mtls_key_file is None
        ):
            raise ValueError(
                "CALLBACK_MTLS_CERT_FILE and CALLBACK_MTLS_KEY_FILE must be configured together"
            )
        for label, path in (
            ("CALLBACK_MTLS_CERT_FILE", self.callback_mtls_cert_file),
            ("CALLBACK_MTLS_KEY_FILE", self.callback_mtls_key_file),
            ("CALLBACK_CA_CERTS_FILE", self.callback_ca_certs_file),
        ):
            if path is not None and not path.is_file():
                raise ValueError(f"{label} must be a readable mounted file")
        _ = self.callback_egress_networks
        _ = self.callback_egress_port_set

    def _validate_vendor_origins(self) -> None:
        """厂商地址只能是无凭据 origin。"""

        vendor_url = urlsplit(self.vendor_base_url)
        if (
            vendor_url.scheme not in {"http", "https"}
            or not vendor_url.hostname
            or vendor_url.username is not None
            or vendor_url.password is not None
            or vendor_url.path not in {"", "/"}
            or bool(vendor_url.query)
            or bool(vendor_url.fragment)
        ):
            raise ValueError("VENDOR_BASE_URL must be an HTTP(S) origin without credentials")
        if self.is_production and vendor_url.scheme != "https":
            raise ValueError("VENDOR_BASE_URL must use HTTPS in production")
        if not self.alert_smtp_allowed_host_set:
            raise ValueError("ALERT_SMTP_ALLOWED_HOSTS must contain at least one host")

    def _validate_redis_endpoints(self) -> None:
        """broker/auth/control 三个故障域的端点与凭据文件必须互不相同。"""

        redis_hosts = (
            self.redis_broker_host,
            self.redis_auth_host,
            self.redis_control_host,
        )
        redis_ports = (
            self.redis_broker_port,
            self.redis_auth_port,
            self.redis_control_port,
        )
        redis_databases = (
            self.redis_broker_db,
            self.redis_auth_db,
            self.redis_control_db,
        )
        redis_password_files = (
            self.redis_broker_password_file,
            self.redis_auth_password_file,
            self.redis_control_password_file,
        )
        if any(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", host.casefold())
            is None
            for host in redis_hosts
        ):
            raise ValueError("Redis hosts must be DNS names without credentials")
        if any(not 1 <= value <= 65_535 for value in redis_ports):
            raise ValueError("Redis ports must be between 1 and 65535")
        redis_endpoints = {
            (host.casefold(), port)
            for host, port in zip(redis_hosts, redis_ports, strict=True)
        }
        if len(redis_endpoints) != 3:
            raise ValueError("Redis broker, auth and control endpoints must be distinct")
        if self.is_production and self.redis_ha_mode == "managed" and any(
            host.casefold() in {"redis", "redis-auth", "redis-control", "localhost"}
            for host in redis_hosts
        ):
            raise ValueError(
                "managed Redis endpoints must be explicit external service names"
            )
        if any(not 0 <= value <= 15 for value in redis_databases):
            raise ValueError("Redis database numbers must be between 0 and 15")
        if len({path.resolve(strict=False) for path in redis_password_files}) != 3:
            raise ValueError(
                "Redis broker, auth and control credential files must be distinct"
            )

    def _validate_database_pools(self) -> None:
        """各组件连接池、溢出、超时与语句超时必须在部署上界内。"""

        pool_sizes = (
            self.db_api_pool_size,
            self.db_worker_pool_size,
            self.db_beat_pool_size,
            self.db_metrics_pool_size,
            self.db_background_pool_size,
        )
        overflows = (
            self.db_api_max_overflow,
            self.db_worker_max_overflow,
            self.db_beat_max_overflow,
            self.db_metrics_max_overflow,
            self.db_background_max_overflow,
        )
        timeouts = (
            self.db_api_statement_timeout_ms,
            self.db_worker_statement_timeout_ms,
            self.db_beat_statement_timeout_ms,
            self.db_metrics_statement_timeout_ms,
            self.db_background_statement_timeout_ms,
        )
        if any(not 1 <= value <= 50 for value in pool_sizes):
            raise ValueError("DB component pool sizes must be between 1 and 50")
        if any(not 0 <= value <= 20 for value in overflows):
            raise ValueError("DB component max overflow must be between 0 and 20")
        if not 0.1 <= self.db_pool_timeout_seconds <= 30:
            raise ValueError("DB_POOL_TIMEOUT_SECONDS must be between 0.1 and 30")
        if not 0.1 <= self.db_connect_timeout_seconds <= 30:
            raise ValueError("DB_CONNECT_TIMEOUT_SECONDS must be between 0.1 and 30")
        if any(not 100 <= value <= 120_000 for value in timeouts):
            raise ValueError("DB statement timeouts must be between 100 and 120000 ms")

    def _validate_readiness_and_metrics(self) -> None:
        """就绪探针与指标采集的超时、并发和来源网段必须有上界。"""

        if not 0.1 <= self.readiness_timeout_seconds <= 10:
            raise ValueError("READINESS_TIMEOUT_SECONDS must be between 0.1 and 10")
        if not 0.01 <= self.readiness_queue_timeout_seconds <= 1:
            raise ValueError(
                "READINESS_QUEUE_TIMEOUT_SECONDS must be between 0.01 and 1"
            )
        if not 1 <= self.readiness_max_concurrency <= 8:
            raise ValueError("READINESS_MAX_CONCURRENCY must be between 1 and 8")
        if not 3 <= self.readiness_future_months <= 24:
            raise ValueError("READINESS_FUTURE_MONTHS must be between 3 and 24")
        if not self.metrics_allowed_networks:
            raise ValueError("METRICS_ALLOWED_CIDRS must contain at least one network")
        if not 0.1 <= self.metrics_collection_timeout_seconds <= 10:
            raise ValueError(
                "METRICS_COLLECTION_TIMEOUT_SECONDS must be between 0.1 and 10"
            )
        if not 1 <= self.metrics_snapshot_ttl_seconds <= 60:
            raise ValueError("METRICS_SNAPSHOT_TTL_SECONDS must be between 1 and 60")

    def _validate_auth_session_policy(self) -> None:
        """会话策略刷新间隔必须小于最大陈旧期，保证撤销能及时生效。"""

        if not 0.1 <= self.auth_session_policy_refresh_interval_s <= 60:
            raise ValueError(
                "AUTH_SESSION_POLICY_REFRESH_INTERVAL_S must be between 0.1 and 60"
            )
        if not 1 <= self.auth_session_policy_max_staleness_s <= 120:
            raise ValueError(
                "AUTH_SESSION_POLICY_MAX_STALENESS_S must be between 1 and 120"
            )
        if not 0.1 <= self.auth_session_policy_reconcile_timeout_s <= 10:
            raise ValueError(
                "AUTH_SESSION_POLICY_RECONCILE_TIMEOUT_S must be between 0.1 and 10"
            )
        if (
            self.auth_session_policy_refresh_interval_s
            >= self.auth_session_policy_max_staleness_s
        ):
            raise ValueError(
                "AUTH_SESSION_POLICY_REFRESH_INTERVAL_S must be less than "
                "AUTH_SESSION_POLICY_MAX_STALENESS_S"
            )

    def _validate_raw_spill_budget(self) -> None:
        """raw spill 磁盘积压与恢复峰值不得超过 worker 内存预算。"""

        max_spill_bytes = 8 * 1024 * 1024 * 1024
        if not RAW_SPILL_MIN_TOTAL_BYTES <= self.raw_spill_max_total_bytes <= max_spill_bytes:
            raise ValueError(
                "RAW_SPILL_MAX_TOTAL_BYTES must be at least one 64MiB recovery "
                "capture plus documented framing overhead, and at most 8GiB"
            )
        if not 1 <= self.raw_spill_max_pending_files <= 256:
            raise ValueError("RAW_SPILL_MAX_PENDING_FILES must be between 1 and 256")
        max_rss_bytes = 64 * 1024 * 1024 * 1024
        if not RAW_SPILL_MIN_TOTAL_BYTES <= self.worker_rss_limit_bytes <= max_rss_bytes:
            raise ValueError(
                "WORKER_RSS_LIMIT_BYTES must be at least one 64MiB recovery "
                "capture plus framing overhead, and at most 64GiB"
            )
        if not 1 <= self.raw_spill_recover_concurrency <= 8:
            raise ValueError("RAW_SPILL_RECOVER_CONCURRENCY must be between 1 and 8")
        recover_peak = self.raw_spill_recover_concurrency * RAW_SPILL_RECOVER_FILE_RSS_BYTES
        if recover_peak > self.worker_rss_limit_bytes:
            raise ValueError(
                "RAW_SPILL_RECOVER_CONCURRENCY times 2×64MiB recover peak "
                "exceeds WORKER_RSS_LIMIT_BYTES"
            )
        if self.raw_spill_max_total_bytes > self.worker_rss_limit_bytes:
            raise ValueError(
                "RAW_SPILL_MAX_TOTAL_BYTES exceeds WORKER_RSS_LIMIT_BYTES; "
                "raise the documented worker memory budget before enlarging the disk backlog"
            )
        if not 1 <= self.raw_spill_recover_max_files <= self.raw_spill_max_pending_files:
            raise ValueError(
                "RAW_SPILL_RECOVER_MAX_FILES must be between 1 and RAW_SPILL_MAX_PENDING_FILES"
            )
        if not (
            1024
            <= self.raw_spill_recover_max_plaintext_bytes
            <= self.raw_spill_max_total_bytes
        ):
            raise ValueError(
                "RAW_SPILL_RECOVER_MAX_PLAINTEXT_BYTES must be between 1KiB "
                "and RAW_SPILL_MAX_TOTAL_BYTES"
            )
        if not 0.1 <= self.raw_spill_recover_max_seconds <= 60:
            raise ValueError("RAW_SPILL_RECOVER_MAX_SECONDS must be between 0.1 and 60")
        if not 1 <= self.raw_spill_reclaim_max_files <= self.raw_spill_max_pending_files:
            raise ValueError(
                "RAW_SPILL_RECLAIM_MAX_FILES must be between 1 and RAW_SPILL_MAX_PENDING_FILES"
            )
        if not 0.1 <= self.raw_spill_reclaim_max_seconds <= 15:
            raise ValueError("RAW_SPILL_RECLAIM_MAX_SECONDS must be between 0.1 and 15")
        if not 768 <= self.raw_spill_reclaim_max_header_bytes <= 1024 * 1024:
            raise ValueError(
                "RAW_SPILL_RECLAIM_MAX_HEADER_BYTES must be between 768 and 1MiB"
            )
        if not 1 <= self.raw_spill_max_cipherq_files <= 4096:
            raise ValueError("RAW_SPILL_MAX_CIPHERQ_FILES must be between 1 and 4096")
        if not RAW_SPILL_MIN_TOTAL_BYTES <= self.raw_spill_max_cipherq_bytes <= max_spill_bytes:
            raise ValueError(
                "RAW_SPILL_MAX_CIPHERQ_BYTES must be at least one 64MiB recovery "
                "reservation and at most 8GiB"
            )
        if not 0 <= self.raw_spill_cipherq_retention_s <= 30 * 86400:
            raise ValueError("RAW_SPILL_CIPHERQ_RETENTION_S must be between 0 and 30 days")
