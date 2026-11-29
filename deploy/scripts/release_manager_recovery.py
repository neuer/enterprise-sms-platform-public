"""灾难恢复围栏、观测回执、基线收养与分阶段恢复状态机。"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

from release_manager_bundle import (
    _copy_atomic,
    _validate_staging_bundle,
)
from release_manager_contracts import (
    _BASE_COMPOSE_FILE,
    _BOOTSTRAP_CONTAINMENT_SERVICES,
    _IMAGE_NAMES,
    _MAX_JSON_BYTES,
    _MIGRATION_RE,
    _PRODUCTION_REDIS_HA_MODES,
    _PRODUCTION_RESTART_COMPOSE_FILE,
    _PRODUCTION_STORAGE_COMPOSE_FILE,
    _RECOVERY_DATA_SERVICES,
    _RECOVERY_RESUME_STAGES,
    _RECOVERY_STATE_NAME,
    _REDIS_TLS_COMPOSE_FILE,
    _REPORT_HASH_RE,
    _RUNTIME_SECRETS_TARGET_RE,
    ReleaseManagerError,
    _exact_object,
    _hash_file,
    _parse_json_bytes,
    _parse_utc,
    _read_json,
    _read_safe_bytes,
    _reject_duplicate_keys,
    _safe_id,
    _validate_staging_directory,
)
from release_manifest import (
    OFFLINE_IMAGE_SOURCE,
    MigrationCompatibility,
    ReleaseManifest,
)
from release_store import (
    ReleaseState,
    ReleaseStore,
    ReleaseStoreError,
)

_RECOVERY_SNAPSHOT_FIELDS = frozenset(
    {
        "schema_version",
        "snapshot_id",
        "created_at",
        "git_commit",
        "alembic_version",
        "database",
        "secrets_included",
        "recovery_crypto_generation_id",
        "backup_passphrase_generation_id",
        "files",
    }
)
_RECOVERY_SNAPSHOT_FILE_FIELDS = frozenset({"name", "sha256", "size"})
_RECOVERY_GAP_FENCE_FIELDS = frozenset(
    {
        "schema_version",
        "record_type",
        "status",
        "snapshot_id",
        "snapshot_manifest_sha256",
        "git_commit",
        "migration_head",
        "window_started_at",
        "window_ended_at",
        "upstream_request_count",
        "vendor_accepted_or_sent_count",
        "vendor_not_accepted_count",
        "vendor_unknown_count",
        "old_primary_isolated",
        "upstream_retries_frozen",
        "unknown_results_blocked",
        "automatic_resend_forbidden",
        "approved_by",
        "approved_at",
    }
)
_RECOVERY_RESTORE_RECEIPT_FIELDS = frozenset(
    {
        "schema_version",
        "record_type",
        "status",
        "snapshot_id",
        "snapshot_manifest_sha256",
        "snapshot_database_sha256",
        "git_commit",
        "migration_head",
        "database",
        "recovery_crypto_generation_id",
        "backup_passphrase_generation_id",
        "live_database_fingerprint_sha256",
        "crypto_probe_status",
        "crypto_probe_sha256",
        "restored_at",
        "approved_by",
        "approved_at",
    }
)
_RECOVERY_STATE_FIELDS = frozenset(
    {
        "schema_version",
        "status",
        "phase",
        "release_id",
        "commit",
        "manifest_sha256",
        "production_topology",
        "runtime_secrets_target",
        "migration_head",
        "snapshot_id",
        "snapshot_manifest_sha256",
        "snapshot_database_sha256",
        "recovery_crypto_generation_id",
        "backup_passphrase_generation_id",
        "restore_receipt_sha256",
        "live_database_fingerprint_sha256",
        "crypto_probe_status",
        "crypto_probe_sha256",
        "gap_fence_sha256",
        "recovery_watermark_sha256",
        "started_at",
        "updated_at",
        "failure_type",
    }
)
_RECOVERY_CLI_TOPOLOGY_FIELDS = frozenset(
    {
        "schema_version",
        "redis_ha_mode",
        "compose_files",
        "root_env_non_image_sha256",
        "topology_id",
    }
)
_RECOVERY_CLI_TOPOLOGY_FILE_FIELDS = frozenset({"name", "sha256"})
_RECOVERY_CLI_PHASES = frozenset(
    {
        "validated",
        "data_starting",
        "data_started",
        "observed",
        "adopted",
        "api_started",
        "callback_started",
        "workers_started",
        "outbox_started",
        "beat_started",
        "succeeded",
        "failed",
    }
)
_RECOVERY_CLI_BASE_TOPOLOGY_FILES = (
    f"deploy/{_BASE_COMPOSE_FILE}",
    f"deploy/{_PRODUCTION_STORAGE_COMPOSE_FILE}",
    f"deploy/{_PRODUCTION_RESTART_COMPOSE_FILE}",
)
_RECOVERY_CLI_TLS_TOPOLOGY_FILE = f"deploy/{_REDIS_TLS_COMPOSE_FILE}"
_SENSITIVE_CLI_RESULT_TOKEN_RE = re.compile(
    r"(?:password|passphrase|secret)",
    re.IGNORECASE,
)


def _public_cli_schema_version(value: object, context: str) -> int:
    if type(value) is not int or value != 1:
        raise ReleaseManagerError(f"{context} is invalid")
    return value


def _public_cli_enum(
    value: object,
    allowed: frozenset[str],
    context: str,
) -> str:
    if type(value) is not str or len(value) > 64 or value not in allowed:
        raise ReleaseManagerError(f"{context} is invalid")
    return value


def _public_cli_safe_id(value: object, context: str) -> str:
    result = _safe_id(value, context)
    if _SENSITIVE_CLI_RESULT_TOKEN_RE.search(result) is not None:
        raise ReleaseManagerError(f"{context} is invalid")
    return result


def _public_cli_optional_safe_id(value: object, context: str) -> str | None:
    if value is None:
        return None
    return _public_cli_safe_id(value, context)


def _public_cli_commit(value: object, context: str) -> str:
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{40}", value) is None:
        raise ReleaseManagerError(f"{context} is invalid")
    return value


def _public_cli_sha256(value: object, context: str) -> str:
    if type(value) is not str or _REPORT_HASH_RE.fullmatch(value) is None:
        raise ReleaseManagerError(f"{context} is invalid")
    return value


def _public_cli_optional_sha256(value: object, context: str) -> str | None:
    if value is None:
        return None
    return _public_cli_sha256(value, context)


def _public_cli_migration(value: object, context: str) -> str:
    if (
        type(value) is not str
        or _MIGRATION_RE.fullmatch(value) is None
        or _SENSITIVE_CLI_RESULT_TOKEN_RE.search(value) is not None
    ):
        raise ReleaseManagerError(f"{context} is invalid")
    return value


def _public_cli_timestamp(value: object, context: str) -> str:
    if (
        type(value) is not str
        or not value
        or len(value) > 64
        or _SENSITIVE_CLI_RESULT_TOKEN_RE.search(value) is not None
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ReleaseManagerError(f"{context} is invalid")
    _parse_utc(value, context)
    return value


def _public_recovery_topology(value: object) -> dict[str, object]:
    topology = _exact_object(
        value,
        _RECOVERY_CLI_TOPOLOGY_FIELDS,
        "recovery CLI topology",
    )
    compose_files = topology["compose_files"]
    schema_version = _public_cli_schema_version(
        topology["schema_version"],
        "recovery CLI topology schema version",
    )
    redis_ha_mode = _public_cli_enum(
        topology["redis_ha_mode"],
        _PRODUCTION_REDIS_HA_MODES,
        "recovery CLI Redis HA mode",
    )
    expected_names: tuple[str, ...] = _RECOVERY_CLI_BASE_TOPOLOGY_FILES
    if redis_ha_mode == "isolated-standalone":
        expected_names = (*expected_names, _RECOVERY_CLI_TLS_TOPOLOGY_FILE)
    if type(compose_files) is not list or len(compose_files) != len(expected_names):
        raise ReleaseManagerError("recovery CLI topology is invalid")
    public_files: list[dict[str, str]] = []
    for raw_file, expected_name in zip(compose_files, expected_names, strict=True):
        item = _exact_object(
            raw_file,
            _RECOVERY_CLI_TOPOLOGY_FILE_FIELDS,
            "recovery CLI topology file",
        )
        name = item["name"]
        if type(name) is not str or name != expected_name:
            raise ReleaseManagerError("recovery CLI topology file is invalid")
        digest = _public_cli_sha256(
            item["sha256"],
            "recovery CLI topology file digest",
        )
        public_files.append({"name": name, "sha256": digest})
    return {
        "schema_version": schema_version,
        "redis_ha_mode": redis_ha_mode,
        "compose_files": public_files,
        "root_env_non_image_sha256": _public_cli_sha256(
            topology["root_env_non_image_sha256"],
            "recovery CLI root env digest",
        ),
        "topology_id": _public_cli_sha256(
            topology["topology_id"],
            "recovery CLI topology id",
        ),
    }


def _serialize_recovery_cli_result(action: str, value: object) -> str:
    """只把恢复动作已批准的非敏感闭集编码为单行 JSON。"""

    if action == "observe-recovery":
        internal = _exact_object(
            value,
            _RECOVERY_RESTORE_RECEIPT_FIELDS,
            "recovery CLI internal receipt",
        )
        if internal["approved_by"] != [] or internal["approved_at"] is not None:
            raise ReleaseManagerError("recovery CLI receipt approval state is invalid")
        public: dict[str, object] = {
            "schema_version": _public_cli_schema_version(
                internal["schema_version"],
                "recovery CLI receipt schema version",
            ),
            "record_type": _public_cli_enum(
                internal["record_type"],
                frozenset({"production_recovery_restore_receipt"}),
                "recovery CLI receipt record type",
            ),
            "status": _public_cli_enum(
                internal["status"],
                frozenset({"pending_approval"}),
                "recovery CLI receipt status",
            ),
            "snapshot_id": _public_cli_safe_id(
                internal["snapshot_id"],
                "recovery CLI receipt snapshot id",
            ),
            "snapshot_manifest_sha256": _public_cli_sha256(
                internal["snapshot_manifest_sha256"],
                "recovery CLI receipt snapshot manifest digest",
            ),
            "snapshot_database_sha256": _public_cli_sha256(
                internal["snapshot_database_sha256"],
                "recovery CLI receipt snapshot database digest",
            ),
            "git_commit": _public_cli_commit(
                internal["git_commit"],
                "recovery CLI receipt commit",
            ),
            "migration_head": _public_cli_migration(
                internal["migration_head"],
                "recovery CLI receipt migration head",
            ),
            "database": _public_cli_enum(
                internal["database"],
                frozenset({"sms"}),
                "recovery CLI receipt database",
            ),
            "recovery_crypto_generation_id": _public_cli_safe_id(
                internal["recovery_crypto_generation_id"],
                "recovery CLI receipt crypto generation id",
            ),
            "live_database_fingerprint_sha256": _public_cli_sha256(
                internal["live_database_fingerprint_sha256"],
                "recovery CLI receipt database fingerprint",
            ),
            "crypto_probe_status": _public_cli_enum(
                internal["crypto_probe_status"],
                frozenset({"performed", "not_applicable_empty"}),
                "recovery CLI receipt crypto probe status",
            ),
            "crypto_probe_sha256": _public_cli_sha256(
                internal["crypto_probe_sha256"],
                "recovery CLI receipt crypto probe digest",
            ),
            "restored_at": _public_cli_timestamp(
                internal["restored_at"],
                "recovery CLI receipt restored_at",
            ),
            "approved_by": [],
            "approved_at": None,
        }
    elif action in {"start-recovery", "adopt-recovery", "resume-recovery"}:
        internal = _exact_object(
            value,
            _RECOVERY_STATE_FIELDS,
            "recovery CLI internal state",
        )
        probe_status = internal["crypto_probe_status"]
        public = {
            "schema_version": _public_cli_schema_version(
                internal["schema_version"],
                "recovery CLI state schema version",
            ),
            "status": _public_cli_enum(
                internal["status"],
                frozenset({"running", "succeeded", "failed", "recovery_required"}),
                "recovery CLI state status",
            ),
            "phase": _public_cli_enum(
                internal["phase"],
                _RECOVERY_CLI_PHASES,
                "recovery CLI state phase",
            ),
            "release_id": _public_cli_safe_id(
                internal["release_id"],
                "recovery CLI state release id",
            ),
            "commit": _public_cli_commit(
                internal["commit"],
                "recovery CLI state commit",
            ),
            "manifest_sha256": _public_cli_sha256(
                internal["manifest_sha256"],
                "recovery CLI state manifest digest",
            ),
            "production_topology": _public_recovery_topology(internal["production_topology"]),
            "migration_head": _public_cli_migration(
                internal["migration_head"],
                "recovery CLI state migration head",
            ),
            "snapshot_id": _public_cli_safe_id(
                internal["snapshot_id"],
                "recovery CLI state snapshot id",
            ),
            "snapshot_manifest_sha256": _public_cli_sha256(
                internal["snapshot_manifest_sha256"],
                "recovery CLI state snapshot manifest digest",
            ),
            "snapshot_database_sha256": _public_cli_sha256(
                internal["snapshot_database_sha256"],
                "recovery CLI state snapshot database digest",
            ),
            "recovery_crypto_generation_id": _public_cli_safe_id(
                internal["recovery_crypto_generation_id"],
                "recovery CLI state crypto generation id",
            ),
            "restore_receipt_sha256": _public_cli_optional_sha256(
                internal["restore_receipt_sha256"],
                "recovery CLI state restore receipt digest",
            ),
            "live_database_fingerprint_sha256": _public_cli_optional_sha256(
                internal["live_database_fingerprint_sha256"],
                "recovery CLI state database fingerprint",
            ),
            "crypto_probe_status": (
                None
                if probe_status is None
                else _public_cli_enum(
                    probe_status,
                    frozenset({"performed", "not_applicable_empty"}),
                    "recovery CLI state crypto probe status",
                )
            ),
            "crypto_probe_sha256": _public_cli_optional_sha256(
                internal["crypto_probe_sha256"],
                "recovery CLI state crypto probe digest",
            ),
            "gap_fence_sha256": _public_cli_optional_sha256(
                internal["gap_fence_sha256"],
                "recovery CLI state gap fence digest",
            ),
            "recovery_watermark_sha256": _public_cli_optional_sha256(
                internal["recovery_watermark_sha256"],
                "recovery CLI state watermark digest",
            ),
            "started_at": _public_cli_timestamp(
                internal["started_at"],
                "recovery CLI state started_at",
            ),
            "updated_at": _public_cli_timestamp(
                internal["updated_at"],
                "recovery CLI state updated_at",
            ),
            "failure_type": _public_cli_optional_safe_id(
                internal["failure_type"],
                "recovery CLI state failure type",
            ),
        }
    else:
        raise ReleaseManagerError("recovery CLI result action is invalid")
    return json.dumps(public, sort_keys=True, allow_nan=False)


class _ReleaseRecoveryMixin:
    """灾难恢复围栏建立、数据库指纹观测、双人回执收养与有序恢复。"""

    @property
    def _recovery_state_path(self) -> Path:
        return self.release_root / _RECOVERY_STATE_NAME

    def _read_recovery_state(self) -> dict[str, Any] | None:
        try:
            self._recovery_state_path.lstat()
        except FileNotFoundError:
            return None
        state = _exact_object(
            _read_json(self._recovery_state_path, "production recovery state"),
            _RECOVERY_STATE_FIELDS,
            "production recovery state",
        )
        if (
            state["schema_version"] != 1
            or state["status"] not in {"running", "succeeded", "failed", "recovery_required"}
            or state["phase"]
            not in {
                "validated",
                "data_starting",
                "data_started",
                "observed",
                "adopted",
                "api_started",
                "callback_started",
                "workers_started",
                "outbox_started",
                "beat_started",
                "succeeded",
                "failed",
            }
            or type(state["production_topology"]) is not dict
            or any(
                type(state[field]) is not str
                for field in (
                    "release_id",
                    "commit",
                    "manifest_sha256",
                    "migration_head",
                    "snapshot_id",
                    "snapshot_manifest_sha256",
                    "snapshot_database_sha256",
                    "recovery_crypto_generation_id",
                    "backup_passphrase_generation_id",
                    "runtime_secrets_target",
                    "started_at",
                    "updated_at",
                )
            )
            or (state["failure_type"] is not None and type(state["failure_type"]) is not str)
            or (
                state["gap_fence_sha256"] is not None and type(state["gap_fence_sha256"]) is not str
            )
            or (
                state["recovery_watermark_sha256"] is not None
                and type(state["recovery_watermark_sha256"]) is not str
            )
            or (
                state["restore_receipt_sha256"] is not None
                and type(state["restore_receipt_sha256"]) is not str
            )
            or (
                state["live_database_fingerprint_sha256"] is not None
                and type(state["live_database_fingerprint_sha256"]) is not str
            )
            or (
                state["crypto_probe_status"] is not None
                and state["crypto_probe_status"] not in {"performed", "not_applicable_empty"}
            )
            or (
                state["crypto_probe_sha256"] is not None
                and type(state["crypto_probe_sha256"]) is not str
            )
        ):
            raise ReleaseManagerError("production recovery state is invalid")
        _safe_id(state["release_id"], "recovery release id")
        _safe_id(state["snapshot_id"], "recovery snapshot id")
        if re.fullmatch(r"[0-9a-f]{40}", state["commit"]) is None:
            raise ReleaseManagerError("production recovery state is invalid")
        for field in (
            "manifest_sha256",
            "snapshot_manifest_sha256",
            "snapshot_database_sha256",
        ):
            self._validate_evidence_digest(state[field], "production recovery state")
        for field in (
            "gap_fence_sha256",
            "recovery_watermark_sha256",
            "restore_receipt_sha256",
            "live_database_fingerprint_sha256",
            "crypto_probe_sha256",
        ):
            if state[field] is not None:
                self._validate_evidence_digest(state[field], "production recovery state")
        if _MIGRATION_RE.fullmatch(state["migration_head"]) is None:
            raise ReleaseManagerError("production recovery state is invalid")
        _parse_utc(state["started_at"], "recovery started_at")
        _parse_utc(state["updated_at"], "recovery updated_at")
        return state

    def _write_recovery_state(self, state: Mapping[str, object]) -> None:
        rendered = (json.dumps(state, sort_keys=True, separators=(",", ":")) + "\n").encode()
        ReleaseStore._atomic_write(self._recovery_state_path, rendered)

    def _checkpoint_recovery_state(
        self,
        state: Mapping[str, object],
        *,
        status: Literal["running", "succeeded", "failed", "recovery_required"],
        phase: str,
        failure_type: str | None = None,
    ) -> dict[str, object]:
        updated = {
            **state,
            "status": status,
            "phase": phase,
            "failure_type": failure_type,
            "updated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        self._write_recovery_state(updated)
        return updated

    @staticmethod
    def _validate_evidence_digest(value: str, context: str) -> str:
        if _REPORT_HASH_RE.fullmatch(value) is None:
            raise ReleaseManagerError(f"{context} digest is invalid")
        return value

    @staticmethod
    def _validate_runtime_secrets_target(value: str) -> str:
        if _RUNTIME_SECRETS_TARGET_RE.fullmatch(value) is None:
            raise ReleaseManagerError("recovery runtime secrets target is invalid")
        return value

    @staticmethod
    def _validate_recovery_evidence_path(path: Path, context: str) -> None:
        if not path.is_absolute() or path.name in {"", ".", ".."}:
            raise ReleaseManagerError(f"{context} path is invalid")
        _safe_id(path.name, f"{context} filename")
        _validate_staging_directory(path.parent, os.geteuid())

    def _validate_recovery_snapshot(
        self,
        path: Path,
        expected_sha256: str,
        manifest: ReleaseManifest,
    ) -> dict[str, object]:
        """重新校验完整快照闭包，并绑定恢复 commit、schema 与当前 env。"""

        self._validate_recovery_evidence_path(path, "recovery snapshot manifest")
        if path.name != "manifest.json":
            raise ReleaseManagerError("recovery snapshot manifest filename is invalid")
        expected_sha256 = self._validate_evidence_digest(
            expected_sha256,
            "recovery snapshot manifest",
        )
        raw = _read_safe_bytes(
            path,
            expected_uid=os.geteuid(),
            expected_mode=0o600,
            maximum=_MAX_JSON_BYTES,
        )
        if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha256):
            raise ReleaseManagerError("recovery snapshot manifest digest does not match")
        snapshot = _exact_object(
            _parse_json_bytes(raw, "recovery snapshot manifest"),
            _RECOVERY_SNAPSHOT_FIELDS,
            "recovery snapshot manifest",
        )
        if (
            snapshot["schema_version"] != 1
            or snapshot["secrets_included"] is not False
            or snapshot["git_commit"] != manifest.commit
            or snapshot["alembic_version"] != manifest.migration_target
            or snapshot["database"] != "sms"
        ):
            raise ReleaseManagerError("recovery snapshot manifest is not bound")
        snapshot_id = _safe_id(snapshot["snapshot_id"], "recovery snapshot id")
        recovery_crypto_generation_id = _safe_id(
            snapshot["recovery_crypto_generation_id"],
            "recovery crypto generation id",
        )
        backup_passphrase_generation_id = _safe_id(
            snapshot["backup_passphrase_generation_id"],
            "backup passphrase generation id",
        )
        created_at = _parse_utc(snapshot["created_at"], "recovery snapshot created_at")
        now = datetime.now(UTC)
        if created_at > now or (now - created_at).total_seconds() > 35 * 24 * 60 * 60:
            raise ReleaseManagerError("recovery snapshot is future-dated or beyond retention")
        files = _exact_object(
            snapshot["files"],
            frozenset({"database", "repository_archive", "environment"}),
            "recovery snapshot files",
        )
        expected_entries = {"manifest.json", "SHA256SUMS"}
        checksum_lines = {f"{expected_sha256}  manifest.json"}
        verified: dict[str, dict[str, object]] = {}
        try:
            for label in ("database", "repository_archive", "environment"):
                item = _exact_object(
                    files[label],
                    _RECOVERY_SNAPSHOT_FILE_FIELDS,
                    "recovery snapshot file",
                )
                name = _safe_id(item["name"], "recovery snapshot filename")
                if name in expected_entries:
                    raise ReleaseManagerError("recovery snapshot filenames are not unique")
                digest = item["sha256"]
                size = item["size"]
                if (
                    type(digest) is not str
                    or _REPORT_HASH_RE.fullmatch(digest) is None
                    or type(size) is not int
                    or size <= 0
                ):
                    raise ReleaseManagerError("recovery snapshot file metadata is invalid")
                candidate = path.parent / name
                info = candidate.lstat()
                if (
                    stat.S_ISLNK(info.st_mode)
                    or not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_size != size
                    or not hmac.compare_digest(_hash_file(candidate), digest)
                ):
                    raise ReleaseManagerError("recovery snapshot file verification failed")
                expected_entries.add(name)
                checksum_lines.add(f"{digest}  {name}")
                verified[label] = {"name": name, "sha256": digest, "size": size}
            checksum_path = path.parent / "SHA256SUMS"
            checksum_info = checksum_path.lstat()
            if (
                stat.S_ISLNK(checksum_info.st_mode)
                or not stat.S_ISREG(checksum_info.st_mode)
                or checksum_info.st_uid != os.geteuid()
                or stat.S_IMODE(checksum_info.st_mode) != 0o600
            ):
                raise ReleaseManagerError("recovery snapshot checksum file is unsafe")
            checksum_raw = _read_safe_bytes(
                checksum_path,
                expected_uid=os.geteuid(),
                expected_mode=0o600,
                maximum=_MAX_JSON_BYTES,
            )
            try:
                observed_checksum_lines = checksum_raw.decode("ascii").splitlines()
            except UnicodeError as exc:
                raise ReleaseManagerError("recovery snapshot checksum file is invalid") from exc
            if (
                len(observed_checksum_lines) != len(checksum_lines)
                or set(observed_checksum_lines) != checksum_lines
            ):
                raise ReleaseManagerError("recovery snapshot checksum inventory does not match")
            entries = list(os.scandir(path.parent))
            if {entry.name for entry in entries} != expected_entries:
                raise ReleaseManagerError("recovery snapshot is not a closed file set")
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if entry.is_symlink() or not stat.S_ISREG(info.st_mode):
                    raise ReleaseManagerError("recovery snapshot contains an unsafe path")
        except OSError as exc:
            raise ReleaseManagerError("recovery snapshot is unavailable or unsafe") from exc

        environment = verified["environment"]
        if not hmac.compare_digest(
            hashlib.sha256(self._read_environment_bytes()).hexdigest(),
            cast(str, environment["sha256"]),
        ):
            raise ReleaseManagerError("recovery snapshot environment has drifted")
        return {
            "snapshot_id": snapshot_id,
            "created_at": created_at,
            "manifest_sha256": expected_sha256,
            "database_sha256": verified["database"]["sha256"],
            "recovery_crypto_generation_id": recovery_crypto_generation_id,
            "backup_passphrase_generation_id": backup_passphrase_generation_id,
        }

    def _validate_gap_fence_evidence(
        self,
        path: Path,
        expected_sha256: str,
        manifest: ReleaseManifest,
        snapshot: Mapping[str, object],
        recovery_started_at: str,
    ) -> str:
        """验证缺口围栏已双人批准，且未知结果继续禁止自动重发。"""

        self._validate_recovery_evidence_path(path, "recovery gap-fence evidence")
        expected_sha256 = self._validate_evidence_digest(
            expected_sha256,
            "recovery gap-fence evidence",
        )
        raw = _read_safe_bytes(
            path,
            expected_uid=os.geteuid(),
            expected_mode=0o600,
            maximum=_MAX_JSON_BYTES,
        )
        if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha256):
            raise ReleaseManagerError("recovery gap-fence evidence digest does not match")
        evidence = _exact_object(
            _parse_json_bytes(raw, "recovery gap-fence evidence"),
            _RECOVERY_GAP_FENCE_FIELDS,
            "recovery gap-fence evidence",
        )
        if (
            evidence["schema_version"] != 1
            or evidence["record_type"] != "production_recovery_gap_fence"
            or evidence["status"] != "approved"
            or evidence["snapshot_id"] != snapshot["snapshot_id"]
            or evidence["snapshot_manifest_sha256"] != snapshot["manifest_sha256"]
            or evidence["git_commit"] != manifest.commit
            or evidence["migration_head"] != manifest.migration_target
            or any(
                evidence[field] is not True
                for field in (
                    "old_primary_isolated",
                    "upstream_retries_frozen",
                    "unknown_results_blocked",
                    "automatic_resend_forbidden",
                )
            )
        ):
            raise ReleaseManagerError("recovery gap-fence evidence is not approved and bound")
        reviewers = evidence["approved_by"]
        if type(reviewers) is not list or len(reviewers) != 2:
            raise ReleaseManagerError("recovery gap-fence requires two reviewers")
        validated_reviewers = [
            _safe_id(reviewer, "recovery gap-fence reviewer") for reviewer in reviewers
        ]
        if len(set(validated_reviewers)) != 2:
            raise ReleaseManagerError("recovery gap-fence requires two distinct reviewers")
        counts: list[int] = []
        for field in (
            "upstream_request_count",
            "vendor_accepted_or_sent_count",
            "vendor_not_accepted_count",
            "vendor_unknown_count",
        ):
            value = evidence[field]
            if type(value) is not int or value < 0:
                raise ReleaseManagerError("recovery gap-fence counts are invalid")
            counts.append(value)
        if counts[0] != sum(counts[1:]):
            raise ReleaseManagerError("recovery gap-fence counts do not reconcile")
        started = _parse_utc(evidence["window_started_at"], "gap-fence window start")
        ended = _parse_utc(evidence["window_ended_at"], "gap-fence window end")
        approved = _parse_utc(evidence["approved_at"], "gap-fence approval")
        recovery_started = _parse_utc(
            recovery_started_at,
            "recovery started_at",
        )
        now = datetime.now(UTC)
        if (
            started != snapshot["created_at"]
            or not started <= ended <= approved <= now
            or (ended - started).total_seconds() > 24 * 60 * 60
            or approved < recovery_started
        ):
            raise ReleaseManagerError("recovery gap-fence timestamps are not bound")
        return expected_sha256

    def _recovery_live_database_fingerprint(self) -> str:
        """读取无 PII 的生产库身份与事实表水位，绑定实际恢复库而非文件声明。"""

        query = (
            "SELECT json_build_object("
            "'database',current_database(),"
            "'database_oid',(SELECT oid::text FROM pg_database WHERE datname=current_database()),"
            "'migration_head',(SELECT version_num FROM alembic_version),"
            "'batch_rows',(SELECT count(*) FROM sms_batch),"
            "'chunk_rows',(SELECT count(*) FROM sms_chunk),"
            "'outbox_rows',(SELECT count(*) FROM outbox_event),"
            "'max_batch_id',COALESCE((SELECT max(id) FROM sms_batch),0),"
            "'max_chunk_id',COALESCE((SELECT max(id) FROM sms_chunk),0)"
            ")::text"
        )
        probe = (
            "exec psql --no-psqlrc --set=ON_ERROR_STOP=1 --tuples-only --no-align "
            '--username "$POSTGRES_USER" --dbname "$POSTGRES_DB" '
            f'--command "{query}"'
        )
        raw = self._line(
            self._run(
                self._compose() + ["exec", "-T", "postgres", "sh", "-ec", probe],
                "recovery live database fingerprint",
            ),
            "recovery live database fingerprint",
        )
        try:
            value = json.loads(raw, object_pairs_hook=_reject_duplicate_keys)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ReleaseManagerError("recovery live database fingerprint is invalid") from exc
        fields = frozenset(
            {
                "database",
                "database_oid",
                "migration_head",
                "batch_rows",
                "chunk_rows",
                "outbox_rows",
                "max_batch_id",
                "max_chunk_id",
            }
        )
        fingerprint = _exact_object(value, fields, "recovery live database fingerprint")
        if (
            fingerprint["database"] != "sms"
            or type(fingerprint["database_oid"]) is not str
            or not fingerprint["database_oid"].isdigit()
            or type(fingerprint["migration_head"]) is not str
            or _MIGRATION_RE.fullmatch(fingerprint["migration_head"]) is None
            or any(
                type(fingerprint[field]) is not int or fingerprint[field] < 0
                for field in fields - {"database", "database_oid", "migration_head"}
            )
        ):
            raise ReleaseManagerError("recovery live database fingerprint is invalid")
        canonical = json.dumps(fingerprint, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(canonical).hexdigest()

    def _recovery_crypto_probe(self) -> tuple[str, str]:
        """用当前绑定密钥包只读验证审计 key 与历史密文，输出仅含计数。"""

        result = self._run(
            self._compose()
            + [
                "run",
                "--rm",
                "--no-deps",
                "migrate",
                "python",
                "-m",
                "scripts_support.recovery_crypto_probe",
            ],
            "recovery crypto generation probe",
        )
        if len(result.stdout.encode()) > 8192:
            raise ReleaseManagerError("recovery crypto probe result is invalid")
        try:
            value = json.loads(result.stdout, object_pairs_hook=_reject_duplicate_keys)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ReleaseManagerError("recovery crypto probe result is invalid") from exc
        status = self._validate_restore_crypto_probe_receipt(
            value,
            "recovery crypto probe",
        )
        canonical = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        return status, hashlib.sha256(canonical).hexdigest()

    def _validate_recovery_restore_receipt(
        self,
        path: Path,
        expected_sha256: str,
        manifest: ReleaseManifest,
        snapshot: Mapping[str, object],
        live_fingerprint_sha256: str,
        crypto_probe_status: str,
        crypto_probe_sha256: str,
        recovery_started_at: str,
    ) -> str:
        """验证人工批准的实际恢复回执与机器读取的生产库指纹完全一致。"""

        self._validate_recovery_evidence_path(path, "recovery restore receipt")
        expected_sha256 = self._validate_evidence_digest(
            expected_sha256,
            "recovery restore receipt",
        )
        raw = _read_safe_bytes(
            path,
            expected_uid=os.geteuid(),
            expected_mode=0o600,
            maximum=_MAX_JSON_BYTES,
        )
        if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha256):
            raise ReleaseManagerError("recovery restore receipt digest does not match")
        receipt = _exact_object(
            _parse_json_bytes(raw, "recovery restore receipt"),
            _RECOVERY_RESTORE_RECEIPT_FIELDS,
            "recovery restore receipt",
        )
        if (
            receipt["schema_version"] != 1
            or receipt["record_type"] != "production_recovery_restore_receipt"
            or receipt["status"] != "approved"
            or receipt["snapshot_id"] != snapshot["snapshot_id"]
            or receipt["snapshot_manifest_sha256"] != snapshot["manifest_sha256"]
            or receipt["snapshot_database_sha256"] != snapshot["database_sha256"]
            or receipt["git_commit"] != manifest.commit
            or receipt["migration_head"] != manifest.migration_target
            or receipt["database"] != "sms"
            or receipt["recovery_crypto_generation_id"] != snapshot["recovery_crypto_generation_id"]
            or receipt["backup_passphrase_generation_id"]
            != snapshot["backup_passphrase_generation_id"]
            or type(receipt["live_database_fingerprint_sha256"]) is not str
            or not hmac.compare_digest(
                receipt["live_database_fingerprint_sha256"],
                live_fingerprint_sha256,
            )
            or receipt["crypto_probe_status"] != crypto_probe_status
            or type(receipt["crypto_probe_sha256"]) is not str
            or not hmac.compare_digest(
                receipt["crypto_probe_sha256"],
                crypto_probe_sha256,
            )
        ):
            raise ReleaseManagerError("recovery restore receipt is not approved and bound")
        reviewers = receipt["approved_by"]
        if type(reviewers) is not list or len(reviewers) != 2:
            raise ReleaseManagerError("recovery restore receipt requires two reviewers")
        reviewers = [_safe_id(item, "recovery restore reviewer") for item in reviewers]
        if len(set(reviewers)) != 2:
            raise ReleaseManagerError("recovery restore receipt requires distinct reviewers")
        restored_at = _parse_utc(receipt["restored_at"], "recovery restored_at")
        approved_at = _parse_utc(receipt["approved_at"], "recovery restore approved_at")
        recovery_started = _parse_utc(
            recovery_started_at,
            "recovery started_at",
        )
        now = datetime.now(UTC)
        snapshot_created_at = cast(datetime, snapshot["created_at"])
        if (
            not snapshot_created_at <= restored_at <= approved_at <= now
            or restored_at < recovery_started
        ):
            raise ReleaseManagerError("recovery restore receipt timestamps are invalid")
        return expected_sha256

    def _assert_recovery_services_stopped(self, services: Sequence[str]) -> None:
        compose = self._compose()
        for service in services:
            if service not in _BOOTSTRAP_CONTAINMENT_SERVICES:
                raise ReleaseManagerError("recovery containment selection is invalid")
            observed = self.runner.run(compose + ["ps", "-q", service], cwd=self.root)
            if observed.returncode != 0 or observed.stdout.strip():
                raise ReleaseManagerError("recovery consumer and outbound fence is not closed")

    def _assert_recovery_consumers_stopped(self) -> None:
        self._assert_recovery_services_stopped(_BOOTSTRAP_CONTAINMENT_SERVICES)

    def _contain_recovery_consumers(self) -> None:
        compose = self._compose()
        self._run(
            compose + ["stop", *_BOOTSTRAP_CONTAINMENT_SERVICES],
            "production recovery consumer containment",
        )
        self._assert_recovery_consumers_stopped()

    def _record_recovery_failure(
        self,
        state: Mapping[str, object],
        exc: Exception,
        *,
        store: ReleaseStore | None = None,
    ) -> ReleaseManagerError:
        """任何已建围栏后的异常都先围堵并持久化可读失败状态。"""

        containment_error: Exception | None = None
        try:
            self._contain_recovery_consumers()
        except Exception as failure:
            containment_error = failure
        store_state: object = None
        if store is not None:
            with suppress(Exception):
                store_state = store.read_state().get("state")
            if store_state == ReleaseState.ACTIVATING.value:
                with suppress(Exception):
                    store.transition(
                        ReleaseState.ACTIVATING,
                        ReleaseState.RECOVERY_REQUIRED,
                        recovery_failure_type=type(exc).__name__,
                    )
        critical = (
            containment_error is not None
            or store_state in {ReleaseState.ACTIVATING.value, ReleaseState.SUCCEEDED.value}
            or state.get("status") == "succeeded"
        )
        with suppress(Exception):
            self._checkpoint_recovery_state(
                state,
                status="recovery_required" if critical else "failed",
                phase="failed",
                failure_type=(
                    "RecoveryContainmentFailed"
                    if containment_error is not None
                    else type(exc).__name__
                ),
            )
        if containment_error is not None:
            return ReleaseManagerError("recovery containment failed; recovery_required")
        if isinstance(exc, ReleaseManagerError):
            return exc
        return ReleaseManagerError("recovery operation failed")

    def _recovery_watermark(self) -> dict[str, object]:
        """在消费面停止时读取不含 PII 的发送/outbox 稳定水位。"""

        query = (
            "SELECT json_build_object("
            "'batch_queued',(SELECT count(*) FROM sms_batch WHERE status='queued'),"
            "'batch_sending',(SELECT count(*) FROM sms_batch WHERE status='sending'),"
            "'chunk_pending',(SELECT count(*) FROM sms_chunk WHERE status='pending'),"
            "'submitting',(SELECT count(*) FROM sms_chunk WHERE status='submitting'),"
            "'retrying',(SELECT count(*) FROM sms_chunk WHERE status='retrying'),"
            "'submitted',(SELECT count(*) FROM sms_chunk WHERE status='submitted'),"
            "'uncertain',(SELECT count(*) FROM sms_chunk WHERE status='uncertain'),"
            "'max_chunk_id',COALESCE((SELECT max(id) FROM sms_chunk),0),"
            "'outbox_pending',(SELECT count(*) FROM outbox_event WHERE state='pending'),"
            "'outbox_leased',(SELECT count(*) FROM outbox_event WHERE state='leased'),"
            "'outbox_processing',(SELECT count(*) FROM outbox_event WHERE state='processing'),"
            "'max_outbox_created_at',COALESCE("
            "(SELECT max(created_at)::text FROM outbox_event),'')"
            ")::text"
        )
        probe = (
            "exec psql --no-psqlrc --set=ON_ERROR_STOP=1 --tuples-only --no-align "
            '--username "$POSTGRES_USER" --dbname "$POSTGRES_DB" '
            f'--command "{query}"'
        )
        raw = self._line(
            self._run(
                self._compose() + ["exec", "-T", "postgres", "sh", "-ec", probe],
                "recovery stable watermark observation",
            ),
            "recovery stable watermark observation",
        )
        try:
            value = json.loads(raw, object_pairs_hook=_reject_duplicate_keys)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ReleaseManagerError("recovery stable watermark is invalid") from exc
        fields = frozenset(
            {
                "submitting",
                "retrying",
                "submitted",
                "uncertain",
                "batch_queued",
                "batch_sending",
                "chunk_pending",
                "max_chunk_id",
                "outbox_pending",
                "outbox_leased",
                "outbox_processing",
                "max_outbox_created_at",
            }
        )
        watermark = _exact_object(value, fields, "recovery stable watermark")
        for field in fields - {"max_outbox_created_at"}:
            if type(watermark[field]) is not int or watermark[field] < 0:
                raise ReleaseManagerError("recovery stable watermark is invalid")
        if type(watermark["max_outbox_created_at"]) is not str:
            raise ReleaseManagerError("recovery stable watermark is invalid")
        in_flight_fields = (
            "submitting",
            "retrying",
            "outbox_leased",
            "outbox_processing",
        )
        if any(watermark[field] != 0 for field in in_flight_fields):
            raise ReleaseManagerError("recovery runtime has in-flight sending work")
        return cast(dict[str, object], watermark)

    def _stored_recovery_watermark(
        self,
        store: ReleaseStore,
        expected_sha256: str,
    ) -> dict[str, object]:
        raw = _read_safe_bytes(
            store.release_dir / "artifacts" / "recovery-watermark.json",
            expected_uid=os.geteuid(),
            expected_mode=0o600,
            maximum=_MAX_JSON_BYTES,
        )
        if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha256):
            raise ReleaseManagerError("stored recovery watermark receipt has drifted")
        receipt = _exact_object(
            _parse_json_bytes(raw, "recovery watermark receipt"),
            frozenset({"schema_version", "captured_at", "values"}),
            "recovery watermark receipt",
        )
        if receipt["schema_version"] != 1:
            raise ReleaseManagerError("stored recovery watermark receipt is invalid")
        _parse_utc(receipt["captured_at"], "recovery watermark captured_at")
        if type(receipt["values"]) is not dict:
            raise ReleaseManagerError("stored recovery watermark receipt is invalid")
        return cast(dict[str, object], receipt["values"])

    def start_recovery(
        self,
        manifest_path: Path,
        *,
        snapshot_manifest_path: Path,
        snapshot_manifest_sha256: str,
        runtime_secrets_target: str,
        confirmed_recovered_host: bool,
    ) -> dict[str, object]:
        """建立持久恢复围栏，停止消费面后只启动四个数据服务。"""

        if self.mode != "production" or not confirmed_recovered_host:
            raise ReleaseManagerError(
                "recovery start requires explicit recovered-host confirmation"
            )
        try:
            ReleaseStore._validate_directory(self.release_root)
            if self._read_bootstrap_state() is not None:
                raise ReleaseManagerError("recovery start refuses an initialized release host")
            entries = {entry.name for entry in os.scandir(self.release_root)}
            manifest, manifest_bytes, staging_files = _validate_staging_bundle(
                manifest_path,
                self._staging_uid(),
            )
            allowed_entries = {_RECOVERY_STATE_NAME}
            if manifest.image_source == OFFLINE_IMAGE_SOURCE:
                allowed_entries.add(manifest.release_id)
            if entries - allowed_entries:
                raise ReleaseManagerError("recovery start release root is not isolated")
            if (
                manifest.mode != "production"
                or any(image.changed for image in manifest.images.values())
                or manifest.migration_from != manifest.migration_target
                or manifest.migration_compatibility is not MigrationCompatibility.NONE
            ):
                raise ReleaseManagerError("recovery start requires a production no-delta manifest")
            self._verify_offline_manifest_signature(
                manifest,
                manifest_path,
                manifest_path.parent,
                expected_uid=self._staging_uid(),
            )
            topology = self._production_topology()
            refs = self._root_env_refs()
            if refs != {name: manifest.images[name].ref for name in _IMAGE_NAMES}:
                raise ReleaseManagerError("recovery start root env does not match manifest")
            self._validate_git(manifest)
            self._validate_migration_direction(manifest)
            evidence_root = manifest_path.parent
            recovery_store: ReleaseStore | None = None
            if manifest.image_source == OFFLINE_IMAGE_SOURCE:
                recovery_store = ReleaseStore(self.release_root, manifest.release_id)
                self._freeze_bootstrap_bundle(
                    manifest_path,
                    manifest_bytes,
                    staging_files,
                    recovery_store,
                )
                evidence_root = recovery_store.release_dir / "artifacts"
            previous_store = self._active_store
            try:
                self._active_store = recovery_store
                if recovery_store is not None:
                    self._verify_offline_manifest_signature(
                        manifest,
                        recovery_store.release_dir / "manifest.json",
                        evidence_root,
                        expected_uid=os.geteuid(),
                    )
                gate_kind, _ = self._validate_release_evidence(
                    manifest,
                    evidence_root,
                )
                if gate_kind != "release":
                    raise ReleaseManagerError("recovery start requires release evidence")
                if self._validate_data_evidence(manifest, evidence_root) is not None:
                    raise ReleaseManagerError("recovery start cannot replace data images")
                self._validate_backup_evidence(manifest, evidence_root)
                self._target_images(manifest, evidence_root)
            finally:
                self._active_store = previous_store
            snapshot = self._validate_recovery_snapshot(
                snapshot_manifest_path,
                snapshot_manifest_sha256,
                manifest,
            )
            manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
            runtime_secrets_target = self._validate_runtime_secrets_target(runtime_secrets_target)
            now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            expected: dict[str, object] = {
                "schema_version": 1,
                "status": "running",
                "phase": "validated",
                "release_id": manifest.release_id,
                "commit": manifest.commit,
                "manifest_sha256": manifest_sha256,
                "production_topology": topology,
                "runtime_secrets_target": runtime_secrets_target,
                "migration_head": manifest.migration_target,
                "snapshot_id": snapshot["snapshot_id"],
                "snapshot_manifest_sha256": snapshot["manifest_sha256"],
                "snapshot_database_sha256": snapshot["database_sha256"],
                "recovery_crypto_generation_id": snapshot["recovery_crypto_generation_id"],
                "backup_passphrase_generation_id": snapshot["backup_passphrase_generation_id"],
                "restore_receipt_sha256": None,
                "live_database_fingerprint_sha256": None,
                "crypto_probe_status": None,
                "crypto_probe_sha256": None,
                "gap_fence_sha256": None,
                "recovery_watermark_sha256": None,
                "started_at": now,
                "updated_at": now,
                "failure_type": None,
            }
            state = self._read_recovery_state()
            if state is None:
                if entries:
                    raise ReleaseManagerError("recovery start state is unavailable")
                self._write_recovery_state(expected)
                state = expected
            else:
                stable = set(_RECOVERY_STATE_FIELDS) - {
                    "status",
                    "phase",
                    "started_at",
                    "updated_at",
                    "failure_type",
                }
                if any(state[field] != expected[field] for field in stable):
                    raise ReleaseManagerError("recovery start state has drifted")
                if state["status"] != "running":
                    raise ReleaseManagerError("recovery start state requires manual recovery")

            phase = cast(str, state["phase"])
            if phase not in {"validated", "data_starting", "data_started"}:
                raise ReleaseManagerError("recovery data start order is invalid")
            state = self._checkpoint_recovery_state(
                state,
                status="running",
                phase="data_starting",
            )
            try:
                self._contain_recovery_consumers()
                self._run(
                    self._compose()
                    + [
                        "up",
                        "--no-build",
                        "-d",
                        "--no-deps",
                        "--wait",
                        "--wait-timeout",
                        "120",
                        "postgres",
                        "redis",
                        "redis-auth",
                        "redis-control",
                    ],
                    "production recovery data start",
                )
            except Exception as exc:
                raise self._record_recovery_failure(state, exc) from exc
            self._assert_recovery_consumers_stopped()
            self._current_runtime(
                refs,
                ("postgres", "redis", "redis-auth", "redis-control"),
            )
            return self._checkpoint_recovery_state(
                state,
                status="running",
                phase="data_started",
            )
        except ReleaseManagerError as exc:
            try:
                current_recovery = self._read_recovery_state()
            except (ReleaseManagerError, OSError):
                current_recovery = None
            if current_recovery is not None and current_recovery.get("status") in {
                "running",
                "succeeded",
            }:
                raise self._record_recovery_failure(current_recovery, exc) from exc
            raise
        except ReleaseStoreError as exc:
            raise ReleaseManagerError("recovery start state is unavailable") from exc
        except OSError as exc:
            raise ReleaseManagerError("recovery start evidence is unavailable") from exc

    def observe_recovery(
        self,
        manifest_path: Path,
        *,
        snapshot_manifest_path: Path,
        snapshot_manifest_sha256: str,
        output_path: Path,
        runtime_secrets_target: str,
        confirmed_recovered_host: bool,
    ) -> dict[str, object]:
        """在持久围栏内生成无 PII 的实际恢复回执待批模板。"""

        if self.mode != "production" or not confirmed_recovered_host:
            raise ReleaseManagerError(
                "recovery observation requires explicit recovered-host confirmation"
            )
        try:
            ReleaseStore._validate_directory(self.release_root)
            recovery = self._read_recovery_state()
            if (
                recovery is None
                or recovery["status"] != "running"
                or recovery["phase"] != "data_started"
            ):
                raise ReleaseManagerError("recovery observation requires data_started")
            manifest, manifest_bytes, _ = _validate_staging_bundle(
                manifest_path,
                self._staging_uid(),
            )
            topology = self._production_topology()
            refs = self._root_env_refs()
            runtime_secrets_target = self._validate_runtime_secrets_target(runtime_secrets_target)
            if (
                manifest.mode != "production"
                or any(image.changed for image in manifest.images.values())
                or manifest.migration_from != manifest.migration_target
                or manifest.migration_compatibility is not MigrationCompatibility.NONE
                or hashlib.sha256(manifest_bytes).hexdigest() != recovery["manifest_sha256"]
                or manifest.release_id != recovery["release_id"]
                or manifest.commit != recovery["commit"]
                or manifest.migration_target != recovery["migration_head"]
                or topology != recovery["production_topology"]
                or runtime_secrets_target != recovery["runtime_secrets_target"]
                or refs != {name: manifest.images[name].ref for name in _IMAGE_NAMES}
            ):
                raise ReleaseManagerError("recovery observation binding has drifted")
            self._validate_git(manifest)
            self._assert_recovery_consumers_stopped()
            _, image_ids, _ = self._current_runtime(refs, _RECOVERY_DATA_SERVICES)
            if any(
                not hmac.compare_digest(manifest.images[name].image_id, image_id)
                for name, image_id in image_ids.items()
            ):
                raise ReleaseManagerError("recovery observation data images have drifted")
            if self._observed_migration_head() != manifest.migration_target:
                raise ReleaseManagerError("recovery observation migration has drifted")
            snapshot = self._validate_recovery_snapshot(
                snapshot_manifest_path,
                snapshot_manifest_sha256,
                manifest,
            )
            expected_snapshot = {
                "snapshot_id": recovery["snapshot_id"],
                "manifest_sha256": recovery["snapshot_manifest_sha256"],
                "database_sha256": recovery["snapshot_database_sha256"],
                "recovery_crypto_generation_id": recovery["recovery_crypto_generation_id"],
                "backup_passphrase_generation_id": recovery["backup_passphrase_generation_id"],
            }
            if any(snapshot[field] != value for field, value in expected_snapshot.items()):
                raise ReleaseManagerError("recovery observation snapshot has drifted")
            live_fingerprint = self._recovery_live_database_fingerprint()
            if not hmac.compare_digest(
                self._recovery_live_database_fingerprint(),
                live_fingerprint,
            ):
                raise ReleaseManagerError("recovery live database fingerprint is not stable")
            crypto_probe_status, crypto_probe_digest = self._recovery_crypto_probe()
            self._assert_recovery_consumers_stopped()
            self._validate_recovery_evidence_path(
                output_path,
                "recovery restore receipt output",
            )
            try:
                output_path.lstat()
            except FileNotFoundError:
                pass
            else:
                raise ReleaseManagerError("recovery restore receipt output already exists")
            now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            template: dict[str, object] = {
                "schema_version": 1,
                "record_type": "production_recovery_restore_receipt",
                "status": "pending_approval",
                "snapshot_id": snapshot["snapshot_id"],
                "snapshot_manifest_sha256": snapshot["manifest_sha256"],
                "snapshot_database_sha256": snapshot["database_sha256"],
                "git_commit": manifest.commit,
                "migration_head": manifest.migration_target,
                "database": "sms",
                "recovery_crypto_generation_id": snapshot["recovery_crypto_generation_id"],
                "backup_passphrase_generation_id": snapshot["backup_passphrase_generation_id"],
                "live_database_fingerprint_sha256": live_fingerprint,
                "crypto_probe_status": crypto_probe_status,
                "crypto_probe_sha256": crypto_probe_digest,
                "restored_at": now,
                "approved_by": [],
                "approved_at": None,
            }
            ReleaseStore._atomic_write(
                output_path,
                (json.dumps(template, sort_keys=True, separators=(",", ":")) + "\n").encode(),
            )
            self._checkpoint_recovery_state(
                {
                    **recovery,
                    "live_database_fingerprint_sha256": live_fingerprint,
                    "crypto_probe_status": crypto_probe_status,
                    "crypto_probe_sha256": crypto_probe_digest,
                },
                status="running",
                phase="observed",
            )
            return template
        except ReleaseManagerError as exc:
            try:
                current_recovery = self._read_recovery_state()
            except (ReleaseManagerError, OSError):
                current_recovery = None
            if current_recovery is not None and current_recovery.get("status") in {
                "running",
                "succeeded",
            }:
                raise self._record_recovery_failure(current_recovery, exc) from exc
            raise
        except ReleaseStoreError as exc:
            raise ReleaseManagerError("recovery observation state is unavailable") from exc
        except OSError as exc:
            raise ReleaseManagerError("recovery observation evidence is unavailable") from exc

    def adopt_recovery(
        self,
        manifest_path: Path,
        *,
        snapshot_manifest_path: Path,
        snapshot_manifest_sha256: str,
        restore_receipt_path: Path,
        restore_receipt_sha256: str,
        gap_fence_path: Path,
        gap_fence_sha256: str,
        runtime_secrets_target: str,
        confirmed_recovered_host: bool,
    ) -> dict[str, object]:
        """在数据层恢复完成且消费面仍关闭时封存 recovery baseline。"""

        if self.mode != "production" or not confirmed_recovered_host:
            raise ReleaseManagerError(
                "recovery baseline adoption requires explicit recovered-host confirmation"
            )
        try:
            ReleaseStore._validate_directory(self.release_root)
            if self._read_bootstrap_state() is not None:
                raise ReleaseManagerError("recovery adoption refuses an initialized release host")
            recovery = self._read_recovery_state()
            if (
                recovery is None
                or recovery["status"] != "running"
                or recovery["phase"] not in {"observed", "adopted"}
            ):
                raise ReleaseManagerError("recovery adoption requires observed evidence")
            manifest, manifest_bytes, staging_files = _validate_staging_bundle(
                manifest_path,
                self._staging_uid(),
            )
            manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
            if (
                manifest.mode != "production"
                or any(image.changed for image in manifest.images.values())
                or manifest.migration_from != manifest.migration_target
                or manifest.migration_compatibility is not MigrationCompatibility.NONE
            ):
                raise ReleaseManagerError(
                    "recovery baseline adoption requires a production no-delta manifest"
                )
            self._verify_offline_manifest_signature(
                manifest,
                manifest_path,
                manifest_path.parent,
                expected_uid=self._staging_uid(),
            )
            topology = self._production_topology()
            refs = self._root_env_refs()
            runtime_secrets_target = self._validate_runtime_secrets_target(runtime_secrets_target)
            target_refs = {name: manifest.images[name].ref for name in _IMAGE_NAMES}
            if refs != target_refs:
                raise ReleaseManagerError("recovery baseline root env does not match manifest")
            self._validate_git(manifest)
            self._validate_migration_direction(manifest)
            evidence_root = manifest_path.parent
            offline_store: ReleaseStore | None = None
            if manifest.image_source == OFFLINE_IMAGE_SOURCE:
                offline_store = ReleaseStore(self.release_root, manifest.release_id)
                self._freeze_bootstrap_bundle(
                    manifest_path,
                    manifest_bytes,
                    staging_files,
                    offline_store,
                )
                evidence_root = offline_store.release_dir / "artifacts"
            previous_store = self._active_store
            try:
                self._active_store = offline_store
                if offline_store is not None:
                    self._verify_offline_manifest_signature(
                        manifest,
                        offline_store.release_dir / "manifest.json",
                        evidence_root,
                        expected_uid=os.geteuid(),
                    )
                gate_kind, release_scan_performed = self._validate_release_evidence(
                    manifest,
                    evidence_root,
                )
                if gate_kind != "release":
                    raise ReleaseManagerError("recovery baseline requires release evidence")
                if self._validate_data_evidence(manifest, evidence_root) is not None:
                    raise ReleaseManagerError("recovery baseline cannot replace data images")
                self._validate_backup_evidence(manifest, evidence_root)
                target_ids = self._target_images(manifest, evidence_root)
            finally:
                self._active_store = previous_store
            self._assert_recovery_consumers_stopped()
            _, data_image_ids, _ = self._current_runtime(refs, _RECOVERY_DATA_SERVICES)
            if any(
                not hmac.compare_digest(target_ids[name], image_id)
                for name, image_id in data_image_ids.items()
            ):
                raise ReleaseManagerError("recovery data image IDs do not match manifest")
            migration_head = self._observed_migration_head()
            if migration_head != manifest.migration_target:
                raise ReleaseManagerError("recovery runtime migration has drifted")
            snapshot = self._validate_recovery_snapshot(
                snapshot_manifest_path,
                snapshot_manifest_sha256,
                manifest,
            )
            live_fingerprint = self._recovery_live_database_fingerprint()
            if not hmac.compare_digest(
                self._recovery_live_database_fingerprint(),
                live_fingerprint,
            ):
                raise ReleaseManagerError("recovery live database fingerprint is not stable")
            crypto_probe_status, crypto_probe_digest = self._recovery_crypto_probe()
            self._assert_recovery_consumers_stopped()
            restore_digest = self._validate_recovery_restore_receipt(
                restore_receipt_path,
                restore_receipt_sha256,
                manifest,
                snapshot,
                live_fingerprint,
                crypto_probe_status,
                crypto_probe_digest,
                cast(str, recovery["started_at"]),
            )
            gap_digest = self._validate_gap_fence_evidence(
                gap_fence_path,
                gap_fence_sha256,
                manifest,
                snapshot,
                cast(str, recovery["started_at"]),
            )
            entries = {entry.name for entry in os.scandir(self.release_root)}
            if entries not in (
                {_RECOVERY_STATE_NAME},
                {_RECOVERY_STATE_NAME, manifest.release_id},
            ):
                raise ReleaseManagerError("recovery baseline release root is not isolated")

            expected_recovery = {
                "release_id": manifest.release_id,
                "commit": manifest.commit,
                "manifest_sha256": manifest_sha256,
                "production_topology": topology,
                "runtime_secrets_target": runtime_secrets_target,
                "migration_head": migration_head,
                "snapshot_id": snapshot["snapshot_id"],
                "snapshot_manifest_sha256": snapshot["manifest_sha256"],
                "snapshot_database_sha256": snapshot["database_sha256"],
                "recovery_crypto_generation_id": snapshot["recovery_crypto_generation_id"],
                "backup_passphrase_generation_id": snapshot["backup_passphrase_generation_id"],
                "live_database_fingerprint_sha256": live_fingerprint,
                "crypto_probe_status": crypto_probe_status,
                "crypto_probe_sha256": crypto_probe_digest,
            }
            if any(recovery[field] != value for field, value in expected_recovery.items()):
                raise ReleaseManagerError("recovery adoption state binding has drifted")

            first_watermark = self._recovery_watermark()
            second_watermark = self._recovery_watermark()
            if first_watermark != second_watermark:
                raise ReleaseManagerError("recovery sending watermark is not stable")
            watermark_receipt = {
                "schema_version": 1,
                "captured_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "values": first_watermark,
            }
            watermark_bytes = (
                json.dumps(watermark_receipt, sort_keys=True, separators=(",", ":")) + "\n"
            ).encode()
            watermark_digest = hashlib.sha256(watermark_bytes).hexdigest()

            metadata: dict[str, object] = {
                "production_topology": topology,
                "runtime_secrets_target": runtime_secrets_target,
                "release_kind": "recovery_baseline",
                "release_gate_kind": gate_kind,
                "release_scan_performed": release_scan_performed,
                "control_smoke_only": False,
                "snapshot_id": snapshot["snapshot_id"],
                "snapshot_manifest_sha256": snapshot["manifest_sha256"],
                "snapshot_database_sha256": snapshot["database_sha256"],
                "recovery_crypto_generation_id": snapshot["recovery_crypto_generation_id"],
                "backup_passphrase_generation_id": snapshot["backup_passphrase_generation_id"],
                "restore_receipt_sha256": restore_digest,
                "live_database_fingerprint_sha256": live_fingerprint,
                "gap_fence_sha256": gap_digest,
                "recovery_migration_head": migration_head,
                "recovery_watermark_sha256": watermark_digest,
            }
            store = ReleaseStore(self.release_root, manifest.release_id)
            self._freeze_bootstrap_bundle(
                manifest_path,
                manifest_bytes,
                staging_files,
                store,
            )
            artifacts = store.release_dir / "artifacts"
            _copy_atomic(
                snapshot_manifest_path,
                artifacts / "recovery-snapshot-manifest.json",
            )
            _copy_atomic(
                restore_receipt_path,
                artifacts / "recovery-restore-receipt.json",
            )
            _copy_atomic(gap_fence_path, artifacts / "recovery-gap-fence.json")
            ReleaseStore._atomic_write(
                artifacts / "recovery-watermark.json",
                watermark_bytes,
            )
            state = store.read_state()
            for key, value in metadata.items():
                if key in state and state[key] != value:
                    raise ReleaseManagerError("recovery baseline state metadata has drifted")
            state_value = state.get("state")
            if state_value not in {ReleaseState.STAGED.value, ReleaseState.PREPARED.value}:
                raise ReleaseManagerError("recovery baseline state requires manual recovery")

            if state_value == ReleaseState.STAGED.value:
                store.checkpoint(ReleaseState.STAGED, **metadata)
            if (
                self._validate_git(manifest) != manifest.commit
                or self._root_env_refs() != refs
                or self._production_topology() != topology
                or self._observed_migration_head() != migration_head
                or self._validate_recovery_snapshot(
                    snapshot_manifest_path,
                    snapshot_manifest_sha256,
                    manifest,
                )
                != snapshot
                or self._validate_gap_fence_evidence(
                    gap_fence_path,
                    gap_fence_sha256,
                    manifest,
                    snapshot,
                    cast(str, recovery["started_at"]),
                )
                != gap_digest
                or self._validate_recovery_restore_receipt(
                    restore_receipt_path,
                    restore_receipt_sha256,
                    manifest,
                    snapshot,
                    live_fingerprint,
                    crypto_probe_status,
                    crypto_probe_digest,
                    cast(str, recovery["started_at"]),
                )
                != restore_digest
                or self._recovery_crypto_probe() != (crypto_probe_status, crypto_probe_digest)
                or not hmac.compare_digest(
                    self._recovery_live_database_fingerprint(),
                    live_fingerprint,
                )
                or self._recovery_watermark() != first_watermark
            ):
                raise ReleaseManagerError("recovery baseline evidence or runtime has drifted")
            self._assert_recovery_consumers_stopped()
            _, final_data_image_ids, _ = self._current_runtime(
                refs,
                _RECOVERY_DATA_SERVICES,
            )
            if final_data_image_ids != data_image_ids:
                raise ReleaseManagerError("recovery data runtime has drifted")
            if state_value == ReleaseState.STAGED.value:
                store.transition(
                    ReleaseState.STAGED,
                    ReleaseState.PREPARED,
                    prepared_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    **metadata,
                )
            return self._checkpoint_recovery_state(
                {
                    **recovery,
                    "gap_fence_sha256": gap_digest,
                    "recovery_watermark_sha256": watermark_digest,
                    "restore_receipt_sha256": restore_digest,
                    "live_database_fingerprint_sha256": live_fingerprint,
                },
                status="running",
                phase="adopted",
            )
        except ReleaseManagerError as exc:
            try:
                current_recovery = self._read_recovery_state()
            except (ReleaseManagerError, OSError):
                current_recovery = None
            if current_recovery is not None and current_recovery.get("status") in {
                "running",
                "succeeded",
            }:
                candidate_store = ReleaseStore(
                    self.release_root,
                    cast(str, current_recovery["release_id"]),
                )
                failure_store_optional: ReleaseStore | None = candidate_store
                try:
                    candidate_store.read_state()
                except ReleaseStoreError:
                    failure_store_optional = None
                raise self._record_recovery_failure(
                    current_recovery,
                    exc,
                    store=failure_store_optional,
                ) from exc
            raise
        except ReleaseStoreError as exc:
            raise ReleaseManagerError("recovery baseline state is unavailable") from exc
        except OSError as exc:
            raise ReleaseManagerError("recovery baseline evidence is unavailable") from exc

    def resume_recovery(
        self,
        *,
        stage: Literal["api", "callback", "workers", "outbox", "beat", "web"],
        runtime_secrets_target: str,
        confirmed_recovered_host: bool,
    ) -> dict[str, object]:
        """按固定顺序恢复服务；最后健康封存前 recovery 围栏始终有效。"""

        if self.mode != "production" or not confirmed_recovered_host:
            raise ReleaseManagerError(
                "recovery resume requires explicit recovered-host confirmation"
            )
        try:
            ReleaseStore._validate_directory(self.release_root)
            recovery = self._read_recovery_state()
            if recovery is None:
                raise ReleaseManagerError("recovery resume requires a persistent fence")
            if recovery["status"] in {"failed", "recovery_required"}:
                raise ReleaseManagerError("recovery resume state requires manual recovery")
            store = ReleaseStore(self.release_root, cast(str, recovery["release_id"]))
            manifest = self._stored_manifest(store)
            manifest_raw = _read_safe_bytes(
                store.release_dir / "manifest.json",
                expected_uid=os.geteuid(),
                expected_mode=0o600,
                maximum=_MAX_JSON_BYTES,
            )
            topology = self._production_topology()
            refs = self._root_env_refs()
            runtime_secrets_target = self._validate_runtime_secrets_target(runtime_secrets_target)
            if (
                manifest.mode != "production"
                or manifest.commit != recovery["commit"]
                or not hmac.compare_digest(
                    hashlib.sha256(manifest_raw).hexdigest(),
                    cast(str, recovery["manifest_sha256"]),
                )
                or topology != recovery["production_topology"]
                or runtime_secrets_target != recovery["runtime_secrets_target"]
                or refs != {name: manifest.images[name].ref for name in _IMAGE_NAMES}
                or manifest.migration_target != recovery["migration_head"]
            ):
                raise ReleaseManagerError("recovery resume binding has drifted")
            self._validate_git(manifest)
            if self._observed_migration_head() != manifest.migration_target:
                raise ReleaseManagerError("recovery resume migration has drifted")
            live_fingerprint = self._recovery_live_database_fingerprint()
            if not hmac.compare_digest(
                live_fingerprint,
                cast(str, recovery["live_database_fingerprint_sha256"]),
            ):
                raise ReleaseManagerError("recovery resumed database has drifted")

            release_state = store.read_state()
            metadata_fields = (
                "production_topology",
                "runtime_secrets_target",
                "snapshot_id",
                "snapshot_manifest_sha256",
                "snapshot_database_sha256",
                "recovery_crypto_generation_id",
                "backup_passphrase_generation_id",
                "restore_receipt_sha256",
                "live_database_fingerprint_sha256",
                "gap_fence_sha256",
                "recovery_migration_head",
                "recovery_watermark_sha256",
            )
            recovery_to_release = {
                "production_topology": recovery["production_topology"],
                "runtime_secrets_target": recovery["runtime_secrets_target"],
                "snapshot_id": recovery["snapshot_id"],
                "snapshot_manifest_sha256": recovery["snapshot_manifest_sha256"],
                "snapshot_database_sha256": recovery["snapshot_database_sha256"],
                "recovery_crypto_generation_id": recovery["recovery_crypto_generation_id"],
                "backup_passphrase_generation_id": recovery["backup_passphrase_generation_id"],
                "restore_receipt_sha256": recovery["restore_receipt_sha256"],
                "live_database_fingerprint_sha256": recovery["live_database_fingerprint_sha256"],
                "gap_fence_sha256": recovery["gap_fence_sha256"],
                "recovery_migration_head": recovery["migration_head"],
                "recovery_watermark_sha256": recovery["recovery_watermark_sha256"],
            }
            if any(
                release_state.get(field) != recovery_to_release[field] for field in metadata_fields
            ):
                raise ReleaseManagerError("recovery resume release metadata has drifted")

            stage_names = [item[0] for item in _RECOVERY_RESUME_STAGES]
            requested_index = stage_names.index(stage)
            completed_phases = ["adopted", *[item[2] for item in _RECOVERY_RESUME_STAGES]]
            phase = cast(str, recovery["phase"])
            finishing_succeeded = recovery["status"] == "succeeded"
            if recovery["status"] == "succeeded":
                if phase != "succeeded" or stage != "web":
                    raise ReleaseManagerError("recovery resume order is invalid")
                completed_index = len(_RECOVERY_RESUME_STAGES) - 1
            else:
                if recovery["status"] != "running" or phase not in completed_phases[:-1]:
                    raise ReleaseManagerError("recovery resume order is invalid")
                completed_index = completed_phases.index(phase)
                if requested_index + 1 < completed_index:
                    raise ReleaseManagerError("recovery resume order is invalid")
                if requested_index + 1 > completed_index + 1:
                    raise ReleaseManagerError("recovery resume order is invalid")

            authorized_services: list[str] = []
            for _, services, _ in _RECOVERY_RESUME_STAGES[:completed_index]:
                authorized_services.extend(services)
            unauthorized = tuple(
                service
                for service in _BOOTSTRAP_CONTAINMENT_SERVICES
                if service not in authorized_services
                and not (finishing_succeeded and service == "web")
            )
            self._assert_recovery_services_stopped(unauthorized)
            current_services = (*_RECOVERY_DATA_SERVICES, *authorized_services)
            _, observed_images, _ = self._current_runtime(refs, current_services)
            if any(
                not hmac.compare_digest(manifest.images[name].image_id, image_id)
                for name, image_id in observed_images.items()
            ):
                raise ReleaseManagerError("recovery resumed runtime image IDs have drifted")

            already_completed = not finishing_succeeded and requested_index + 1 == completed_index
            if already_completed:
                return recovery
            if stage == "workers":
                stored_watermark = self._stored_recovery_watermark(
                    store,
                    cast(str, recovery["recovery_watermark_sha256"]),
                )
                if self._recovery_watermark() != stored_watermark:
                    raise ReleaseManagerError("recovery sending watermark changed before workers")

            _, stage_services, next_phase = _RECOVERY_RESUME_STAGES[requested_index]
            try:
                self._run(
                    self._compose()
                    + [
                        "up",
                        "--no-build",
                        "-d",
                        "--no-deps",
                        "--wait",
                        "--wait-timeout",
                        "120",
                        *stage_services,
                    ],
                    f"production recovery {stage} resume",
                )
                authorized_after = [*authorized_services, *stage_services]
                unauthorized_after = tuple(
                    service
                    for service in _BOOTSTRAP_CONTAINMENT_SERVICES
                    if service not in authorized_after
                )
                self._assert_recovery_services_stopped(unauthorized_after)
                container_ids, image_ids, service_container_ids = self._current_runtime(
                    refs,
                    (*_RECOVERY_DATA_SERVICES, *authorized_after),
                )
                if any(
                    not hmac.compare_digest(manifest.images[name].image_id, image_id)
                    for name, image_id in image_ids.items()
                ):
                    raise ReleaseManagerError(
                        "recovery resumed runtime image IDs do not match manifest"
                    )
                if stage != "web":
                    return self._checkpoint_recovery_state(
                        recovery,
                        status="running",
                        phase=next_phase,
                    )

                state_value = store.read_state().get("state")
                if state_value == ReleaseState.PREPARED.value:
                    if finishing_succeeded:
                        raise ReleaseManagerError(
                            "recovery baseline finalization requires manual recovery"
                        )
                    self._write_snapshot(
                        store,
                        current_commit=manifest.commit,
                        current_refs=refs,
                        container_ids=container_ids,
                        image_ids=image_ids,
                        migration_head=manifest.migration_target,
                        manifest=manifest,
                        service_container_ids=service_container_ids,
                        target_image_ids={
                            name: manifest.images[name].image_id for name in _IMAGE_NAMES
                        },
                    )
                    store.transition(
                        ReleaseState.PREPARED,
                        ReleaseState.ACTIVATING,
                        recovery_sealing_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    )
                    state_value = ReleaseState.ACTIVATING.value
                elif state_value not in {
                    ReleaseState.ACTIVATING.value,
                    ReleaseState.SUCCEEDED.value,
                }:
                    raise ReleaseManagerError(
                        "recovery baseline finalization requires manual recovery"
                    )
                self._verify_final_runtime(store, manifest)
                if recovery["status"] != "succeeded":
                    recovery = self._checkpoint_recovery_state(
                        recovery,
                        status="succeeded",
                        phase="succeeded",
                    )
                if state_value == ReleaseState.ACTIVATING.value:
                    store.transition(
                        ReleaseState.ACTIVATING,
                        ReleaseState.SUCCEEDED,
                        recovery_adopted_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                        verified_migration_head=manifest.migration_target,
                    )
                now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
                baseline = {
                    "schema_version": 1,
                    "status": "succeeded",
                    "release_id": manifest.release_id,
                    "commit": manifest.commit,
                    "manifest_sha256": recovery["manifest_sha256"],
                    "production_topology": topology,
                    "phase": "recovery_adopted",
                    "started_at": recovery["started_at"],
                    "updated_at": now,
                    "failure_type": None,
                }
                self._write_bootstrap_state(baseline)
                self.assert_production_start_allowed()
                return recovery
            except Exception as exc:
                raise self._record_recovery_failure(
                    recovery,
                    exc,
                    store=store,
                ) from exc
        except ReleaseManagerError as exc:
            try:
                current_recovery = self._read_recovery_state()
            except (ReleaseManagerError, OSError):
                current_recovery = None
            if current_recovery is not None and current_recovery.get("status") in {
                "running",
                "succeeded",
            }:
                failure_store = ReleaseStore(
                    self.release_root,
                    cast(str, current_recovery["release_id"]),
                )
                raise self._record_recovery_failure(
                    current_recovery,
                    exc,
                    store=failure_store,
                ) from exc
            raise
        except ReleaseStoreError as exc:
            raise ReleaseManagerError("recovery resume state is unavailable") from exc
        except OSError as exc:
            raise ReleaseManagerError("recovery resume evidence is unavailable") from exc
