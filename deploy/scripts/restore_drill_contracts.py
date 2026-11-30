"""恢复演练契约模型、主机标记校验与密文探针解析。"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from failover_common import (
    BACKUP_PASSPHRASE_GENERATION_ID_FILE,
    RECOVERY_CRYPTO_GENERATION_ID_FILE,
    validate_snapshot_bundle,
)

CLEANUP_TIMEOUT_SECONDS = 60.0
PREPRODUCTION_MARKER = Path("/etc/sms-platform/preproduction-restore-host")
PREPRODUCTION_MARKER_CONTENT = b"preproduction-restore-host-v1\n"
CRYPTO_PROBE_FIELDS = frozenset(
    {"schema_version", "status", "counts", "coverage"}
)
CRYPTO_PROBE_COUNT_FIELDS = frozenset(
    {
        "audit_context_keys",
        "encrypted_columns",
        "encrypted_rows",
        "ciphertext_samples_verified",
        "key_version_columns",
        "referenced_key_versions",
        "sms_message_rows",
    }
)
CRYPTO_PROBE_COVERAGE_FIELDS = frozenset(
    {
        "app.callback_secret_enc",
        "blacklist.phone_enc",
        "callback_task.callback_secret_enc",
        "import_phone.phone_enc",
        "raw_vendor_log.payload_enc",
        "reply_event.content_enc",
        "reply_event.phone_enc",
        "report_event.phone_enc",
        "sensitive_metadata_archive.value_enc",
        "sms_batch.display_content_enc",
        "sms_batch.send_content_enc",
        "sms_message.phone_enc",
        "sms_reply.phone_enc",
        "sms_template.content_enc",
        "sms_template.name_enc",
        "unmatched_report.phone_enc",
    }
)
CRYPTO_PROBE_COVERAGE_VALUE_FIELDS = frozenset(
    {"rows", "key_versions_verified"}
)


class Runner(Protocol):
    def run(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        input_bytes: bytes | None = None,
        timeout: float | None = None,
    ) -> bytes: ...

    def pipeline_from_file(
        self,
        producer: Sequence[str],
        consumer: Sequence[str],
        input_path: Path,
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> bytes: ...


@dataclass(frozen=True, slots=True)
class RestoreConfig:
    repository_root: Path
    compose_file: Path
    environment_file: Path
    backup_file: Path
    manifest_file: Path
    passphrase_file: Path
    report_file: Path
    keep: bool
    drill_environment: bool
    recovery_crypto_generation_id_file: Path = RECOVERY_CRYPTO_GENERATION_ID_FILE
    backup_passphrase_generation_id_file: Path = BACKUP_PASSPHRASE_GENERATION_ID_FILE
    max_restore_seconds: float = 43200


@dataclass(frozen=True, slots=True)
class RestoreResult:
    database: str
    restore_seconds: float
    within_restore_budget: bool


class RestoreCleanupFailure(RuntimeError):
    """演练库未能在独立清理预算内确认删除。"""

    def __init__(self) -> None:
        super().__init__("drill database cleanup failed")


class RestoreCommandFailure(RuntimeError):
    """高敏恢复命令失败；绝不携带命令输出。"""

    def __init__(self) -> None:
        super().__init__("restore command failed")


def utc_now() -> datetime:
    return datetime.now(UTC)


def _validate_preproduction_marker(
    path: Path = PREPRODUCTION_MARKER,
    *,
    expected_uid: int = 0,
    expected_gid: int = 0,
) -> None:
    """显式 CLI 恢复只允许在当前 root 管理的隔离恢复主机执行。"""

    if path.is_symlink():
        raise ValueError("preproduction restore marker violates host contract")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        raise ValueError("preproduction restore marker is unavailable") from error
    try:
        metadata = os.fstat(fd)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or (metadata.st_uid, metadata.st_gid) != (expected_uid, expected_gid)
        ):
            raise ValueError("preproduction restore marker violates host contract")
        value = os.read(fd, len(PREPRODUCTION_MARKER_CONTENT) + 1)
    finally:
        os.close(fd)
    if value != PREPRODUCTION_MARKER_CONTENT:
        raise ValueError("preproduction restore marker violates host contract")


def _manifest(
    config: RestoreConfig,
    *,
    now: datetime,
    deadline: float,
    timer: Callable[[], float],
) -> dict[str, Any]:
    if config.manifest_file.is_symlink() or config.backup_file.is_symlink():
        raise ValueError("snapshot input path must not be a symlink")
    bundle = validate_snapshot_bundle(
        config.manifest_file.parent,
        now=now,
        deadline=deadline,
        timer=timer,
    )
    if (
        config.manifest_file.resolve(strict=True)
        != config.manifest_file.parent.joinpath("manifest.json").resolve(strict=True)
        or config.backup_file.resolve(strict=True)
        != bundle.files["database"].resolve(strict=True)
    ):
        raise ValueError("restore input does not match snapshot bundle")
    return bundle.manifest


def _decode_single(output: bytes, label: str) -> str:
    value = output.decode("utf-8", errors="strict").strip()
    if not value or "\n" in value:
        raise ValueError(f"invalid {label} check result")
    return value


def _parse_counts(output: bytes) -> dict[str, int]:
    allowed = {"sms_batch", "sms_message", "audit_log", "raw_vendor_log"}
    result: dict[str, int] = {}
    for line in output.decode("utf-8", errors="strict").splitlines():
        key, separator, raw_count = line.partition("=")
        if not separator or key not in allowed or not raw_count.isdecimal():
            raise ValueError("invalid table-count check result")
        result[key] = int(raw_count)
    if result.keys() != allowed:
        raise ValueError("incomplete table-count check result")
    return result


def _parse_crypto_probe(output: bytes) -> dict[str, Any]:
    """只接受探针固定 JSON；错误不得回显容器输出。"""

    if len(output) > 8192:
        raise ValueError("invalid recovery crypto probe result")
    try:
        value = json.loads(output.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("invalid recovery crypto probe result") from error
    if (
        not isinstance(value, dict)
        or set(value) != CRYPTO_PROBE_FIELDS
        or value.get("schema_version") != 2
        or value.get("status") not in {"performed", "not_applicable_empty"}
    ):
        raise ValueError("invalid recovery crypto probe result")
    raw_counts = value.get("counts")
    if not isinstance(raw_counts, dict) or set(raw_counts) != CRYPTO_PROBE_COUNT_FIELDS:
        raise ValueError("invalid recovery crypto probe result")
    if any(
        isinstance(item, bool) or not isinstance(item, int) or item < 0
        for item in raw_counts.values()
    ):
        raise ValueError("invalid recovery crypto probe result")
    counts = {key: int(raw_counts[key]) for key in CRYPTO_PROBE_COUNT_FIELDS}
    status = str(value["status"])
    raw_coverage = value.get("coverage")
    if (
        not isinstance(raw_coverage, dict)
        or set(raw_coverage) != CRYPTO_PROBE_COVERAGE_FIELDS
    ):
        raise ValueError("invalid recovery crypto probe result")
    coverage: dict[str, dict[str, int]] = {}
    for label in CRYPTO_PROBE_COVERAGE_FIELDS:
        item = raw_coverage[label]
        if (
            not isinstance(item, dict)
            or set(item) != CRYPTO_PROBE_COVERAGE_VALUE_FIELDS
            or any(
                isinstance(number, bool)
                or not isinstance(number, int)
                or number < 0
                for number in item.values()
            )
            or (item["rows"] == 0) != (item["key_versions_verified"] == 0)
            or item["key_versions_verified"] > item["rows"]
        ):
            raise ValueError("invalid recovery crypto probe result")
        coverage[label] = {
            "rows": int(item["rows"]),
            "key_versions_verified": int(item["key_versions_verified"]),
        }
    encrypted_rows = sum(item["rows"] for item in coverage.values())
    samples = sum(item["key_versions_verified"] for item in coverage.values())
    if (
        counts["audit_context_keys"] != 4
        or counts["encrypted_columns"] != len(CRYPTO_PROBE_COVERAGE_FIELDS)
        or counts["key_version_columns"] < 1
        or counts["encrypted_rows"] != encrypted_rows
        or counts["ciphertext_samples_verified"] != samples
        or counts["sms_message_rows"] != coverage["sms_message.phone_enc"]["rows"]
        or (
            status == "performed"
            and (
                counts["encrypted_rows"] < 1
                or counts["ciphertext_samples_verified"] < 1
                or counts["referenced_key_versions"] < 1
            )
        )
        or (
            status == "not_applicable_empty"
            and (
                counts["encrypted_rows"] != 0
                or counts["ciphertext_samples_verified"] != 0
            )
        )
    ):
        raise ValueError("invalid recovery crypto probe result")
    return {
        "schema_version": 2,
        "status": status,
        "counts": counts,
        "coverage": coverage,
    }
