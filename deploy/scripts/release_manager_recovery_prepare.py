"""灾难恢复围栏建立（start_recovery）与待批回执观测模板生成（observe_recovery）Mixin。"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from release_manager_bundle import _validate_staging_bundle
from release_manager_contracts import (
    _IMAGE_NAMES,
    _RECOVERY_DATA_SERVICES,
    _RECOVERY_STATE_NAME,
    ReleaseManagerError,
    _runtime_attr,
)
from release_manager_recovery_cli import _RECOVERY_STATE_FIELDS
from release_manager_recovery_evidence import _ReleaseRecoveryEvidenceMixin
from release_manifest import (
    OFFLINE_IMAGE_SOURCE,
    MigrationCompatibility,
    ReleaseManifest,
)
from release_store import (
    ReleaseStore,
    ReleaseStoreError,
)


class _ReleaseRecoveryPrepareMixin(_ReleaseRecoveryEvidenceMixin):
    """封装持久恢复围栏启动、数据服务就绪与只读恢复回执模板采样。"""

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

        os_mod = _runtime_attr("os", os)
        if self.mode != "production" or not confirmed_recovered_host:
            raise ReleaseManagerError(
                "recovery start requires explicit recovered-host confirmation"
            )
        try:
            ReleaseStore._validate_directory(self.release_root)
            if self._read_bootstrap_state() is not None:
                raise ReleaseManagerError("recovery start refuses an initialized release host")
            entries = {entry.name for entry in os.scandir(self.release_root)}
            validate_fn = _runtime_attr("_validate_staging_bundle", _validate_staging_bundle)
            manifest, manifest_bytes, staging_files = cast(
                tuple[ReleaseManifest, bytes, list[Path]],
                validate_fn(manifest_path, self._staging_uid()),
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
                        expected_uid=int(os_mod.geteuid()),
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
            validate_fn = _runtime_attr("_validate_staging_bundle", _validate_staging_bundle)
            manifest, manifest_bytes, _ = cast(
                tuple[ReleaseManifest, bytes, list[Path]],
                validate_fn(manifest_path, self._staging_uid()),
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
