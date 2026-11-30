#!/usr/bin/env python3
"""生成加密备份、恢复最新合格快照并维护无 PII 的恢复证据账本。"""

from __future__ import annotations

import argparse
import math
import os as os
import secrets
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.modules.setdefault("lifecycle_manager", sys.modules[__name__])

import lifecycle_manager_cli as _cli  # noqa: E402
import lifecycle_manager_contracts as _contracts  # noqa: E402
from failover_common import (  # noqa: E402
    BACKUP_PASSPHRASE_GENERATION_ID_FILE,
    RECOVERY_CRYPTO_GENERATION_ID_FILE,
    CommandRunner,
    DeadlineExceeded,
    atomic_write_json,
    fsync_directory,
    read_root_generation_id_file,
    sha256_file,
    validate_drill_database,
    validate_generation_id,
    validate_snapshot_bundle,
)
from lifecycle_manager_cli import (  # noqa: E402
    _alert,
    _runtime_config,
    _serialize_lifecycle_cli_result,
)
from lifecycle_manager_contracts import (  # noqa: E402
    BACKUP_OUTPUT_CHILDREN,
    CLI_BACKUP_FIELDS,
    CLI_BACKUP_RECORD_INTERNAL_FIELDS,
    CLI_BACKUP_STATUS_FIELDS,
    CLI_RESTORE_INTERNAL_FIELDS,
    CLI_RETENTION_FIELDS,
    CLI_SENSITIVE_FIELD,
    CLI_SHA256,
    CLI_STATUS_FIELDS,
    COMMIT_PHASE_ORDER,
    CONFIG_FIELDS,
    ORPHAN_TTL,
    PRODUCTION_BACKUP_PASSPHRASE,
    PRODUCTION_BACKUP_ROOT,
    PRODUCTION_LIFECYCLE_CONFIG,
    PRODUCTION_PLATFORM_ENVIRONMENT,
    RESTORE_CHECK_FIELDS,
    RESTORE_REPORT_FIELDS,
    RESTORE_TABLE_COUNT_FIELDS,
    SNAPSHOT_ID,
    DrillRunner,
    LifecycleConfig,
    LifecycleStatus,
    SnapshotEvidence,
    SyncRunner,
    _aware_datetime,
    load_config,
    utc_now,
)
from lifecycle_manager_reconcile import _LifecycleReconcileMixin  # noqa: E402
from restore_drill import (  # noqa: E402
    RestoreConfig,
    RestoreResult,
    RestoreService,
    _parse_crypto_probe,
    _validate_preproduction_marker,
)
from sync_standby import SyncConfig, SyncResult, SyncService  # noqa: E402

__all__ = [
    "BACKUP_OUTPUT_CHILDREN",
    "BACKUP_PASSPHRASE_GENERATION_ID_FILE",
    "CLI_BACKUP_FIELDS",
    "CLI_BACKUP_RECORD_INTERNAL_FIELDS",
    "CLI_BACKUP_STATUS_FIELDS",
    "CLI_RESTORE_INTERNAL_FIELDS",
    "CLI_RETENTION_FIELDS",
    "CLI_SENSITIVE_FIELD",
    "CLI_SHA256",
    "CLI_STATUS_FIELDS",
    "COMMIT_PHASE_ORDER",
    "CONFIG_FIELDS",
    "CommandRunner",
    "DeadlineExceeded",
    "DrillRunner",
    "LifecycleConfig",
    "LifecycleService",
    "LifecycleStatus",
    "ORPHAN_TTL",
    "PRODUCTION_BACKUP_PASSPHRASE",
    "PRODUCTION_BACKUP_ROOT",
    "PRODUCTION_LIFECYCLE_CONFIG",
    "PRODUCTION_PLATFORM_ENVIRONMENT",
    "RECOVERY_CRYPTO_GENERATION_ID_FILE",
    "RESTORE_CHECK_FIELDS",
    "RESTORE_REPORT_FIELDS",
    "RESTORE_TABLE_COUNT_FIELDS",
    "RestoreConfig",
    "RestoreResult",
    "RestoreService",
    "SNAPSHOT_ID",
    "SnapshotEvidence",
    "SyncConfig",
    "SyncResult",
    "SyncRunner",
    "SyncService",
    "_alert",
    "_parser",
    "_runtime_config",
    "_serialize_lifecycle_cli_result",
    "atomic_write_json",
    "fsync_directory",
    "load_config",
    "main",
    "read_root_generation_id_file",
    "sha256_file",
    "utc_now",
    "validate_drill_database",
    "validate_generation_id",
    "validate_snapshot_bundle",
]

