"""空主机首装、启动门禁、服务激活（含 outbox-dispatcher）、回退补偿与重启对账。"""

from __future__ import annotations

import hashlib
import hmac
import os
import stat
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

from release_manager_activation_rollback import _ReleaseActivationRollbackMixin
from release_manager_bundle import _validate_staging_bundle
from release_manager_contracts import (
    _BACKEND_SERVICES,
    _BOOTSTRAP_CONTAINMENT_SERVICES,
    _BOOTSTRAP_STATE_NAME,
    _DIRECTORY,
    _IMAGE_NAMES,
    _MAX_JSON_BYTES,
    _NOFOLLOW,
    _PRODUCTION_STORAGE_BIND_PATHS,
    _RECOVERY_STATE_NAME,
    ReconciliationDecision,
    ReleaseManagerError,
    ReleaseStepKind,
    _ActivationStepError,
    _FinalRuntimeError,
    _offline_full_update,
    _read_safe_bytes,
    _ReleaseInterrupted,
    _runtime_attr,
    _safe_id,
    activation_commands,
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

__all__ = ["_ReleaseActivationMixin"]


class _ReleaseActivationMixin(_ReleaseActivationRollbackMixin):
    """编排 postgres/redis/api/worker-*/outbox-dispatcher/beat/web 的首装、激活与回退。"""

    def assert_production_start_allowed(self) -> None:
        """普通生产启动只能恢复一个已封存、当前且无未决副作用的 release。"""

        try:
            self._assert_production_start_allowed()
        except ReleaseStoreError as exc:
            raise ReleaseManagerError("production release baseline is unavailable") from exc

    def _assert_production_start_allowed(self) -> None:
        os_mod = _runtime_attr("os", os)
        max_json_bytes = int(_runtime_attr("_MAX_JSON_BYTES", _MAX_JSON_BYTES))
        if self.mode != "production":
            raise ReleaseManagerError("production start gate is unavailable in development")
        bootstrap = self._read_bootstrap_state()
        if bootstrap is None or bootstrap.get("status") != "succeeded":
            raise ReleaseManagerError("production start requires a succeeded bootstrap baseline")
        recovery = self._read_recovery_state()
        if recovery is not None and recovery.get("status") != "succeeded":
            raise ReleaseManagerError("unfinished production recovery blocks ordinary startup")
        if recovery is not None and (
            recovery.get("release_id") != bootstrap.get("release_id")
            or recovery.get("commit") != bootstrap.get("commit")
            or recovery.get("manifest_sha256") != bootstrap.get("manifest_sha256")
            or recovery.get("production_topology") != bootstrap.get("production_topology")
        ):
            raise ReleaseManagerError("production recovery baseline binding is invalid")
        bootstrap_store = ReleaseStore(self.release_root, cast(str, bootstrap["release_id"]))
        if bootstrap_store.read_state().get("state") != ReleaseState.SUCCEEDED.value:
            raise ReleaseManagerError("production bootstrap release is not succeeded")
        bootstrap_manifest_bytes = _read_safe_bytes(
            bootstrap_store.release_dir / "manifest.json",
            expected_uid=int(os_mod.geteuid()),
            expected_mode=0o600,
            maximum=max_json_bytes,
        )
        if not hmac.compare_digest(
            hashlib.sha256(bootstrap_manifest_bytes).hexdigest(),
            cast(str, bootstrap["manifest_sha256"]),
        ):
            raise ReleaseManagerError("production bootstrap manifest binding is invalid")
        bootstrap_manifest = self._stored_manifest(bootstrap_store)
        if (
            bootstrap_manifest.commit != bootstrap.get("commit")
            or bootstrap_manifest.mode != "production"
        ):
            raise ReleaseManagerError("production bootstrap manifest binding is invalid")

        current_commit = self._current_git_commit()
        current_refs = self._root_env_refs()
        current_topology = self._production_topology()
        current_records: list[tuple[ReleaseManifest, dict[str, object]]] = []
        try:
            entries = list(os.scandir(self.release_root))
        except OSError as exc:
            raise ReleaseManagerError("production release baseline is unavailable") from exc
        for entry in entries:
            if entry.name in {_BOOTSTRAP_STATE_NAME, _RECOVERY_STATE_NAME}:
                continue
            try:
                info = entry.stat(follow_symlinks=False)
                release_id = _safe_id(entry.name, "production release id")
            except (OSError, ReleaseManagerError) as exc:
                raise ReleaseManagerError("production release baseline is unsafe") from exc
            if entry.is_symlink() or not stat.S_ISDIR(info.st_mode):
                raise ReleaseManagerError("production release baseline is unsafe")
            store = ReleaseStore(self.release_root, release_id)
            state = store.read_state()
            state_value = state.get("state")
            if state_value in {
                ReleaseState.STAGED.value,
                ReleaseState.PREPARED.value,
                ReleaseState.ACTIVATING.value,
                ReleaseState.ROLLING_BACK.value,
                ReleaseState.RECOVERY_REQUIRED.value,
            }:
                raise ReleaseManagerError("unfinished production release blocks ordinary startup")
            if state_value != ReleaseState.SUCCEEDED.value:
                continue
            manifest = self._stored_manifest(store)
            if hmac.compare_digest(manifest.commit, current_commit):
                current_records.append((manifest, state))
        if len(current_records) != 1:
            raise ReleaseManagerError(
                "production start requires exactly one current succeeded release"
            )
        current_manifest, current_state = current_records[0]
        if (
            current_manifest.mode != "production"
            or {name: current_manifest.images[name].ref for name in _IMAGE_NAMES} != current_refs
            or current_state.get("production_topology") != current_topology
            or current_state.get("verified_migration_head") != current_manifest.migration_target
        ):
            raise ReleaseManagerError("current production release baseline has drifted")
        if current_manifest.image_source == OFFLINE_IMAGE_SOURCE:
            current_store = ReleaseStore(
                self.release_root,
                current_manifest.release_id,
            )
            artifacts = current_store.release_dir / "artifacts"
            self._verify_offline_manifest_signature(
                current_manifest,
                current_store.release_dir / "manifest.json",
                artifacts,
                expected_uid=int(os_mod.geteuid()),
            )
            gate_kind, _ = self._validate_release_evidence(
                current_manifest,
                artifacts,
            )
            if gate_kind != "release":
                raise ReleaseManagerError("production offline release evidence is invalid")
            app_version = self._release_app_version(current_manifest, artifacts)
            for name in _IMAGE_NAMES:
                self._inspect_offline_image(
                    current_manifest,
                    name=name,
                    app_version=app_version,
                    allow_missing=False,
                )
        self._validate_git(current_manifest)
        if self._root_env_refs() != current_refs or self._production_topology() != current_topology:
            raise ReleaseManagerError("current production release baseline has drifted")

    @staticmethod
    def _assert_empty_production_storage_sources() -> None:
        """以逐级 no-follow 目录 FD 证明固定生产 bind 源均为空目录。"""

        if _DIRECTORY == 0 or _NOFOLLOW == 0:
            raise ReleaseManagerError("production storage bind source checks are unsupported")
        flags = os.O_RDONLY | _DIRECTORY | _NOFOLLOW
        bind_paths = cast(
            Sequence[Path],
            _runtime_attr(
                "_PRODUCTION_STORAGE_BIND_PATHS",
                _PRODUCTION_STORAGE_BIND_PATHS,
            ),
        )
        for path in bind_paths:
            descriptor = -1
            try:
                if not path.is_absolute() or ".." in path.parts:
                    raise ReleaseManagerError("production storage bind source is invalid")
                descriptor = os.open(path.anchor, flags)
                for component in path.parts[1:]:
                    child = os.open(component, flags, dir_fd=descriptor)
                    os.close(descriptor)
                    descriptor = child
                if os.listdir(descriptor):
                    raise ReleaseManagerError("production storage bind source is not empty")
            except ReleaseManagerError:
                raise
            except OSError as exc:
                raise ReleaseManagerError(
                    "production storage bind source is unavailable or unsafe"
                ) from exc
            finally:
                if descriptor >= 0:
                    os.close(descriptor)

    def _checkpoint_bootstrap(
        self,
        state: Mapping[str, object],
        *,
        status: Literal["running", "succeeded", "failed"],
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
        self._write_bootstrap_state(updated)
        return updated

    def _contain_failed_bootstrap(self, compose: Sequence[str]) -> None:
        """失败首装必须停止入口与全部消费者，同时保留数据服务和卷供取证。"""

        self._run(
            [*compose, "stop", *_BOOTSTRAP_CONTAINMENT_SERVICES],
            "production bootstrap containment stop",
        )
        for service in _BOOTSTRAP_CONTAINMENT_SERVICES:
            observed = self._run(
                [*compose, "ps", "-q", service],
                "production bootstrap containment verification",
            )
            if observed.stdout.strip():
                raise ReleaseManagerError("production bootstrap containment could not be verified")

    def bootstrap(self, manifest_path: Path, *, confirmed_empty_host: bool) -> dict[str, object]:
        """从已审计基线清单启动空生产主机，并固化为首个 succeeded release。"""

        os_mod = _runtime_attr("os", os)
        if self.mode != "production" or not confirmed_empty_host:
            raise ReleaseManagerError(
                "production bootstrap requires explicit empty-host confirmation"
            )
        validate_fn = _runtime_attr("_validate_staging_bundle", _validate_staging_bundle)
        manifest, manifest_bytes, staging_files = cast(
            tuple[ReleaseManifest, bytes, list[Path]],
            validate_fn(manifest_path, self._staging_uid()),
        )
        manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
        if manifest.mode != "production":
            raise ReleaseManagerError("production bootstrap manifest mode is invalid")
        if (
            any(image.changed for image in manifest.images.values())
            or manifest.migration_from != manifest.migration_target
            or manifest.migration_compatibility is not MigrationCompatibility.NONE
        ):
            raise ReleaseManagerError("production bootstrap requires a no-delta baseline manifest")
        self._verify_offline_manifest_signature(
            manifest,
            manifest_path,
            manifest_path.parent,
            expected_uid=self._staging_uid(),
        )
        production_topology = self._production_topology()

        ReleaseStore._ensure_directory(self.release_root)
        existing = self._read_bootstrap_state()
        if existing is not None:
            if (
                existing["status"] != "succeeded"
                or existing["release_id"] != manifest.release_id
                or existing["commit"] != manifest.commit
                or existing["manifest_sha256"] != manifest_sha256
                or existing["production_topology"] != production_topology
            ):
                raise ReleaseManagerError("production bootstrap requires manual recovery")
            entries = {entry.name for entry in os.scandir(self.release_root)}
            if entries != {_BOOTSTRAP_STATE_NAME, manifest.release_id}:
                raise ReleaseManagerError("production bootstrap state directory drifted")
            if self.status(manifest.release_id).get("state") != ReleaseState.SUCCEEDED.value:
                raise ReleaseManagerError("production bootstrap baseline is not succeeded")
            return cast(dict[str, object], existing)

        with os.scandir(self.release_root) as directory_entries:
            release_root_is_empty = next(directory_entries, None) is None
        if not release_root_is_empty:
            raise ReleaseManagerError("production bootstrap release root is not empty")
        self._assert_empty_production_storage_sources()
        target_refs = {name: manifest.images[name].ref for name in _IMAGE_NAMES}
        original_env = self._read_environment_bytes()
        target_env = self._render_target_env(original_env, manifest)
        self._validate_git(manifest)
        self._validate_migration_direction(manifest)
        compose = self._compose()
        containers = self._run(
            compose + ["ps", "--all", "-q"],
            "production bootstrap container inventory",
        )
        volumes = self._run(
            [
                "docker",
                "volume",
                "ls",
                "--quiet",
                "--filter",
                "name=sms-platform_",
            ],
            "production bootstrap volume inventory",
        )
        if containers.stdout.strip() or volumes.stdout.strip():
            raise ReleaseManagerError("production bootstrap host is not empty")

        store = ReleaseStore(self.release_root, manifest.release_id)
        now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        state: dict[str, object] = {
            "schema_version": 1,
            "status": "running",
            "release_id": manifest.release_id,
            "commit": manifest.commit,
            "manifest_sha256": manifest_sha256,
            "production_topology": production_topology,
            "phase": "freezing_bundle",
            "started_at": now,
            "updated_at": now,
            "failure_type": None,
        }
        self._write_bootstrap_state(state)
        self._bootstrap_execution_release_id = manifest.release_id
        try:
            self._active_store = store
            self._freeze_bootstrap_bundle(
                manifest_path,
                manifest_bytes,
                staging_files,
                store,
            )
            store.checkpoint(
                ReleaseState.STAGED,
                production_topology=production_topology,
                release_kind="bootstrap",
            )
            state = self._checkpoint_bootstrap(
                state,
                status="running",
                phase="validated",
            )
            artifacts = store.release_dir / "artifacts"
            self._verify_offline_manifest_signature(
                manifest,
                store.release_dir / "manifest.json",
                artifacts,
                expected_uid=int(os_mod.geteuid()),
            )
            gate_kind, _ = self._validate_release_evidence(manifest, artifacts)
            if gate_kind != "release":
                raise ReleaseManagerError("production bootstrap requires release evidence")
            if self._validate_data_evidence(manifest, artifacts) is not None:
                raise ReleaseManagerError("production bootstrap cannot replace data images")
            self._validate_backup_evidence(manifest, artifacts)
            self._target_images(manifest, artifacts)
            if self._production_topology() != production_topology:
                raise ReleaseManagerError("production bootstrap topology drifted")
            self._snapshot_environment(store)
            store.record_intent("env_replace", {"source": "bootstrap_manifest"})
            self._replace_environment(target_env)
            store.record_observation("env_replace", {"completed": True})
            if self._root_env_refs() != target_refs:
                raise ReleaseManagerError("production bootstrap root env drifted")
            state = self._checkpoint_bootstrap(
                state,
                status="running",
                phase="env_configured",
            )
            commands = (
                ("compose_config", compose + ["config", "--quiet"]),
                (
                    "data_services",
                    compose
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
                ),
                ("migration", compose + ["run", "--rm", "migrate"]),
                (
                    "application_services",
                    compose
                    + [
                        "up",
                        "--no-build",
                        "-d",
                        "--no-deps",
                        "--wait",
                        "--wait-timeout",
                        "120",
                        *_BACKEND_SERVICES,
                        "web",
                    ],
                ),
            )
            for phase, command in commands:
                if self._stop_signal is not None:
                    raise _ReleaseInterrupted("production bootstrap interrupted")
                state = self._checkpoint_bootstrap(state, status="running", phase=phase)
                self._run(command, f"production bootstrap {phase}")
            if self._stop_signal is not None:
                raise _ReleaseInterrupted("production bootstrap interrupted")
            state = self._checkpoint_bootstrap(state, status="running", phase="seal_release")
            if self._production_topology() != production_topology:
                raise ReleaseManagerError("production bootstrap topology drifted")
            self._resume_staged(store, manifest)
            self.activate(manifest.release_id)
            return self._checkpoint_bootstrap(state, status="succeeded", phase="complete")
        except BaseException as exc:
            containment_failed = False
            try:
                self._contain_failed_bootstrap(compose)
            except BaseException:
                containment_failed = True
            with suppress(Exception):
                self._checkpoint_bootstrap(
                    state,
                    status="failed",
                    phase=("containment_failed" if containment_failed else "contained"),
                    failure_type=(
                        "BootstrapContainmentFailed" if containment_failed else type(exc).__name__
                    ),
                )
            if not isinstance(exc, Exception):
                raise
            raise ReleaseManagerError(
                f"production bootstrap failed ({type(exc).__name__})"
            ) from exc
        finally:
            self._active_store = None
            self._bootstrap_execution_release_id = None

    def activate(self, release_id: str) -> None:
        self._assert_bootstrap_mutation_allowed(release_id)
        store = ReleaseStore(self.release_root, release_id)
        state = store.read_state()
        if state.get("state") != ReleaseState.PREPARED.value:
            raise ReleaseManagerError("release is not prepared for activation")
        self._assert_production_topology(state)
        manifest = self._stored_manifest(store)
        self._validate_release_runtime_context(manifest)
        if self.mode == "production":
            self._validate_git(manifest)
        self._ensure_not_stopped(
            store,
            ReleaseState.PREPARED,
            next_step="activation_preflight",
        )
        store.transition(ReleaseState.PREPARED, ReleaseState.ACTIVATING)
        try:
            self._active_store = store
            self._preflight_activation(store, manifest)
        except Exception as exc:
            with suppress(Exception):
                store.transition(
                    ReleaseState.ACTIVATING,
                    ReleaseState.RECOVERY_REQUIRED,
                    failure_type=type(exc).__name__,
                )
            raise ReleaseManagerError("release activation ended in recovery_required") from exc
        finally:
            self._active_store = None
        try:
            plan = self.configure_activation(release_id)
        except Exception as exc:
            self._compensate(
                store,
                manifest,
                _ActivationStepError(ReleaseStepKind.VERIFY),
            )
            raise ReleaseManagerError("release activation failed") from exc
        commands = activation_commands(
            self.root,
            plan,
            compose=self._compose(),
            no_build=self.mode == "production",
        )
        for step, command in zip(plan, commands, strict=True):
            self._ensure_not_stopped(
                store,
                ReleaseState.ACTIVATING,
                next_step=step.kind.value,
            )
            try:
                self._run_activation_step(store, manifest, step, command)
            except _ActivationStepError as exc:
                self._compensate(store, manifest, exc)
        self._ensure_not_stopped(
            store,
            ReleaseState.ACTIVATING,
            next_step="finalize",
        )
        store.transition(
            ReleaseState.ACTIVATING,
            ReleaseState.SUCCEEDED,
            verified_migration_head=manifest.migration_target,
        )

    def status(self, release_id: str) -> dict[str, object]:
        try:
            return ReleaseStore(self.release_root, release_id).read_state()
        except ReleaseStoreError as exc:
            raise ReleaseManagerError("release status is unavailable") from exc

    def resume(self, release_id: str) -> None:
        self._assert_bootstrap_mutation_allowed(release_id)
        store = ReleaseStore(self.release_root, release_id)
        state = store.read_state()
        state_value = state.get("state")
        if state_value in {
            ReleaseState.SUCCEEDED.value,
            ReleaseState.ROLLED_BACK.value,
        }:
            self._assert_production_topology(state)
            return
        if state_value == ReleaseState.RECOVERY_REQUIRED.value:
            raise ReleaseManagerError("recovery_required release refuses automatic resume")
        if state_value == ReleaseState.FAILED.value:
            raise ReleaseManagerError("failed release cannot be resumed")
        manifest = self._stored_manifest(store)
        self._validate_release_runtime_context(manifest)
        if self.mode == "production":
            self._validate_git(manifest)
        if state_value == ReleaseState.STAGED.value:
            if self.mode == "production":
                self._validate_staged_production_release(store, manifest, state)
            self._resume_staged(store, manifest)
            self.activate(release_id)
            return
        if state_value not in {
            ReleaseState.PREPARED.value,
            ReleaseState.ACTIVATING.value,
            ReleaseState.ROLLING_BACK.value,
        }:
            raise ReleaseManagerError("release state is unknown")
        self._assert_production_topology(state)
        current = ReleaseState(state_value)
        self._ensure_not_stopped(store, current, next_step="reconcile")
        observed = self._observe_release_runtime(store, manifest)
        decision = self._reconcile_runtime(store.read_state(), observed)
        if decision is ReconciliationDecision.RECOVERY_REQUIRED:
            self._mark_recovery_required(store, current, reason="reconciliation")
            raise ReleaseManagerError("release resume ended in recovery_required")
        if decision is ReconciliationDecision.FINALIZE:
            prepared_without_activation_evidence = current is ReleaseState.PREPARED
            if current is ReleaseState.PREPARED:
                store.transition(ReleaseState.PREPARED, ReleaseState.ACTIVATING)
                current = ReleaseState.ACTIVATING
            if current is ReleaseState.ACTIVATING:
                try:
                    self._verify_final_runtime(store, manifest)
                except _FinalRuntimeError as exc:
                    self._compensate(
                        store,
                        manifest,
                        _ActivationStepError(
                            ReleaseStepKind.VERIFY,
                            ambiguous=exc.ambiguous or prepared_without_activation_evidence,
                        ),
                    )
                except Exception:
                    self._compensate(
                        store,
                        manifest,
                        _ActivationStepError(ReleaseStepKind.VERIFY, ambiguous=True),
                    )
                store.transition(
                    ReleaseState.ACTIVATING,
                    ReleaseState.SUCCEEDED,
                    verified_migration_head=manifest.migration_target,
                )
                return
            if current is ReleaseState.ROLLING_BACK:
                store.transition(
                    ReleaseState.ROLLING_BACK,
                    ReleaseState.ROLLED_BACK,
                    residual_changes=store.read_state().get("residual_changes", []),
                )
                return
        if decision is ReconciliationDecision.ROLLBACK:
            self.rollback(release_id)
            return
        if decision is ReconciliationDecision.RESUME:
            if current is ReleaseState.PREPARED:
                self.activate(release_id)
            else:
                self._resume_forward(store, manifest, observed)
            return
        raise ReleaseManagerError("release reconciliation decision is invalid")

    def rollback(self, release_id: str) -> None:
        self._assert_bootstrap_mutation_allowed(release_id)
        store = ReleaseStore(self.release_root, release_id)
        state = store.read_state()
        state_value = state.get("state")
        if state_value in {
            ReleaseState.STAGED.value,
            ReleaseState.FAILED.value,
        }:
            return
        if state_value == ReleaseState.ROLLED_BACK.value:
            self._assert_production_topology(state)
            return
        self._assert_production_topology(state)
        if state_value == ReleaseState.RECOVERY_REQUIRED.value:
            raise ReleaseManagerError("recovery_required release refuses automatic rollback")
        if state_value == ReleaseState.SUCCEEDED.value:
            raise ReleaseManagerError("succeeded release requires a forward rollback candidate")
        manifest = self._stored_manifest(store)
        self._validate_release_runtime_context(manifest)
        if self.mode == "production":
            self._validate_git(manifest)
        if manifest.image_source == OFFLINE_IMAGE_SOURCE and not _offline_full_update(manifest):
            raise ReleaseManagerError(
                "offline automatic rollback requires a supported all-four update"
            )
        already_rolling_back = state_value == ReleaseState.ROLLING_BACK.value
        if state_value == ReleaseState.PREPARED.value:
            self._ensure_not_stopped(
                store,
                ReleaseState.PREPARED,
                next_step="rollback",
            )
            self._snapshot_environment(store)
            store.transition(ReleaseState.PREPARED, ReleaseState.ACTIVATING)
        elif state_value not in {
            ReleaseState.ACTIVATING.value,
            ReleaseState.ROLLING_BACK.value,
        }:
            raise ReleaseManagerError("release state is unknown")
        self._record_rollback_runtime_effects(
            store,
            manifest,
            already_rolling_back=already_rolling_back,
        )
        failure_name = state.get("failure_step")
        try:
            failure_kind = (
                ReleaseStepKind(failure_name)
                if isinstance(failure_name, str)
                else ReleaseStepKind.RUN_MIGRATE
            )
        except (TypeError, ValueError):
            failure_kind = ReleaseStepKind.RUN_MIGRATE
        self._compensate(
            store,
            manifest,
            _ActivationStepError(failure_kind),
            already_rolling_back=already_rolling_back,
        )
