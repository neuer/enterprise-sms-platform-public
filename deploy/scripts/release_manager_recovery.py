"""灾难恢复围栏、观测回执、基线收养与分阶段恢复状态机。"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

from release_manager_bundle import (
    _copy_atomic,
    _validate_staging_bundle,
)
from release_manager_contracts import (
    _BOOTSTRAP_CONTAINMENT_SERVICES,
    _IMAGE_NAMES,
    _MAX_JSON_BYTES,
    _RECOVERY_DATA_SERVICES,
    _RECOVERY_RESUME_STAGES,
    _RECOVERY_STATE_NAME,
    ReleaseManagerError,
    _read_safe_bytes,
    _runtime_attr,
)
from release_manager_recovery_cli import (
    _RECOVERY_CLI_BASE_TOPOLOGY_FILES,
    _RECOVERY_CLI_PHASES,
    _RECOVERY_CLI_TLS_TOPOLOGY_FILE,
    _RECOVERY_CLI_TOPOLOGY_FIELDS,
    _RECOVERY_CLI_TOPOLOGY_FILE_FIELDS,
    _RECOVERY_GAP_FENCE_FIELDS,
    _RECOVERY_RESTORE_RECEIPT_FIELDS,
    _RECOVERY_SNAPSHOT_FIELDS,
    _RECOVERY_SNAPSHOT_FILE_FIELDS,
    _RECOVERY_STATE_FIELDS,
    _SENSITIVE_CLI_RESULT_TOKEN_RE,
    _public_recovery_topology,
    _serialize_recovery_cli_result,
)
from release_manager_recovery_prepare import _ReleaseRecoveryPrepareMixin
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

__all__ = [
    "_RECOVERY_CLI_BASE_TOPOLOGY_FILES",
    "_RECOVERY_CLI_PHASES",
    "_RECOVERY_CLI_TLS_TOPOLOGY_FILE",
    "_RECOVERY_CLI_TOPOLOGY_FIELDS",
    "_RECOVERY_CLI_TOPOLOGY_FILE_FIELDS",
    "_RECOVERY_GAP_FENCE_FIELDS",
    "_RECOVERY_RESTORE_RECEIPT_FIELDS",
    "_RECOVERY_SNAPSHOT_FIELDS",
    "_RECOVERY_SNAPSHOT_FILE_FIELDS",
    "_RECOVERY_STATE_FIELDS",
    "_ReleaseRecoveryMixin",
    "_SENSITIVE_CLI_RESULT_TOKEN_RE",
    "_public_recovery_topology",
    "_serialize_recovery_cli_result",
]


class _ReleaseRecoveryMixin(_ReleaseRecoveryPrepareMixin):
    """灾难恢复围栏建立、数据库指纹观测、双人回执收养与有序恢复。"""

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

        os_mod = _runtime_attr("os", os)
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
            validate_fn = _runtime_attr("_validate_staging_bundle", _validate_staging_bundle)
            manifest, manifest_bytes, staging_files = cast(
                tuple[ReleaseManifest, bytes, list[Path]],
                validate_fn(manifest_path, self._staging_uid()),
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
                        expected_uid=int(os_mod.geteuid()),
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
            copy_fn = _runtime_attr("_copy_atomic", _copy_atomic)
            copy_fn(
                snapshot_manifest_path,
                artifacts / "recovery-snapshot-manifest.json",
            )
            copy_fn(
                restore_receipt_path,
                artifacts / "recovery-restore-receipt.json",
            )
            copy_fn(gap_fence_path, artifacts / "recovery-gap-fence.json")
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

        os_mod = _runtime_attr("os", os)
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
                expected_uid=int(os_mod.geteuid()),
                expected_mode=0o600,
                maximum=int(_runtime_attr("_MAX_JSON_BYTES", _MAX_JSON_BYTES)),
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
