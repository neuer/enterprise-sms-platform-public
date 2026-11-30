"""备份与恢复生命周期管理的共享常量、协议、数据契约与配置加载。"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from failover_common import (
    BACKUP_PASSPHRASE_GENERATION_ID_FILE,
    RECOVERY_CRYPTO_GENERATION_ID_FILE,
)
from restore_drill import RestoreConfig, RestoreResult
from sync_standby import SyncConfig, SyncResult


def _lm_attr(name: str, default: Any) -> Any:
    """读取主入口模块上的同名符号，兼容外部对 lifecycle_manager 的 monkeypatch。"""

    return getattr(sys.modules.get("lifecycle_manager"), name, default)


SNAPSHOT_ID = re.compile(r"^\d{8}T\d{6}Z_[0-9a-f]{12}$")
BACKUP_OUTPUT_CHILDREN = ("snapshots", "reports", ".incoming", "orphans")
ORPHAN_TTL = timedelta(hours=24)
COMMIT_PHASE_ORDER = (
    "staging",
    "payload_durable",
    "snapshot_published",
    "current_switched",
    "ledger_committed",
)
RESTORE_REPORT_FIELDS = frozenset(
    {
        "schema_version",
        "status",
        "metric_scope",
        "business_rto_evidence",
        "snapshot_id",
        "git_commit",
        "database",
        "started_at",
        "finished_at",
        "restore_seconds",
        "restore_budget_seconds",
        "within_restore_budget",
        "recovery_crypto_generation_id",
        "backup_passphrase_generation_id",
        "checks",
        "crypto_probe_receipts",
        "table_counts",
    }
)
RESTORE_CHECK_FIELDS = frozenset(
    {
        "alembic_version",
        "role_flags",
        "audit_privileges",
        "crypto_generation_binding",
        "historical_ciphertext_validation",
        "pre_migration_crypto_validation",
        "post_migration_crypto_validation",
    }
)
RESTORE_TABLE_COUNT_FIELDS = frozenset(
    {"sms_batch", "sms_message", "audit_log", "raw_vendor_log"}
)
CONFIG_FIELDS = frozenset(
    {
        "schema_version",
        "environment_file",
        "output_root",
        "recovery_crypto_generation_id_file",
        "backup_passphrase_generation_id_file",
        "database",
        "retention_days",
        "minimum_snapshots",
        "max_backup_seconds",
        "max_backup_age_hours",
        "max_restore_age_hours",
        "max_restore_seconds",
    }
)
CLI_BACKUP_FIELDS = frozenset(
    {"status", "snapshot_id", "integrity_verified", "available"}
)
CLI_RESTORE_INTERNAL_FIELDS = frozenset(
    {
        "snapshot_id",
        "finished_at",
        "restore_seconds",
        "drill_budget_seconds",
        "restore_step_budget_seconds",
        "within_drill_budget",
        "data_gap_seconds",
        "report_sha256",
        "recovery_crypto_generation_id",
        "backup_passphrase_generation_id",
    }
)
CLI_BACKUP_RECORD_INTERNAL_FIELDS = frozenset(
    {
        "snapshot_id",
        "completed_at",
        "created_at",
        "integrity_verified",
        "recovery_crypto_generation_id",
        "backup_passphrase_generation_id",
    }
)
CLI_RETENTION_FIELDS = frozenset(
    {
        "checked_at",
        "boundary",
        "retention_days",
        "minimum_snapshots",
        "removed_count",
        "retained_count",
    }
)
CLI_STATUS_FIELDS = frozenset(
    {
        "schema_version",
        "evidence_scope",
        "status",
        "checked_at",
        "last_successful_backup",
        "last_successful_restore",
        "backup_age_seconds",
        "snapshot_age_seconds",
        "restore_age_seconds",
        "max_backup_age_seconds",
        "max_restore_age_seconds",
        "usable_snapshot_count",
        "recovery_point_snapshot_id",
        "recovery_point_age_seconds",
        "retention",
        "failure_type",
    }
)
CLI_BACKUP_STATUS_FIELDS = frozenset(
    {
        "schema_version",
        "evidence_scope",
        "status",
        "checked_at",
        "last_successful_backup",
        "snapshot_id",
        "backup_age_seconds",
        "snapshot_age_seconds",
        "max_backup_age_seconds",
        "integrity_verified",
        "restore_evidence_counted",
        "failure_type",
    }
)
CLI_SENSITIVE_FIELD = re.compile(r"(?:password|passphrase|secret)", re.IGNORECASE)
CLI_SHA256 = re.compile(r"^[0-9a-f]{64}$")
PRODUCTION_BACKUP_ROOT = Path("/var/lib/sms-platform/runtime/backups")
PRODUCTION_LIFECYCLE_CONFIG = Path("/etc/sms-platform/lifecycle.json")
PRODUCTION_PLATFORM_ENVIRONMENT = Path("/etc/sms-platform/platform.env")
PRODUCTION_BACKUP_PASSPHRASE = Path(
    "/etc/sms-platform/backup-secrets/sms-backup-passphrase"
)


class SyncRunner(Protocol):
    def run(self, config: SyncConfig) -> SyncResult: ...


class DrillRunner(Protocol):
    def run(self, config: RestoreConfig) -> RestoreResult: ...


@dataclass(frozen=True, slots=True)
class LifecycleConfig:
    environment_file: Path
    output_root: Path
    database: str
    retention_days: int
    minimum_snapshots: int
    max_backup_seconds: float
    max_backup_age_hours: int
    max_restore_age_hours: int
    max_restore_seconds: float
    recovery_crypto_generation_id_file: Path = RECOVERY_CRYPTO_GENERATION_ID_FILE
    backup_passphrase_generation_id_file: Path = BACKUP_PASSPHRASE_GENERATION_ID_FILE


@dataclass(frozen=True, slots=True)
class SnapshotEvidence:
    snapshot_id: str
    created_at: datetime
    git_commit: str
    alembic_version: str
    backup_file: Path
    manifest_file: Path
    manifest_sha256: str
    database_sha256: str
    recovery_crypto_generation_id: str
    backup_passphrase_generation_id: str


@dataclass(frozen=True, slots=True)
class LifecycleStatus:
    evidence: Mapping[str, Any]
    healthy: bool


def utc_now() -> datetime:
    return datetime.now(UTC)


def _aware_datetime(value: object, label: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"invalid {label}")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"invalid {label}") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"invalid {label}")
    return parsed.astimezone(UTC)


def _restore_report_datetime(value: object, label: str) -> datetime:
    if (
        not isinstance(value, str)
        or re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?\+00:00",
            value,
        )
        is None
    ):
        raise ValueError(f"invalid {label}")
    return _aware_datetime(value, label)


def _absolute_path(value: object, label: str) -> Path:
    if not isinstance(value, str):
        raise ValueError(f"invalid {label}")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"invalid {label}")
    return path


def _bounded_int(value: object, label: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"invalid {label}")
    if not minimum <= value <= maximum:
        raise ValueError(f"invalid {label}")
    return value


def _validate_fixed_private_file(
    path: Path,
    label: str,
    *,
    expected_uid: int,
    expected_gid: int,
) -> os.stat_result:
    try:
        metadata = path.lstat()
    except OSError as error:
        raise ValueError(f"{label} is unavailable") from error
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != expected_uid
        or metadata.st_gid != expected_gid
        or stat.S_IMODE(metadata.st_mode) != 0o600
        or metadata.st_nlink != 1
    ):
        raise ValueError(f"{label} must be a root-owned regular 0600 file")
    return metadata


def _validate_production_environment_file(
    path: Path,
    *,
    expected_uid: int,
    expected_gid: int,
) -> None:
    try:
        parent = path.parent.lstat()
    except OSError as error:
        raise ValueError("production environment file parent is unavailable") from error
    if (
        stat.S_ISLNK(parent.st_mode)
        or not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid != expected_uid
        or parent.st_gid != expected_gid
        or stat.S_IMODE(parent.st_mode) & 0o022
    ):
        raise ValueError("production environment file parent is unsafe")
    _validate_fixed_private_file(
        path,
        "production environment file",
        expected_uid=expected_uid,
        expected_gid=expected_gid,
    )


def load_config(
    path: Path,
    *,
    expected_uid: int = 0,
    expected_gid: int = 0,
) -> LifecycleConfig:
    """读取仅含路径和恢复目标的 0600 配置，拒绝链接与额外字段。"""

    _validate_fixed_private_file(
        path,
        "lifecycle config",
        expected_uid=expected_uid,
        expected_gid=expected_gid,
    )
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise ValueError("invalid lifecycle config") from error
    if not isinstance(value, dict) or set(value) != CONFIG_FIELDS:
        raise ValueError("invalid lifecycle config fields")
    if value.get("schema_version") != 1:
        raise ValueError("unsupported lifecycle config")
    recovery_generation_file = _absolute_path(
        value["recovery_crypto_generation_id_file"],
        "recovery crypto generation id file",
    )
    backup_generation_file = _absolute_path(
        value["backup_passphrase_generation_id_file"],
        "backup passphrase generation id file",
    )
    if (
        recovery_generation_file != RECOVERY_CRYPTO_GENERATION_ID_FILE
        or backup_generation_file != BACKUP_PASSPHRASE_GENERATION_ID_FILE
    ):
        raise ValueError("generation id file paths are fixed")
    database = value.get("database")
    if not isinstance(database, str) or re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", database) is None:
        raise ValueError("invalid lifecycle database")
    max_restore_seconds = value.get("max_restore_seconds")
    if (
        isinstance(max_restore_seconds, bool)
        or not isinstance(max_restore_seconds, (int, float))
        or not 60 <= float(max_restore_seconds) <= 43200
    ):
        raise ValueError("invalid max restore seconds")
    max_backup_seconds = value.get("max_backup_seconds")
    if (
        isinstance(max_backup_seconds, bool)
        or not isinstance(max_backup_seconds, (int, float))
        or not 60 <= float(max_backup_seconds) <= 14400
    ):
        raise ValueError("invalid max backup seconds")
    return LifecycleConfig(
        environment_file=_absolute_path(value["environment_file"], "environment file"),
        output_root=_absolute_path(value["output_root"], "output root"),
        recovery_crypto_generation_id_file=recovery_generation_file,
        backup_passphrase_generation_id_file=backup_generation_file,
        database=database,
        retention_days=_bounded_int(value["retention_days"], "retention days", 7, 365),
        minimum_snapshots=_bounded_int(
            value["minimum_snapshots"], "minimum snapshots", 2, 30
        ),
        max_backup_seconds=float(max_backup_seconds),
        max_backup_age_hours=_bounded_int(
            value["max_backup_age_hours"], "max backup age", 1, 168
        ),
        max_restore_age_hours=_bounded_int(
            value["max_restore_age_hours"], "max restore age", 1, 744
        ),
        max_restore_seconds=float(max_restore_seconds),
    )
