"""单步激活执行、失败回退补偿、运行态效果补记与中断恢复推进 Mixin。"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from contextlib import suppress
from datetime import UTC, datetime
from typing import NoReturn, cast

from release_manager_activation_runtime import _ReleaseActivationRuntimeMixin
from release_manager_contracts import (
    _MAX_JSON_BYTES,
    ReleaseManagerError,
    ReleaseStep,
    ReleaseStepKind,
    RuntimeObservation,
    _ActivationStepError,
    _FinalRuntimeError,
    _offline_full_update,
    _read_safe_bytes,
    _ReleaseInterrupted,
    _runtime_attr,
    _service_image_name,
    activation_commands,
    build_activation_plan,
)
from release_manifest import (
    OFFLINE_IMAGE_SOURCE,
    MigrationCompatibility,
    ReleaseManifest,
)
from release_store import (
    ReleaseState,
    ReleaseStore,
)


class _ReleaseActivationRollbackMixin(_ReleaseActivationRuntimeMixin):
    """封装激活步骤执行、回退补偿状态机、效果补记与 staged/activating 恢复推进。"""

    def _run_activation_step(
        self,
        store: ReleaseStore,
        manifest: ReleaseManifest,
        step: ReleaseStep,
        command: Sequence[str],
    ) -> None:
        try:
            store.record_intent(step.kind.value, {"services": list(step.services)})
        except Exception as exc:
            raise _ActivationStepError(step.kind) from exc
        if step.kind is ReleaseStepKind.VERIFY:
            try:
                self._verify_final_runtime(store, manifest)
            except _FinalRuntimeError as exc:
                raise _ActivationStepError(step.kind, ambiguous=exc.ambiguous) from exc
            except Exception as exc:
                raise _ActivationStepError(step.kind, ambiguous=True) from exc
            result = subprocess.CompletedProcess(list(command), 0, "", "")
        else:
            try:
                result = self.runner.run(command, cwd=self.root)
            except Exception as exc:
                raise _ActivationStepError(step.kind) from exc
        if result.returncode == 0:
            if step.kind is ReleaseStepKind.RUN_MIGRATE:
                try:
                    migration_state = self._observe_migration_state(store, manifest)
                except Exception as exc:
                    raise _ActivationStepError(step.kind, ambiguous=True) from exc
                if migration_state != "target":
                    raise _ActivationStepError(step.kind, ambiguous=True)
            try:
                store.record_observation(
                    step.kind.value,
                    {"completed": True, "services": list(step.services)},
                )
            except Exception as exc:
                raise _ActivationStepError(step.kind, ambiguous=True) from exc
            return
        ambiguous = False
        if step.kind in {
            ReleaseStepKind.RECREATE_POSTGRES,
            ReleaseStepKind.RECREATE_REDIS,
            ReleaseStepKind.RECREATE_BACKEND,
            ReleaseStepKind.RECREATE_WEB,
        }:
            try:
                runtime = self._observe_step_runtime(store, manifest, step)
                if runtime == "target":
                    store.record_observation(
                        step.kind.value,
                        {
                            "completed": True,
                            "healthy": False,
                            "services": list(step.services),
                        },
                    )
                elif runtime != "original":
                    ambiguous = True
            except Exception as exc:
                raise _ActivationStepError(step.kind, ambiguous=True) from exc
        raise _ActivationStepError(step.kind, ambiguous=ambiguous)

    def _write_compensation_env(
        self,
        store: ReleaseStore,
        manifest: ReleaseManifest,
        keep_data: set[str],
    ) -> None:
        os_mod = _runtime_attr("os", os)
        snapshot = self._read_snapshot(store)
        refs = cast(dict[str, str], snapshot["current_refs"]).copy()
        for name in keep_data:
            refs[name] = manifest.images[name].ref
        original = _read_safe_bytes(
            store.release_dir / "original.env",
            expected_uid=int(os_mod.geteuid()),
            expected_mode=0o600,
            maximum=int(_runtime_attr("_MAX_JSON_BYTES", _MAX_JSON_BYTES)),
        )
        store.record_intent("compensation_env", {"retained_data": sorted(keep_data)})
        self._replace_environment(self._render_env_refs(original, refs))
        store.record_observation("compensation_env", {"completed": True})
        config = self.runner.run(self._compose() + ["config", "--quiet"], cwd=self.root)
        if config.returncode != 0:
            raise ReleaseManagerError("compensation configuration failed")
        store.record_observation("compensation_config", {"completed": True})

    def _verify_compensation_result(
        self,
        store: ReleaseStore,
        manifest: ReleaseManifest,
        keep_data: set[str],
        migration_state: str,
    ) -> None:
        """补偿终态必须由 env、容器与 migration 三方观察共同证明。"""

        snapshot = self._read_snapshot(store)
        expected_refs = cast(dict[str, str], snapshot["current_refs"]).copy()
        for name in keep_data:
            expected_refs[name] = manifest.images[name].ref
        if self._root_env_refs() != expected_refs:
            raise ReleaseManagerError("compensation env verification failed")

        recreation = {
            ReleaseStepKind.RECREATE_POSTGRES,
            ReleaseStepKind.RECREATE_REDIS,
            ReleaseStepKind.RECREATE_BACKEND,
            ReleaseStepKind.RECREATE_WEB,
        }
        for step in build_activation_plan(manifest):
            if step.kind not in recreation:
                continue
            observed, healthy = self._observe_step_runtime_status(store, manifest, step)
            image_name = _service_image_name(step.services[0])
            if not manifest.images[image_name].changed:
                allowed = {"original", "target"}
            elif image_name in keep_data:
                allowed = {"target"}
            else:
                allowed = {"original"}
            if observed not in allowed or not healthy:
                raise ReleaseManagerError("compensation runtime verification failed")

        observed_migration = self._observe_migration_state(store, manifest)
        expected_migration = (
            "target"
            if manifest.migration_from == manifest.migration_target or migration_state == "target"
            else "original"
        )
        if observed_migration != expected_migration:
            raise ReleaseManagerError("compensation migration verification failed")
        store.record_observation(
            "compensation_final",
            {
                "completed": True,
                "migration": expected_migration,
                "retained_data": sorted(keep_data),
            },
        )

    def _mark_recovery_required(
        self,
        store: ReleaseStore,
        current: ReleaseState,
        *,
        reason: str,
    ) -> None:
        if current is ReleaseState.PREPARED:
            store.transition(ReleaseState.PREPARED, ReleaseState.ACTIVATING)
            current = ReleaseState.ACTIVATING
        store.transition(current, ReleaseState.RECOVERY_REQUIRED, failure_type=reason)

    def _resume_forward(
        self,
        store: ReleaseStore,
        manifest: ReleaseManifest,
        observed: RuntimeObservation,
    ) -> None:
        if observed.env_state == "original":
            self.configure_activation(manifest.release_id)
        elif observed.env_state == "target":
            store.record_intent("resume_config", {"source": "runtime"})
            result = self.runner.run(self._compose() + ["config", "--quiet"], cwd=self.root)
            if result.returncode != 0:
                self._mark_recovery_required(
                    store,
                    ReleaseState.ACTIVATING,
                    reason="resume_config",
                )
                raise ReleaseManagerError("release resume ended in recovery_required")
            store.record_observation("resume_config", {"completed": True})
        else:
            self._mark_recovery_required(
                store,
                ReleaseState.ACTIVATING,
                reason="env_ambiguity",
            )
            raise ReleaseManagerError("release resume ended in recovery_required")

        plan = build_activation_plan(manifest)
        commands = activation_commands(
            self.root,
            plan,
            compose=self._compose(),
            no_build=self.mode == "production",
        )
        completed = self._completed_steps(store)
        recreation = {
            ReleaseStepKind.RECREATE_POSTGRES,
            ReleaseStepKind.RECREATE_REDIS,
            ReleaseStepKind.RECREATE_BACKEND,
            ReleaseStepKind.RECREATE_WEB,
        }
        for step, command in zip(plan, commands, strict=True):
            self._ensure_not_stopped(
                store,
                ReleaseState.ACTIVATING,
                next_step=step.kind.value,
            )
            if step.kind in completed:
                if step.kind in recreation:
                    state, healthy = self._observe_step_runtime_status(store, manifest, step)
                    if state != "target" or not healthy:
                        self._mark_recovery_required(
                            store,
                            ReleaseState.ACTIVATING,
                            reason="completed_step_drift",
                        )
                        raise ReleaseManagerError("release resume ended in recovery_required")
                elif step.kind is ReleaseStepKind.RUN_MIGRATE:
                    migration = self._observe_migration_state(store, manifest)
                    if migration != "target":
                        self._mark_recovery_required(
                            store,
                            ReleaseState.ACTIVATING,
                            reason="migration_drift",
                        )
                        raise ReleaseManagerError("release resume ended in recovery_required")
                continue
            if step.kind in recreation:
                state, healthy = self._observe_step_runtime_status(store, manifest, step)
                if state == "target" and healthy:
                    store.record_observation(
                        step.kind.value,
                        {
                            "completed": True,
                            "recovered": True,
                            "services": list(step.services),
                        },
                    )
                    completed.add(step.kind)
                    continue
                if state not in {"original", "stopped"}:
                    self._mark_recovery_required(
                        store,
                        ReleaseState.ACTIVATING,
                        reason="runtime_ambiguity",
                    )
                    raise ReleaseManagerError("release resume ended in recovery_required")
            elif step.kind is ReleaseStepKind.RUN_MIGRATE:
                migration = self._observe_migration_state(store, manifest)
                if migration == "target":
                    store.record_observation(
                        step.kind.value,
                        {"completed": True, "recovered": True},
                    )
                    completed.add(step.kind)
                    continue
                if migration != "original":
                    self._mark_recovery_required(
                        store,
                        ReleaseState.ACTIVATING,
                        reason="migration_ambiguity",
                    )
                    raise ReleaseManagerError("release resume ended in recovery_required")
            try:
                self._run_activation_step(store, manifest, step, command)
            except _ActivationStepError as exc:
                self._compensate(store, manifest, exc)
            completed.add(step.kind)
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

    def _resume_staged(self, store: ReleaseStore, manifest: ReleaseManifest) -> None:
        os_mod = _runtime_attr("os", os)
        self._ensure_not_stopped(
            store,
            ReleaseState.STAGED,
            next_step="prepare",
        )
        try:
            self._active_store = store
            artifacts = store.release_dir / "artifacts"
            self._verify_offline_manifest_signature(
                manifest,
                store.release_dir / "manifest.json",
                artifacts,
                expected_uid=int(os_mod.geteuid()),
            )
            current_commit = self._validate_git(manifest)
            self._validate_migration_direction(manifest)
            current_refs = self._current_refs(manifest)
            release_gate_kind, release_scan_performed = self._validate_release_evidence(
                manifest,
                artifacts,
            )
            data_evidence = self._validate_data_evidence(manifest, artifacts)
            self._validate_backup_evidence(manifest, artifacts)
            target_ids = self._target_images(manifest, artifacts)
            container_ids, image_ids, service_container_ids = self._current_runtime(current_refs)
            self._validate_data_majors(data_evidence)
            migration_head = self._migration_head(manifest)
            self._write_snapshot(
                store,
                current_commit=current_commit,
                current_refs=current_refs,
                container_ids=container_ids,
                image_ids=image_ids,
                migration_head=migration_head,
                manifest=manifest,
                service_container_ids=service_container_ids,
                target_image_ids=target_ids,
            )
            prepared_fields: dict[str, object] = {
                "prepared_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "release_gate_kind": release_gate_kind,
                "control_smoke_only": release_gate_kind == "release_control_smoke",
                "release_scan_performed": release_scan_performed,
            }
            if self.mode == "production":
                prepared_fields["production_topology"] = self._production_topology()
            store.transition(
                ReleaseState.STAGED,
                ReleaseState.PREPARED,
                **prepared_fields,
            )
        except _ReleaseInterrupted:
            raise
        except Exception as exc:
            with suppress(Exception):
                store.transition(
                    ReleaseState.STAGED,
                    ReleaseState.FAILED,
                    failure_type=type(exc).__name__,
                )
            raise ReleaseManagerError("staged release resume failed") from exc
        finally:
            self._active_store = None

    def _compensate(
        self,
        store: ReleaseStore,
        manifest: ReleaseManifest,
        failure: _ActivationStepError,
        *,
        already_rolling_back: bool = False,
    ) -> None:
        if manifest.image_source == OFFLINE_IMAGE_SOURCE and not _offline_full_update(manifest):
            current = ReleaseState.ROLLING_BACK if already_rolling_back else ReleaseState.ACTIVATING
            with suppress(Exception):
                store.transition(
                    current,
                    ReleaseState.RECOVERY_REQUIRED,
                    failure_step=failure.kind.value,
                    failure_type="offline_automatic_rollback_unsupported",
                )
            raise ReleaseManagerError(
                "offline automatic rollback requires a supported all-four update"
            )
        if failure.ambiguous:
            current = ReleaseState.ROLLING_BACK if already_rolling_back else ReleaseState.ACTIVATING
            store.transition(
                current,
                ReleaseState.RECOVERY_REQUIRED,
                failure_step=failure.kind.value,
            )
            raise ReleaseManagerError("release activation ended in recovery_required")
        completed = self._completed_steps(store)
        migration_state = "original"
        if manifest.migration_from != manifest.migration_target and (
            ReleaseStepKind.RUN_MIGRATE in completed or failure.kind is ReleaseStepKind.RUN_MIGRATE
        ):
            migration_state = self._observe_migration_state(store, manifest)
            if migration_state == "ambiguous":
                current = (
                    ReleaseState.ROLLING_BACK if already_rolling_back else ReleaseState.ACTIVATING
                )
                store.transition(
                    current,
                    ReleaseState.RECOVERY_REQUIRED,
                    failure_step=failure.kind.value,
                )
                raise ReleaseManagerError("release activation ended in recovery_required")
        later_stateless_failure = failure.kind in {
            ReleaseStepKind.RECREATE_BACKEND,
            ReleaseStepKind.RECREATE_WEB,
            ReleaseStepKind.VERIFY,
        }
        keep_data = {
            name
            for name, kind in (
                ("postgres", ReleaseStepKind.RECREATE_POSTGRES),
                ("redis", ReleaseStepKind.RECREATE_REDIS),
            )
            if later_stateless_failure and kind in completed
        }
        if migration_state == "target":
            keep_data.update(
                name for name in ("postgres", "redis") if manifest.images[name].changed
            )
        residual = [f"image:{name}" for name in ("postgres", "redis") if name in keep_data]
        if migration_state == "target":
            if manifest.migration_compatibility is not MigrationCompatibility.EXPAND:
                current = (
                    ReleaseState.ROLLING_BACK if already_rolling_back else ReleaseState.ACTIVATING
                )
                store.transition(
                    current,
                    ReleaseState.RECOVERY_REQUIRED,
                    failure_step=failure.kind.value,
                )
                raise ReleaseManagerError("release activation ended in recovery_required")
            residual.append(f"migration:{manifest.migration_target}")
        if not already_rolling_back:
            store.transition(
                ReleaseState.ACTIVATING,
                ReleaseState.ROLLING_BACK,
                failure_step=failure.kind.value,
            )
        try:
            self._ensure_not_stopped(
                store,
                ReleaseState.ROLLING_BACK,
                next_step="compensation_env",
            )
            self._write_compensation_env(store, manifest, keep_data)
            restore_kinds: list[ReleaseStepKind] = []
            if ReleaseStepKind.RECREATE_WEB in completed:
                restore_kinds.append(ReleaseStepKind.RECREATE_WEB)
            if (
                ReleaseStepKind.RECREATE_BACKEND in completed
                or ReleaseStepKind.QUIESCE_BACKEND in completed
            ):
                restore_kinds.append(ReleaseStepKind.RECREATE_BACKEND)
            if ReleaseStepKind.RECREATE_REDIS in completed and "redis" not in keep_data:
                restore_kinds.append(ReleaseStepKind.RECREATE_REDIS)
            if ReleaseStepKind.RECREATE_POSTGRES in completed and "postgres" not in keep_data:
                restore_kinds.append(ReleaseStepKind.RECREATE_POSTGRES)
            plan_by_kind = {step.kind: step for step in build_activation_plan(manifest)}
            compensated = {
                event["details"].get("group")
                for event in self._read_events(store)
                if event["kind"] == "observation"
                and event["step"] == "compensate"
                and event["details"].get("completed") is True
            }
            for kind in restore_kinds:
                if kind.value in compensated:
                    continue
                step = plan_by_kind[kind]
                command = activation_commands(
                    self.root,
                    [step],
                    compose=self._compose(),
                    no_build=self.mode == "production",
                )[0]
                self._ensure_not_stopped(
                    store,
                    ReleaseState.ROLLING_BACK,
                    next_step=f"compensate_{kind.value}",
                )
                store.record_intent(
                    "compensate", {"group": kind.value, "services": list(step.services)}
                )
                result = self.runner.run(command, cwd=self.root)
                if result.returncode != 0:
                    raise ReleaseManagerError("service compensation failed")
                store.record_observation("compensate", {"completed": True, "group": kind.value})
            self._verify_compensation_result(
                store,
                manifest,
                keep_data,
                migration_state,
            )
            store.transition(
                ReleaseState.ROLLING_BACK,
                ReleaseState.ROLLED_BACK,
                residual_changes=residual,
            )
        except _ReleaseInterrupted:
            raise
        except Exception as exc:
            with suppress(Exception):
                store.transition(
                    ReleaseState.ROLLING_BACK,
                    ReleaseState.RECOVERY_REQUIRED,
                    failure_type=type(exc).__name__,
                    residual_changes=residual,
                )
            raise ReleaseManagerError("release activation ended in recovery_required") from exc
        raise ReleaseManagerError("release activation ended in rolled_back")

    def _record_rollback_runtime_effects(
        self,
        store: ReleaseStore,
        manifest: ReleaseManifest,
        *,
        already_rolling_back: bool,
    ) -> None:
        """显式回退前以运行态补齐已生效但尚未落 observation 的步骤。"""

        current = ReleaseState.ROLLING_BACK if already_rolling_back else ReleaseState.ACTIVATING

        def fail_closed() -> NoReturn:
            store.transition(
                current,
                ReleaseState.RECOVERY_REQUIRED,
                failure_type="rollback_runtime_ambiguity",
            )
            raise ReleaseManagerError(
                "release rollback runtime is ambiguous; manual recovery required"
            )

        events = self._read_events(store)
        plan = build_activation_plan(manifest)
        plan_by_kind = {step.kind: step for step in plan}
        recreation = {
            ReleaseStepKind.RECREATE_POSTGRES,
            ReleaseStepKind.RECREATE_REDIS,
            ReleaseStepKind.RECREATE_BACKEND,
            ReleaseStepKind.RECREATE_WEB,
        }
        side_effects = recreation | {
            ReleaseStepKind.QUIESCE_BACKEND,
            ReleaseStepKind.RUN_MIGRATE,
        }
        pending_activation: set[ReleaseStepKind] = set()
        pending_compensation: set[ReleaseStepKind] = set()
        for event in events:
            try:
                event_step = ReleaseStepKind(cast(str, event["step"]))
            except (TypeError, ValueError):
                event_step = None
            if event_step in side_effects:
                if event["kind"] == "intent":
                    pending_activation.add(event_step)
                elif event["details"].get("completed") is True:
                    pending_activation.discard(event_step)
            if event["step"] != "compensate":
                continue
            group = event["details"].get("group")
            try:
                compensation_kind = ReleaseStepKind(cast(str, group))
            except (TypeError, ValueError):
                fail_closed()
            if compensation_kind not in recreation:
                fail_closed()
            if event["kind"] == "intent":
                pending_compensation.add(compensation_kind)
            elif event["details"].get("completed") is True:
                pending_compensation.discard(compensation_kind)

        for kind in sorted(pending_compensation, key=lambda value: value.value):
            step = plan_by_kind.get(kind)
            if step is None:
                fail_closed()
            try:
                observed, healthy = self._observe_step_runtime_status(
                    store,
                    manifest,
                    step,
                )
            except Exception:
                fail_closed()
            image_name = _service_image_name(step.services[0])
            if not manifest.images[image_name].changed:
                if observed not in {"original", "target"} or not healthy:
                    fail_closed()
                store.record_observation(
                    "compensate",
                    {
                        "completed": True,
                        "group": kind.value,
                        "recovered": True,
                    },
                )
                continue
            if observed == "original" and healthy:
                store.record_observation(
                    "compensate",
                    {
                        "completed": True,
                        "group": kind.value,
                        "recovered": True,
                    },
                )
                continue
            if observed == "target":
                continue
            fail_closed()

        for kind in sorted(pending_activation, key=lambda value: value.value):
            if kind is ReleaseStepKind.RUN_MIGRATE:
                continue
            if kind is ReleaseStepKind.QUIESCE_BACKEND:
                step = plan_by_kind.get(ReleaseStepKind.RECREATE_BACKEND)
            else:
                step = plan_by_kind.get(kind)
            if step is None:
                fail_closed()
            try:
                observed, healthy = self._observe_step_runtime_status(
                    store,
                    manifest,
                    step,
                )
            except Exception:
                fail_closed()
            if kind is ReleaseStepKind.QUIESCE_BACKEND:
                if observed == "stopped":
                    store.record_observation(
                        kind.value,
                        {
                            "completed": True,
                            "recovered": True,
                            "services": list(step.services),
                        },
                    )
                elif observed not in {"original", "target"} or not healthy:
                    fail_closed()
                continue
            image_name = _service_image_name(step.services[0])
            if not manifest.images[image_name].changed:
                if observed not in {"original", "target"} or not healthy:
                    fail_closed()
                continue
            if observed == "target":
                store.record_observation(
                    kind.value,
                    {
                        "completed": True,
                        "recovered": True,
                        "services": list(step.services),
                    },
                )
            elif observed != "original" or not healthy:
                fail_closed()