# 保留既有模块级内部辅助符号，兼容外部导入与测试调用。
_absolute_path = _contracts._absolute_path
_assert_public_cli_contract = _cli._assert_public_cli_contract
_bounded_int = _contracts._bounded_int
_exact_cli_object = _cli._exact_cli_object
_parse_crypto_probe = _parse_crypto_probe
_public_backup_record = _cli._public_backup_record
_public_restore_record = _cli._public_restore_record
_public_retention = _cli._public_retention
_restore_report_datetime = _contracts._restore_report_datetime
_validate_fixed_private_file = _contracts._validate_fixed_private_file
_validate_preproduction_marker = _validate_preproduction_marker
_validate_production_environment_file = _contracts._validate_production_environment_file


class LifecycleService(_LifecycleReconcileMixin):
    """以原子账本记录备份完整性和隔离恢复证据，失败时保持关闭。"""

    def backup(self, config: LifecycleConfig) -> SnapshotEvidence:
        self._prevalidate_output_root(config)
        try:
            # pg_dump/加密可耗时数小时，不能占用生命周期账本锁。
            result = self.sync_service.run(
                SyncConfig(
                    repository_root=self.platform_root,
                    compose_file=self.control_root / "deploy/docker-compose.yml",
                    environment_file=config.environment_file,
                    output_dir=config.output_root,
                    passphrase_file=self.passphrase_file,
                    database=config.database,
                    build_only=True,
                    recovery_crypto_generation_id_file=(
                        config.recovery_crypto_generation_id_file
                    ),
                    backup_passphrase_generation_id_file=(
                        config.backup_passphrase_generation_id_file
                    ),
                    max_backup_seconds=config.max_backup_seconds,
                )
            )
        except Exception as error:
            with self._lock(config):
                self._reconcile_directory_ledger(config)
                self._failure(config, "backup", type(error).__name__)
            raise

        with self._lock(config):
            try:
                if SNAPSHOT_ID.fullmatch(result.snapshot_id) is None:
                    raise ValueError("backup returned an invalid snapshot id")
                self._reconcile_directory_ledger(config, adopt_id=result.snapshot_id)
                state = self._load_state(config)
                existing = state["snapshots"].get(result.snapshot_id)
                already_committed = (
                    isinstance(existing, dict)
                    and existing.get("commit_phase") == "ledger_committed"
                    and existing.get("integrity_verified") is True
                )
                if not already_committed and self._register_snapshot_published(
                    state, result.snapshot_id
                ):
                    self._save_state(config, state)
                evidence = self._verify_snapshot(config, result.snapshot_id)
                snapshot_state = state["snapshots"].get(result.snapshot_id)
                if not isinstance(snapshot_state, dict):
                    snapshot_state = {}
                    state["snapshots"][result.snapshot_id] = snapshot_state
                if self._can_advance_phase(
                    snapshot_state.get("commit_phase"), "ledger_committed"
                ):
                    snapshot_state.update(
                        {
                            "created_at": evidence.created_at.isoformat(),
                            "integrity_verified": True,
                            "manifest_sha256": evidence.manifest_sha256,
                            "database_sha256": evidence.database_sha256,
                            "recovery_crypto_generation_id": (
                                evidence.recovery_crypto_generation_id
                            ),
                            "backup_passphrase_generation_id": (
                                evidence.backup_passphrase_generation_id
                            ),
                            "commit_phase": "ledger_committed",
                        }
                    )
                if (
                    snapshot_state.get("commit_phase") != "ledger_committed"
                    or snapshot_state.get("integrity_verified") is not True
                ):
                    raise ValueError("backup could not commit ledger")
                completed_at = self._now()
                state["last_successful_backup"] = {
                    "snapshot_id": result.snapshot_id,
                    "completed_at": completed_at.isoformat(),
                    "created_at": evidence.created_at.isoformat(),
                    "integrity_verified": True,
                    "recovery_crypto_generation_id": (
                        evidence.recovery_crypto_generation_id
                    ),
                    "backup_passphrase_generation_id": (
                        evidence.backup_passphrase_generation_id
                    ),
                }
                state["last_failure"] = None
                self._prune(config, state, completed_at)
                self._save_state(config, state)
                self._reconcile_directory_ledger(config, adopt_id=result.snapshot_id)
                return evidence
            except Exception as error:
                self._reconcile_directory_ledger(config)
                self._failure(
                    config,
                    "backup",
                    type(error).__name__,
                    snapshot_id=result.snapshot_id,
                )
                raise

    def drill(self, config: LifecycleConfig) -> Mapping[str, Any]:
        started = self.timer()
        if not math.isfinite(started):
            raise ValueError("invalid monotonic clock")
        if (
            not math.isfinite(config.max_restore_seconds)
            or not 60 <= config.max_restore_seconds <= 43200
        ):
            raise ValueError("max restore seconds must be between 60 and 43200")
        deadline = started + config.max_restore_seconds
        try:
            self.marker_validator()
        except BaseException:
            self._remaining(deadline)
            raise
        self._remaining(deadline)
        generation_ids = self._read_host_generation_ids(config, deadline)
        with self._operation_lock(config, ".drill.lock"):
            self._remaining(deadline)
            return self._drill_once(config, deadline, generation_ids)

    def _drill_once(
        self,
        config: LifecycleConfig,
        deadline: float,
        generation_ids: tuple[str, str],
    ) -> Mapping[str, Any]:
        selected: str | None = None
        verified = False
        selection_completed = False
        evidence: SnapshotEvidence | None = None
        report_path: Path | None = None
        try:
            # 只在选择、钉住和最终提交证据时持锁。隔离恢复工程预算最长 12h，
            # 不能因此阻塞新的备份或小时级状态检查。
            with self._lock(config, deadline):
                state = self._load_state(config)
                latest = state.get("last_successful_backup")
                selected = (
                    latest.get("snapshot_id") if isinstance(latest, dict) else None
                )
                snapshot_state = (
                    state["snapshots"].get(selected)
                    if isinstance(selected, str)
                    else None
                )
                if (
                    not isinstance(selected, str)
                    or not isinstance(snapshot_state, dict)
                    or snapshot_state.get("integrity_verified") is not True
                ):
                    raise ValueError("latest integrity-verified snapshot is unavailable")
                evidence = self._verify_snapshot(config, selected, deadline)
                if (
                    not self._evidence_matches_state(evidence, snapshot_state)
                    or not self._generation_ids_match(evidence, generation_ids)
                ):
                    raise ValueError("latest snapshot digest changed before restore")
                verified = True
                report_dir = config.output_root / "reports"
                report_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                if report_dir.is_symlink() or not report_dir.is_dir():
                    raise ValueError("restore report directory is unsafe")
                report_dir.chmod(0o700)
                report_name = (
                    f"{selected}_{self._now():%Y%m%dT%H%M%SZ}_"
                    f"{secrets.token_hex(4)}.json"
                )
                report_path = report_dir / report_name
                selection_completed = True
                self._remaining(deadline)

            if evidence is None or report_path is None:
                raise RuntimeError("restore drill snapshot pin is unavailable")

            restore_budget = self._remaining(deadline)
            result = self.restore_service.run(
                RestoreConfig(
                    repository_root=self.platform_root,
                    compose_file=self.control_root / "deploy/docker-compose.yml",
                    environment_file=config.environment_file,
                    backup_file=evidence.backup_file,
                    manifest_file=evidence.manifest_file,
                    passphrase_file=self.passphrase_file,
                    report_file=report_path,
                    keep=False,
                    drill_environment=False,
                    recovery_crypto_generation_id_file=(
                        config.recovery_crypto_generation_id_file
                    ),
                    backup_passphrase_generation_id_file=(
                        config.backup_passphrase_generation_id_file
                    ),
                    max_restore_seconds=restore_budget,
                )
            )
            self._remaining(deadline)
            if not result.within_restore_budget:
                raise RuntimeError("restore drill exceeded engineering budget")
            report, report_sha256 = self._verify_restore_report(
                report_path,
                evidence,
                result,
                restore_budget,
                deadline,
            )
            finished_at = self._now()
            self._remaining(deadline)
            data_gap_seconds = max(
                0, int((finished_at - evidence.created_at).total_seconds())
            )
            restore_evidence = {
                "snapshot_id": selected,
                "finished_at": finished_at.isoformat(),
                "restore_seconds": result.restore_seconds,
                "drill_budget_seconds": config.max_restore_seconds,
                "restore_step_budget_seconds": report["restore_budget_seconds"],
                "within_drill_budget": True,
                "data_gap_seconds": data_gap_seconds,
                "report_sha256": report_sha256,
                "recovery_crypto_generation_id": (
                    evidence.recovery_crypto_generation_id
                ),
                "backup_passphrase_generation_id": (
                    evidence.backup_passphrase_generation_id
                ),
            }
            with self._lock(config, deadline):
                state = self._load_state(config)
                snapshot_state = state["snapshots"].get(selected)
                if (
                    not isinstance(snapshot_state, dict)
                    or snapshot_state.get("integrity_verified") is not True
                    or not self._evidence_matches_state(evidence, snapshot_state)
                ):
                    raise ValueError("pinned snapshot state changed during restore")
                current = self._verify_snapshot(config, selected, deadline)
                final_generation_ids = self._read_host_generation_ids(
                    config,
                    deadline,
                )
                if (
                    not self._same_evidence(current, evidence)
                    or not self._generation_ids_match(evidence, final_generation_ids)
                    or not all(
                        secrets.compare_digest(before, after)
                        for before, after in zip(
                            generation_ids,
                            final_generation_ids,
                            strict=True,
                        )
                    )
                    or sha256_file(
                        report_path,
                        deadline=deadline,
                        timer=self.timer,
                    )
                    != restore_evidence["report_sha256"]
                ):
                    raise ValueError("pinned restore evidence changed before commit")
                snapshot_state["restore_verified"] = True
                snapshot_state["available"] = True
                snapshot_state["last_restore"] = restore_evidence
                state["last_successful_restore"] = restore_evidence
                state["last_failure"] = None
                self._remaining(deadline)
                self._save_state(config, state)
                self._remaining(deadline)
            self._remaining(deadline)
            return restore_evidence
        except Exception as error:
            if report_path is not None and (
                report_path.exists() or report_path.is_symlink()
            ):
                report_path.unlink(missing_ok=True)
            # 恢复在锁外运行；失败记录必须重新取得账本锁，避免覆盖并发备份。
            if selection_completed or selected is not None:
                with self._lock(config):
                    self._failure(
                        config,
                        "drill",
                        type(error).__name__,
                        snapshot_id=selected,
                        invalidate_integrity=selected is not None and not verified,
                    )
            raise

    def status(self, config: LifecycleConfig) -> LifecycleStatus:
        """验证预生产隔离恢复证据；该状态不得作为生产同机可恢复声明。"""

        with self._lock(config):
            state = self._load_state(config)
            now = self._now()
            backup = state["last_successful_backup"]
            restore = state["last_successful_restore"]
            backup_age: int | None = None
            snapshot_age: int | None = None
            restore_age: int | None = None
            if isinstance(backup, dict):
                backup_age = max(
                    0,
                    int(
                        (
                            now
                            - _aware_datetime(
                                backup.get("completed_at"), "backup completion time"
                            )
                        ).total_seconds()
                    ),
                )
                snapshot_age = max(
                    0,
                    int(
                        (
                            now
                            - _aware_datetime(
                                backup.get("created_at"), "backup creation time"
                            )
                        ).total_seconds()
                    ),
                )
            if isinstance(restore, dict):
                restore_age = max(
                    0,
                    int(
                        (
                            now
                            - _aware_datetime(
                                restore.get("finished_at"), "restore completion time"
                            )
                        ).total_seconds()
                    ),
                )
            backup_fresh = (
                backup_age is not None
                and backup_age <= config.max_backup_age_hours * 3600
                and snapshot_age is not None
                and snapshot_age <= config.max_backup_age_hours * 3600
            )
            usable: list[tuple[Any, str, int]] = []
            integrity_failed = False
            last_backup_id = (
                backup.get("snapshot_id") if isinstance(backup, dict) else None
            )
            for snapshot_id, item in state["snapshots"].items():
                item_created = _aware_datetime(
                    item.get("created_at"), "snapshot state creation time"
                )
                item_age = max(0, int((now - item_created).total_seconds()))
                item_restore = item.get("last_restore")
                item_restore_age: int | None = None
                if isinstance(item_restore, dict):
                    item_restore_age = max(
                        0,
                        int(
                            (
                                now
                                - _aware_datetime(
                                    item_restore.get("finished_at"),
                                    "snapshot restore completion time",
                                )
                            ).total_seconds()
                        ),
                    )
                is_available = (
                    item.get("integrity_verified") is True
                    and item.get("restore_verified") is True
                    and item.get("available") is True
                    and isinstance(item_restore, dict)
                    and item_restore.get("snapshot_id") == snapshot_id
                    and item_age <= config.max_backup_age_hours * 3600
                    and item_restore_age is not None
                    and item_restore_age <= config.max_restore_age_hours * 3600
                )
                if item.get("integrity_verified") is not True or (
                    snapshot_id != last_backup_id and not is_available
                ):
                    continue
                try:
                    current = self._verify_snapshot(config, snapshot_id)
                    if not self._evidence_matches_state(current, item):
                        raise ValueError("snapshot digest changed after verification")
                except (OSError, UnicodeError, ValueError):
                    item["integrity_verified"] = False
                    item["restore_verified"] = False
                    item["available"] = False
                    integrity_failed = True
                    if snapshot_id == last_backup_id:
                        backup_fresh = False
                else:
                    if is_available:
                        usable.append((item_created, snapshot_id, item_age))
            usable.sort(reverse=True)
            healthy = backup_fresh and bool(usable)
            failure_type = (
                None
                if healthy
                else (
                    "SnapshotIntegrityFailed"
                    if integrity_failed
                    else "EvidenceStale"
                )
            )
            evidence: dict[str, Any] = {
                "schema_version": 1,
                "evidence_scope": "preproduction_restore",
                "status": "healthy" if healthy else "stale",
                "checked_at": now.isoformat(),
                "last_successful_backup": backup,
                "last_successful_restore": restore,
                "backup_age_seconds": backup_age,
                "snapshot_age_seconds": snapshot_age,
                "restore_age_seconds": restore_age,
                "max_backup_age_seconds": config.max_backup_age_hours * 3600,
                "max_restore_age_seconds": config.max_restore_age_hours * 3600,
                "usable_snapshot_count": len(usable),
                "recovery_point_snapshot_id": usable[0][1] if usable else None,
                "recovery_point_age_seconds": usable[0][2] if usable else None,
                "retention": state["retention"],
                "failure_type": failure_type,
            }
            if not healthy:
                state["last_failure"] = {
                    "at": now.isoformat(),
                    "operation": "status",
                    "error_type": failure_type,
                }
                self._save_state(config, state)
            return LifecycleStatus(evidence=evidence, healthy=healthy)

    def backup_status(self, config: LifecycleConfig) -> LifecycleStatus:
        """只验证生产最新备份的完整性与 RPO，不采信任何同机恢复证据。"""

        with self._lock(config):
            self._reconcile_directory_ledger(config)
            state = self._load_state(config)
            now = self._now()
            backup = state["last_successful_backup"]
            backup_age: int | None = None
            snapshot_age: int | None = None
            snapshot_id: str | None = None
            integrity_verified = False
            integrity_failed = False
            if isinstance(backup, dict):
                candidate = backup.get("snapshot_id")
                if isinstance(candidate, str) and SNAPSHOT_ID.fullmatch(candidate):
                    snapshot_id = candidate
                backup_age = max(
                    0,
                    int(
                        (
                            now
                            - _aware_datetime(
                                backup.get("completed_at"), "backup completion time"
                            )
                        ).total_seconds()
                    ),
                )
                snapshot_age = max(
                    0,
                    int(
                        (
                            now
                            - _aware_datetime(
                                backup.get("created_at"), "backup creation time"
                            )
                        ).total_seconds()
                    ),
                )

            snapshot_state = (
                state["snapshots"].get(snapshot_id)
                if snapshot_id is not None
                else None
            )
            if isinstance(snapshot_state, dict):
                if snapshot_id is None:
                    raise RuntimeError("snapshot state exists without an id")
                try:
                    if snapshot_state.get("integrity_verified") is not True:
                        raise ValueError("latest snapshot has no integrity evidence")
                    current = self._verify_snapshot(config, snapshot_id)
                    if not self._evidence_matches_state(current, snapshot_state):
                        raise ValueError("latest snapshot digest changed after verification")
                except (OSError, UnicodeError, ValueError):
                    snapshot_state["integrity_verified"] = False
                    snapshot_state["restore_verified"] = False
                    snapshot_state["available"] = False
                    integrity_failed = True
                else:
                    integrity_verified = True

            backup_fresh = (
                backup_age is not None
                and backup_age <= config.max_backup_age_hours * 3600
                and snapshot_age is not None
                and snapshot_age <= config.max_backup_age_hours * 3600
            )
            healthy = backup_fresh and integrity_verified
            failure_type = (
                None
                if healthy
                else (
                    "SnapshotIntegrityFailed"
                    if integrity_failed
                    or (snapshot_id is not None and not integrity_verified)
                    else "EvidenceStale"
                )
            )
            evidence: dict[str, Any] = {
                "schema_version": 1,
                "evidence_scope": "production_latest_backup",
                "status": "healthy" if healthy else "stale",
                "checked_at": now.isoformat(),
                "last_successful_backup": backup,
                "snapshot_id": snapshot_id,
                "backup_age_seconds": backup_age,
                "snapshot_age_seconds": snapshot_age,
                "max_backup_age_seconds": config.max_backup_age_hours * 3600,
                "integrity_verified": integrity_verified,
                "restore_evidence_counted": False,
                "failure_type": failure_type,
            }
            if not healthy:
                state["last_failure"] = {
                    "at": now.isoformat(),
                    "operation": "backup-status",
                    "error_type": failure_type,
                }
                self._save_state(config, state)
            return LifecycleStatus(evidence=evidence, healthy=healthy)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    default_root = Path(__file__).resolve().parents[2]
    parser.add_argument(
        "--root",
        "--platform-root",
        dest="platform_root",
        type=Path,
        default=default_root,
        help="mutable platform root (defaults to the source tree for development)",
    )
    parser.add_argument(
        "--control-root",
        type=Path,
        default=None,
        help="immutable control root (defaults to platform root for development)",
    )
    parser.add_argument(
        "operation", choices=("backup", "drill", "status", "backup-status")
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        config, archive_key_file = _runtime_config()
        service = LifecycleService(
            args.platform_root,
            archive_key_file,
            control_root=args.control_root,
        )
        healthy: bool | None = None
        if args.operation == "backup":
            evidence = service.backup(config)
            output: Mapping[str, Any] = {
                "status": "success",
                "snapshot_id": evidence.snapshot_id,
                "integrity_verified": True,
                "available": False,
            }
            exit_code = 0
        elif args.operation == "drill":
            output = service.drill(config)
            exit_code = 0
        elif args.operation == "status":
            result = service.status(config)
            output = dict(result.evidence)
            healthy = result.healthy
            exit_code = 0 if result.healthy else 2
        else:
            result = service.backup_status(config)
            output = dict(result.evidence)
            healthy = result.healthy
            exit_code = 0 if result.healthy else 2
        print(
            _serialize_lifecycle_cli_result(
                args.operation,
                output,
                healthy=healthy,
            )
        )
        return exit_code
    except Exception as error:
        _alert(args.operation, error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
