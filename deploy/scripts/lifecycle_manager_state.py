"""生命周期状态账本读写、排他锁、快照完整性核验与恢复报告校验基类。"""

from __future__ import annotations

import fcntl
import json
import math
import os
import secrets
import stat
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from failover_common import (
    BACKUP_PASSPHRASE_GENERATION_ID_FILE,
    RECOVERY_CRYPTO_GENERATION_ID_FILE,
    CommandRunner,
    DeadlineExceeded,
    atomic_write_json,
    read_root_generation_id_file,
    sha256_file,
    validate_drill_database,
    validate_generation_id,
    validate_snapshot_bundle,
)
from lifecycle_manager_contracts import (
    BACKUP_OUTPUT_CHILDREN,
    RESTORE_CHECK_FIELDS,
    RESTORE_REPORT_FIELDS,
    RESTORE_TABLE_COUNT_FIELDS,
    SNAPSHOT_ID,
    DrillRunner,
    LifecycleConfig,
    SnapshotEvidence,
    SyncRunner,
    _lm_attr,
    _restore_report_datetime,
    utc_now,
)
from restore_drill import (
    RestoreResult,
    RestoreService,
    _parse_crypto_probe,
    _validate_preproduction_marker,
)
from sync_standby import SyncService


class _LifecycleStateMixin:
    """封装生命周期锁、原子状态持久化、快照核验与恢复报告绑定校验。"""

    def __init__(
        self,
        platform_root: Path,
        passphrase_file: Path,
        *,
        control_root: Path | None = None,
        runner: CommandRunner | None = None,
        sync_service: SyncRunner | None = None,
        restore_service: DrillRunner | None = None,
        clock: Callable[[], datetime] = utc_now,
        timer: Callable[[], float] = time.monotonic,
        generation_reader: Callable[[Path], str] = read_root_generation_id_file,
        marker_validator: Callable[[], None] = _validate_preproduction_marker,
    ) -> None:
        self.platform_root = platform_root.absolute()
        self.control_root = (control_root or platform_root).absolute()
        self.passphrase_file = passphrase_file
        runner_cls = _lm_attr("CommandRunner", CommandRunner)
        sync_cls = _lm_attr("SyncService", SyncService)
        restore_cls = _lm_attr("RestoreService", RestoreService)
        command_runner: CommandRunner = runner or runner_cls()
        self.sync_service: SyncRunner = sync_service or sync_cls(
            command_runner,
            generation_reader=generation_reader,
            secure_production_git=True,
        )
        self.restore_service: DrillRunner = restore_service or restore_cls(
            command_runner,
            generation_reader=generation_reader,
        )
        self.clock = clock
        self.timer = timer
        self.generation_reader = generation_reader
        self.marker_validator = marker_validator

    def _remaining(self, deadline: float) -> float:
        remaining = deadline - self.timer()
        if not math.isfinite(remaining) or remaining <= 0:
            raise DeadlineExceeded
        return remaining

    def _read_host_generation_ids(
        self,
        config: LifecycleConfig,
        deadline: float,
    ) -> tuple[str, str]:
        if (
            config.recovery_crypto_generation_id_file
            != RECOVERY_CRYPTO_GENERATION_ID_FILE
            or config.backup_passphrase_generation_id_file
            != BACKUP_PASSPHRASE_GENERATION_ID_FILE
        ):
            raise ValueError("generation id file paths are fixed")
        try:
            recovery_id = validate_generation_id(
                self.generation_reader(config.recovery_crypto_generation_id_file)
            )
            passphrase_id = validate_generation_id(
                self.generation_reader(config.backup_passphrase_generation_id_file)
            )
        except BaseException:
            self._remaining(deadline)
            raise
        self._remaining(deadline)
        return recovery_id, passphrase_id

    @staticmethod
    def _generation_ids_match(
        evidence: SnapshotEvidence,
        generation_ids: tuple[str, str],
    ) -> bool:
        return secrets.compare_digest(
            evidence.recovery_crypto_generation_id,
            generation_ids[0],
        ) and secrets.compare_digest(
            evidence.backup_passphrase_generation_id,
            generation_ids[1],
        )

    def _now(self) -> datetime:
        moment = self.clock()
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError("lifecycle clock must be timezone-aware")
        return moment.astimezone(UTC)

    @staticmethod
    def _state_path(config: LifecycleConfig) -> Path:
        return config.output_root / "lifecycle-state.json"

    def _prevalidate_output_root(self, config: LifecycleConfig) -> None:
        if config.output_root.is_symlink():
            raise ValueError("output root must not be a symlink")
        if config.output_root.resolve(strict=False).is_relative_to(
            self.platform_root.resolve(strict=True)
        ):
            raise ValueError("backup output root must be outside the repository")
        for child_name in BACKUP_OUTPUT_CHILDREN:
            if config.output_root.joinpath(child_name).is_symlink():
                raise ValueError("backup output child must not be a symlink")

    @contextmanager
    def _lock(
        self,
        config: LifecycleConfig,
        deadline: float | None = None,
    ) -> Iterator[None]:
        if config.output_root.is_symlink():
            raise ValueError("output root must not be a symlink")
        config.output_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not config.output_root.is_dir():
            raise ValueError("output root must be a directory")
        if config.output_root.resolve().is_relative_to(
            self.platform_root.resolve(strict=True)
        ):
            raise ValueError("backup output root must be outside the repository")
        config.output_root.chmod(0o700)
        for child_name in BACKUP_OUTPUT_CHILDREN:
            child = config.output_root / child_name
            if child.is_symlink():
                raise ValueError("backup output child must not be a symlink")
        lock_fd = os.open(
            config.output_root / ".lifecycle.lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        try:
            if deadline is None:
                # 完整 dump/restore 已在锁外运行；普通账本临界区等待短竞争。
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
            else:
                while True:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        time.sleep(min(0.05, self._remaining(deadline)))
                self._remaining(deadline)
            yield
        finally:
            os.close(lock_fd)

    @contextmanager
    def _operation_lock(self, config: LifecycleConfig, name: str) -> Iterator[None]:
        """长操作独占自身租约，但不占用可并行的生命周期账本锁。"""

        if name not in {".drill.lock"}:
            raise ValueError("invalid lifecycle operation lock")
        if config.output_root.is_symlink() or not config.output_root.is_dir():
            raise ValueError("output root must be a non-symlink directory")
        lock_fd = os.open(
            config.output_root / name,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError("lifecycle operation already running") from error
            yield
        finally:
            os.close(lock_fd)

    def _empty_state(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "last_successful_backup": None,
            "last_successful_restore": None,
            "last_failure": None,
            "retention": None,
            "snapshots": {},
        }

    def _load_state(self, config: LifecycleConfig) -> dict[str, Any]:
        path = self._state_path(config)
        if path.is_symlink():
            raise ValueError("lifecycle state must not be a symlink")
        if not path.exists():
            return self._empty_state()
        if not path.is_file():
            raise ValueError("lifecycle state must be a regular non-symlink file")
        if stat.S_IMODE(path.stat().st_mode) != 0o600:
            raise ValueError("lifecycle state permissions must be 0600")
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise ValueError("invalid lifecycle state") from error
        expected = set(self._empty_state())
        if (
            not isinstance(state, dict)
            or set(state) != expected
            or state.get("schema_version") != 1
            or not isinstance(state.get("snapshots"), dict)
        ):
            raise ValueError("invalid lifecycle state")
        snapshots = state["snapshots"]
        if any(
            not isinstance(key, str)
            or SNAPSHOT_ID.fullmatch(key) is None
            or not isinstance(item, dict)
            for key, item in snapshots.items()
        ):
            raise ValueError("invalid lifecycle snapshot state")
        return state

    def _save_state(self, config: LifecycleConfig, state: Mapping[str, Any]) -> None:
        writer = _lm_attr("atomic_write_json", atomic_write_json)
        writer(self._state_path(config), state)

    def _failure(
        self,
        config: LifecycleConfig,
        operation: str,
        error_type: str,
        *,
        snapshot_id: str | None = None,
        invalidate_integrity: bool = False,
    ) -> None:
        state = self._load_state(config)
        if snapshot_id is not None:
            snapshot = state["snapshots"].get(snapshot_id)
            if isinstance(snapshot, dict):
                snapshot["available"] = False
                snapshot["restore_verified"] = False
                if invalidate_integrity:
                    snapshot["integrity_verified"] = False
        state["last_failure"] = {
            "at": self._now().isoformat(),
            "operation": operation,
            "error_type": error_type,
        }
        self._save_state(config, state)

    def _snapshot_path(self, config: LifecycleConfig, snapshot_id: str) -> Path:
        if SNAPSHOT_ID.fullmatch(snapshot_id) is None:
            raise ValueError("invalid snapshot id")
        snapshots = config.output_root / "snapshots"
        if snapshots.is_symlink() or not snapshots.is_dir():
            raise ValueError("snapshot root is unsafe")
        candidate = snapshots / snapshot_id
        if (
            candidate.is_symlink()
            or not candidate.is_dir()
            or stat.S_IMODE(candidate.stat().st_mode) != 0o700
        ):
            raise ValueError("snapshot directory unavailable")
        if candidate.resolve().parent != snapshots.resolve():
            raise ValueError("snapshot path escapes snapshot root")
        return candidate

    def _verify_snapshot(
        self,
        config: LifecycleConfig,
        snapshot_id: str,
        deadline: float | None = None,
    ) -> SnapshotEvidence:
        snapshot = self._snapshot_path(config, snapshot_id)
        validator = _lm_attr("validate_snapshot_bundle", validate_snapshot_bundle)
        bundle = validator(
            snapshot,
            now=self._now(),
            deadline=deadline,
            timer=self.timer,
        )
        manifest = bundle.manifest
        recovery_crypto_generation_id = validate_generation_id(
            manifest.get("recovery_crypto_generation_id")
        )
        backup_passphrase_generation_id = validate_generation_id(
            manifest.get("backup_passphrase_generation_id")
        )
        files = manifest.get("files")
        if not isinstance(files, dict):
            raise ValueError("snapshot file inventory is incomplete")
        return SnapshotEvidence(
            snapshot_id=snapshot_id,
            created_at=bundle.created_at,
            git_commit=str(manifest["git_commit"]),
            alembic_version=str(manifest["alembic_version"]),
            backup_file=bundle.files["database"],
            manifest_file=snapshot / "manifest.json",
            manifest_sha256=bundle.manifest_sha256,
            database_sha256=str(files["database"]["sha256"]),
            recovery_crypto_generation_id=recovery_crypto_generation_id,
            backup_passphrase_generation_id=backup_passphrase_generation_id,
        )

    @staticmethod
    def _evidence_matches_state(
        evidence: SnapshotEvidence,
        snapshot_state: Mapping[str, Any],
    ) -> bool:
        return (
            evidence.manifest_sha256 == snapshot_state.get("manifest_sha256")
            and evidence.database_sha256 == snapshot_state.get("database_sha256")
            and evidence.recovery_crypto_generation_id
            == snapshot_state.get("recovery_crypto_generation_id")
            and evidence.backup_passphrase_generation_id
            == snapshot_state.get("backup_passphrase_generation_id")
        )

    @staticmethod
    def _same_evidence(left: SnapshotEvidence, right: SnapshotEvidence) -> bool:
        return (
            left.manifest_sha256 == right.manifest_sha256
            and left.database_sha256 == right.database_sha256
            and left.git_commit == right.git_commit
            and left.alembic_version == right.alembic_version
            and left.recovery_crypto_generation_id
            == right.recovery_crypto_generation_id
            and left.backup_passphrase_generation_id
            == right.backup_passphrase_generation_id
        )

    def _verify_restore_report(
        self,
        report_path: Path,
        evidence: SnapshotEvidence,
        result: RestoreResult,
        expected_restore_budget: float,
        deadline: float,
    ) -> tuple[Mapping[str, Any], str]:
        self._remaining(deadline)
        if (
            report_path.is_symlink()
            or not report_path.is_file()
            or stat.S_IMODE(report_path.stat().st_mode) != 0o600
        ):
            raise ValueError("restore report is unsafe")
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise ValueError("restore report is invalid") from error
        self._remaining(deadline)
        if not isinstance(report, dict):
            raise ValueError("restore report is invalid")
        checks = report.get("checks")
        counts = report.get("table_counts")
        receipts = report.get("crypto_probe_receipts")
        restore_seconds = report.get("restore_seconds")
        restore_budget = report.get("restore_budget_seconds")
        try:
            raw_database = report.get("database")
            if not isinstance(raw_database, str):
                raise ValueError("restore report database is invalid")
            database = validate_drill_database(raw_database)
            started_at = _restore_report_datetime(
                report.get("started_at"), "restore report started_at"
            )
            finished_at = _restore_report_datetime(
                report.get("finished_at"), "restore report finished_at"
            )
        except (TypeError, ValueError) as error:
            raise ValueError("restore report generation binding is invalid") from error
        if (
            set(report) != RESTORE_REPORT_FIELDS
            or report.get("schema_version") != 2
            or report.get("status") != "success"
            or report.get("metric_scope") != "database_restore"
            or report.get("business_rto_evidence") is not False
            or report.get("snapshot_id") != evidence.snapshot_id
            or report.get("git_commit") != evidence.git_commit
            or database != result.database
            or report.get("within_restore_budget") is not True
            or report.get("recovery_crypto_generation_id")
            != evidence.recovery_crypto_generation_id
            or report.get("backup_passphrase_generation_id")
            != evidence.backup_passphrase_generation_id
            or not isinstance(checks, dict)
            or set(checks) != RESTORE_CHECK_FIELDS
            or checks.get("crypto_generation_binding")
            != "matched_host_generation_ids"
            or checks.get("alembic_version") != evidence.alembic_version
            or checks.get("role_flags") != "7|true"
            or checks.get("audit_privileges") != "true"
            or not isinstance(counts, dict)
            or set(counts) != RESTORE_TABLE_COUNT_FIELDS
            or any(
                isinstance(value, bool) or not isinstance(value, int) or value < 0
                for value in counts.values()
            )
            or isinstance(restore_seconds, bool)
            or not isinstance(restore_seconds, (int, float))
            or not math.isfinite(float(restore_seconds))
            or float(restore_seconds) < 0
            or float(restore_seconds) != result.restore_seconds
            or isinstance(restore_budget, bool)
            or not isinstance(restore_budget, (int, float))
            or not math.isfinite(float(restore_budget))
            or float(restore_budget) <= 0
            or float(restore_budget) != expected_restore_budget
            or float(restore_seconds) > float(restore_budget)
            or started_at > finished_at
            or not isinstance(receipts, dict)
            or set(receipts) != {"pre_migration", "post_migration"}
        ):
            raise ValueError("restore report generation binding is invalid")
        try:
            pre_receipt = _parse_crypto_probe(
                json.dumps(
                    receipts["pre_migration"],
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            )
            post_receipt = _parse_crypto_probe(
                json.dumps(
                    receipts["post_migration"],
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("restore report crypto receipts are invalid") from error
        historical_status = checks["historical_ciphertext_validation"]
        if (
            historical_status != pre_receipt["status"]
            or checks["pre_migration_crypto_validation"] != pre_receipt["status"]
            or checks["post_migration_crypto_validation"] != post_receipt["status"]
            or pre_receipt["counts"]["sms_message_rows"] != counts["sms_message"]
            or post_receipt["counts"]["sms_message_rows"] != counts["sms_message"]
        ):
            raise ValueError("historical ciphertext validation is incomplete")
        hasher = _lm_attr("sha256_file", sha256_file)
        digest = str(hasher(report_path, deadline=deadline, timer=self.timer))
        return report, digest
