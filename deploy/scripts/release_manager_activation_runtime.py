"""激活环境渲染、事件读取、最终运行态与 worker probe 核验、运行态对账探针 Mixin。"""

from __future__ import annotations

import hmac
import json
import os
import re
import uuid
from collections.abc import Mapping
from contextlib import suppress
from typing import Any, NoReturn, cast

from release_manager_bundle import _ReleaseBundleValidationMixin
from release_manager_contracts import (
    _BEAT_SCHEDULE_DESTINATION,
    _BEAT_SCHEDULE_VOLUME_LOGICAL_NAME,
    _CONTAINER_ID_RE,
    _DEFAULT_COMPOSE_PROJECT_NAME,
    _ENV_IMAGE_KEYS,
    _HEALTHCHECK_SERVICES,
    _IMAGE_ID_RE,
    _IMAGE_NAMES,
    _MAX_JSON_BYTES,
    _RUNTIME_SERVICES,
    _WORKER_QUEUES,
    _WORKER_SERVICES,
    ReleaseManagerError,
    ReleaseStep,
    ReleaseStepKind,
    RuntimeObservation,
    _FinalRuntimeError,
    _read_safe_bytes,
    _reject_duplicate_keys,
    _runtime_attr,
    _service_image_name,
    build_activation_plan,
)
from release_manifest import (
    OFFLINE_IMAGE_SOURCE,
    ReleaseManifest,
)
from release_store import (
    ReleaseState,
    ReleaseStore,
)


class _ReleaseActivationRuntimeMixin(_ReleaseBundleValidationMixin):
    """封装激活配置、运行态容器/健康/挂载/worker 消费核验与重启运行态观测。"""

    def _beat_schedule_volume_binding(
        self,
        manifest: ReleaseManifest,
    ) -> tuple[str, str]:
        """返回当前受控 Compose 项目的 beat 卷名与 Docker data-root 路径。"""

        project_name = _DEFAULT_COMPOSE_PROJECT_NAME
        if (
            self.mode == "development"
            and manifest.evidence["release_gate_kind"] == "release_control_smoke"
        ):
            self._validate_release_runtime_context(manifest)
            project_name = self.release_root.parent.name
        volume_name = f"{project_name}_{_BEAT_SCHEDULE_VOLUME_LOGICAL_NAME}"
        source = f"/var/lib/docker/volumes/{volume_name}/_data"
        return volume_name, source

    @staticmethod
    def _render_env_refs(original: bytes, refs: Mapping[str, str]) -> bytes:
        try:
            text = original.decode("utf-8")
        except UnicodeError as exc:
            raise ReleaseManagerError("root env is not valid UTF-8") from exc
        by_key = {value: name for name, value in _ENV_IMAGE_KEYS.items()}
        seen: set[str] = set()
        rendered: list[str] = []
        for line in text.splitlines(keepends=True):
            body = line.rstrip("\r\n")
            ending = line[len(body) :]
            if "=" not in body:
                rendered.append(line)
                continue
            prefix, _ = body.split("=", 1)
            key = prefix.strip()
            if key not in by_key:
                rendered.append(line)
                continue
            if key in seen:
                raise ReleaseManagerError("root env image references are duplicated")
            seen.add(key)
            name = by_key[key]
            rendered.append(f"{prefix}={refs[name]}{ending}")
        if seen != set(by_key):
            raise ReleaseManagerError("root env must define exactly four image references")
        return "".join(rendered).encode()

    @staticmethod
    def _render_target_env(original: bytes, manifest: ReleaseManifest) -> bytes:
        return _ReleaseActivationRuntimeMixin._render_env_refs(
            original,
            {name: manifest.images[name].ref for name in _IMAGE_NAMES},
        )

    def configure_activation(self, release_id: str) -> tuple[ReleaseStep, ...]:
        """原子写入四镜像目标引用并验证 Compose 配置，不改变容器。"""

        self._assert_bootstrap_mutation_allowed(release_id)
        store = ReleaseStore(self.release_root, release_id)
        self._environment_path()
        try:
            state = store.read_state()
            if state.get("state") not in {
                ReleaseState.PREPARED.value,
                ReleaseState.ACTIVATING.value,
            }:
                raise ReleaseManagerError("release is not prepared for configuration")
            manifest = self._stored_manifest(store)
            if manifest.mode != self.mode:
                raise ReleaseManagerError("stored manifest mode does not match manager mode")
            self._validate_release_runtime_context(manifest)
            self._current_refs(manifest)
            original = self._read_environment_bytes()
            target = self._render_target_env(original, manifest)
            if self._bootstrap_execution_release_id == release_id:
                if original != target:
                    raise ReleaseManagerError("bootstrap activation root env is not configured")
            else:
                self._snapshot_environment(store)
                store.record_intent("env_replace", {"source": "manifest"})
                self._replace_environment(target)
                store.record_observation("env_replace", {"completed": True})
            self._active_store = store
            self._run(self._compose() + ["config", "--quiet"], "activation configuration")
            store.record_observation("compose_config", {"completed": True})
            return build_activation_plan(manifest)
        except Exception as exc:
            with suppress(Exception):
                self._restore_environment(store)
            if isinstance(exc, ReleaseManagerError) and "configuration" in str(exc):
                raise
            raise ReleaseManagerError(
                f"activation configuration failed ({type(exc).__name__})"
            ) from exc
        finally:
            self._active_store = None

    @staticmethod
    def _read_events(store: ReleaseStore) -> list[dict[str, Any]]:
        os_mod = _runtime_attr("os", os)
        raw = _read_safe_bytes(
            store.release_dir / "events.jsonl",
            expected_uid=int(os_mod.geteuid()),
            expected_mode=0o600,
            maximum=int(_runtime_attr("_MAX_JSON_BYTES", _MAX_JSON_BYTES)),
        )
        events: list[dict[str, Any]] = []
        for line in raw.splitlines():
            if not line:
                continue
            try:
                event = json.loads(line, object_pairs_hook=_reject_duplicate_keys)
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise ReleaseManagerError("release events are invalid") from exc
            if type(event) is not dict or set(event) != {
                "kind",
                "step",
                "details",
                "timestamp",
            }:
                raise ReleaseManagerError("release events are invalid")
            if (
                event["kind"] not in {"intent", "observation"}
                or type(event["step"]) is not str
                or type(event["details"]) is not dict
                or type(event["timestamp"]) is not str
            ):
                raise ReleaseManagerError("release events are invalid")
            events.append(cast(dict[str, Any], event))
        return events

    @classmethod
    def _completed_steps(cls, store: ReleaseStore) -> set[ReleaseStepKind]:
        completed: set[ReleaseStepKind] = set()
        for event in cls._read_events(store):
            if event["kind"] != "observation":
                continue
            details = cast(dict[str, Any], event["details"])
            if details.get("completed") is not True:
                continue
            try:
                completed.add(ReleaseStepKind(event["step"]))
            except ValueError:
                continue
        return completed

    @staticmethod
    def _selected_runtime_services(manifest: ReleaseManifest) -> set[str]:
        selected: set[str] = set()
        for step in build_activation_plan(manifest):
            if step.kind in {
                ReleaseStepKind.RECREATE_POSTGRES,
                ReleaseStepKind.RECREATE_REDIS,
                ReleaseStepKind.RECREATE_BACKEND,
                ReleaseStepKind.RECREATE_WEB,
            }:
                selected.update(step.services)
        return selected

    def _verify_final_runtime(
        self,
        store: ReleaseStore,
        manifest: ReleaseManifest,
    ) -> None:
        snapshot = self._read_snapshot(store)
        original_ids = cast(dict[str, str], snapshot["service_container_ids"])
        target_ids = cast(dict[str, str], snapshot["target_image_ids"])
        selected = self._selected_runtime_services(manifest)
        worker_hostnames: dict[str, str] = {}
        verified_container_ids: dict[str, str] = {}
        store.record_intent("final_runtime", {"services": list(_RUNTIME_SERVICES)})

        def fail(reason: str, *, ambiguous: bool = False) -> NoReturn:
            with suppress(Exception):
                store.record_observation(
                    "final_runtime",
                    {"completed": False, "reason": reason},
                )
            raise _FinalRuntimeError(ambiguous=ambiguous)

        for service in _RUNTIME_SERVICES:
            image_name = _service_image_name(service)
            lookup = self.runner.run(
                self._compose() + ["ps", "-q", service],
                cwd=self.root,
            )
            if lookup.returncode != 0:
                fail("container_lookup")
            container = lookup.stdout.strip()
            if not container or re.fullmatch(r"[A-Za-z0-9_.-]+", container) is None:
                fail("container_identifier")
            inspected = self.runner.run(
                [
                    "docker",
                    "inspect",
                    "--format",
                    "{{.Id}} {{.Image}} {{.Config.Image}} "
                    f"{self._CONTAINER_HEALTH_FORMAT} {{{{.Config.Hostname}}}}",
                    container,
                ],
                cwd=self.root,
            )
            if inspected.returncode != 0:
                fail("container_inspection")
            try:
                fields = self._line(inspected, "final runtime inspection").split()
            except ReleaseManagerError:
                fail("container_inspection_output", ambiguous=True)
            if (
                len(fields) != 5
                or _CONTAINER_ID_RE.fullmatch(fields[0]) is None
                or _IMAGE_ID_RE.fullmatch(fields[1]) is None
                or fields[2] != manifest.images[image_name].ref
                or not hmac.compare_digest(fields[1], target_ids[image_name])
            ):
                fail("image_binding")
            if service in selected:
                if hmac.compare_digest(fields[0], original_ids[service]):
                    fail("selected_container_identity")
            elif not hmac.compare_digest(fields[0], original_ids[service]):
                fail("unselected_container_identity", ambiguous=True)
            expected_status = "healthy" if service in _HEALTHCHECK_SERVICES else "running"
            if fields[3] != expected_status:
                fail("service_health")
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", fields[4]) is None:
                fail("container_hostname", ambiguous=True)
            if service in _WORKER_SERVICES:
                worker_hostnames[service] = fields[4]
            if service == "beat":
                beat_volume_name, beat_volume_source = self._beat_schedule_volume_binding(
                    manifest
                )
                mount = self.runner.run(
                    [
                        "docker",
                        "inspect",
                        "--format",
                        '{{range .Mounts}}{{if eq .Destination "'
                        f'{_BEAT_SCHEDULE_DESTINATION}"}}}}'
                        "{{.Type}} {{.Name}} {{.Destination}} {{.RW}} {{.Source}}"
                        "{{end}}{{end}}",
                        container,
                    ],
                    cwd=self.root,
                )
                if mount.returncode != 0:
                    fail("beat_schedule_mount_inspection", ambiguous=True)
                try:
                    mount_fields = self._line(
                        mount,
                        "beat schedule mount inspection",
                    ).split()
                except ReleaseManagerError:
                    fail("beat_schedule_mount_output", ambiguous=True)
                if mount_fields != [
                    "volume",
                    beat_volume_name,
                    _BEAT_SCHEDULE_DESTINATION,
                    "true",
                    beat_volume_source,
                ]:
                    fail("beat_schedule_mount_binding", ambiguous=True)
            verified_container_ids[service] = fields[0]

        # 远程控制已关闭；逐职责真实入队/消费，不能用容器 running 代替可消费。
        for service, queue in _WORKER_QUEUES.items():
            nonce = uuid.uuid4().hex
            hostname = f"celery@{worker_hostnames[service]}"
            probe = self.runner.run(
                self._compose()
                + [
                    "exec",
                    "-T",
                    service,
                    "python",
                    "-m",
                    "app.core.worker_probe",
                    "--queue",
                    queue,
                    "--nonce",
                    nonce,
                    "--hostname",
                    hostname,
                ],
                cwd=self.root,
            )
            if probe.returncode != 0:
                fail("worker_probe_command")
            try:
                if len(probe.stdout) > 4096:
                    fail("worker_probe_output", ambiguous=True)
                reply = json.loads(probe.stdout, object_pairs_hook=_reject_duplicate_keys)
            except (UnicodeError, json.JSONDecodeError, ReleaseManagerError):
                fail("worker_probe_output", ambiguous=True)
            expected = {
                "schema_version": 1,
                "nonce": nonce,
                "worker": hostname,
                "queue": queue,
                "exchange": queue,
                "routing_key": queue,
                "active_queues": [queue],
            }
            if type(reply) is not dict or reply != expected:
                fail("worker_probe_binding")

        for service in _RUNTIME_SERVICES:
            lookup = self.runner.run(
                self._compose() + ["ps", "--all", "-q", service],
                cwd=self.root,
            )
            if lookup.returncode != 0 or lookup.stdout.strip() != verified_container_ids[service]:
                fail("post_probe_container_identity", ambiguous=True)
            inspected = self.runner.run(
                [
                    "docker",
                    "inspect",
                    "--format",
                    f"{{{{.Id}}}} {self._CONTAINER_HEALTH_FORMAT}",
                    verified_container_ids[service],
                ],
                cwd=self.root,
            )
            if inspected.returncode != 0:
                fail("post_probe_container_inspection", ambiguous=True)
            try:
                post_probe_fields = self._line(
                    inspected,
                    "post-probe runtime inspection",
                ).split()
            except ReleaseManagerError:
                fail("post_probe_container_output", ambiguous=True)
            expected_status = "healthy" if service in _HEALTHCHECK_SERVICES else "running"
            if (
                len(post_probe_fields) != 2
                or post_probe_fields[0] != verified_container_ids[service]
                or post_probe_fields[1] != expected_status
            ):
                fail("post_probe_service_health")
        try:
            migration_state = self._observe_migration_state(store, manifest)
        except Exception:
            fail("migration_target", ambiguous=True)
        if migration_state != "target":
            fail("migration_target", ambiguous=True)
        store.record_observation(
            "final_runtime",
            {
                "completed": True,
                "services": list(_RUNTIME_SERVICES),
                "tracked_job_heartbeat": "post_release_operational_check",
            },
        )

    def _observe_step_runtime(
        self,
        store: ReleaseStore,
        manifest: ReleaseManifest,
        step: ReleaseStep,
    ) -> str:
        result, _ = self._observe_step_runtime_status(store, manifest, step)
        return result

    def _observe_step_runtime_status(
        self,
        store: ReleaseStore,
        manifest: ReleaseManifest,
        step: ReleaseStep,
    ) -> tuple[str, bool]:
        snapshot = self._read_snapshot(store)
        image_ids = cast(dict[str, str], snapshot["image_ids"])
        original_refs = cast(dict[str, str], snapshot["current_refs"])
        target_ids = cast(dict[str, str], snapshot["target_image_ids"])
        observed: list[str] = []
        healthy = True
        store.record_intent("runtime_probe", {"group": step.kind.value})
        for service in step.services:
            image_name = _service_image_name(service)
            container_result = self.runner.run(
                self._compose() + ["ps", "--all", "-q", service], cwd=self.root
            )
            if container_result.returncode != 0:
                observed.append("unknown")
                healthy = False
                continue
            container = container_result.stdout.strip()
            if not container:
                observed.append("stopped")
                healthy = False
                continue
            if "\n" in container or "\r" in container:
                observed.append("unknown")
                healthy = False
                continue
            inspect = self.runner.run(
                [
                    "docker",
                    "inspect",
                    "--format",
                    f"{{{{.Image}}}} {{{{.Config.Image}}}} {self._CONTAINER_HEALTH_FORMAT}",
                    container,
                ],
                cwd=self.root,
            )
            if inspect.returncode != 0:
                observed.append("unknown")
                healthy = False
                continue
            try:
                fields = self._line(inspect, "runtime reconciliation").split()
            except ReleaseManagerError:
                observed.append("unknown")
                healthy = False
                continue
            if len(fields) != 3:
                observed.append("unknown")
                healthy = False
                continue
            image_id, image_ref, status = fields
            if status not in {"healthy", "running"}:
                healthy = False
            if image_ref == manifest.images[image_name].ref and hmac.compare_digest(
                image_id,
                target_ids[image_name],
            ):
                observed.append("target")
            elif image_ref == original_refs[image_name] and hmac.compare_digest(
                image_id,
                image_ids[image_name],
            ):
                observed.append("original")
            else:
                observed.append("unknown")
        result = observed[0] if observed and len(set(observed)) == 1 else "ambiguous"
        store.record_observation(
            "runtime_probe",
            {"group": step.kind.value, "healthy": healthy, "result": result},
        )
        return result, healthy

    def _observe_migration_state(
        self,
        store: ReleaseStore,
        manifest: ReleaseManifest,
    ) -> str:
        store.record_intent("migration_probe", {"source": "postgres"})
        probe = (
            "exec psql --no-psqlrc --set=ON_ERROR_STOP=1 --tuples-only --no-align "
            '--username "$POSTGRES_USER" --dbname "$POSTGRES_DB" '
            '--command "SELECT version_num FROM alembic_version"'
        )
        result = self.runner.run(
            self._compose() + ["exec", "-T", "postgres", "sh", "-ec", probe],
            cwd=self.root,
        )
        observed = "ambiguous"
        if result.returncode == 0:
            try:
                line = self._line(result, "migration reconciliation")
            except ReleaseManagerError:
                line = ""
            if line == manifest.migration_target:
                observed = "target"
            elif line == manifest.migration_from:
                observed = "original"
        store.record_observation("migration_probe", {"result": observed})
        return observed

    def _preflight_activation(
        self,
        store: ReleaseStore,
        manifest: ReleaseManifest,
    ) -> None:
        os_mod = _runtime_attr("os", os)
        snapshot = self._read_snapshot(store)
        store.record_intent("activation_preflight", {"source": "runtime"})
        if manifest.image_source == OFFLINE_IMAGE_SOURCE:
            artifacts = store.release_dir / "artifacts"
            self._verify_offline_manifest_signature(
                manifest,
                store.release_dir / "manifest.json",
                artifacts,
                expected_uid=int(os_mod.geteuid()),
            )
            gate_kind, _ = self._validate_release_evidence(manifest, artifacts)
            if gate_kind != "release":
                raise ReleaseManagerError("offline activation evidence is invalid")
            app_version = self._release_app_version(manifest, artifacts)
            for name in _IMAGE_NAMES:
                self._inspect_offline_image(
                    manifest,
                    name=name,
                    app_version=app_version,
                    allow_missing=False,
                )
        commit = self._validate_git(manifest)
        self._validate_migration_direction(manifest)
        refs = self._current_refs(manifest)
        container_ids, image_ids, service_container_ids = self._current_runtime(refs)
        migration_head = self._migration_head(manifest)
        if (
            commit != snapshot["current_commit"]
            or refs != snapshot["current_refs"]
            or container_ids != snapshot["container_ids"]
            or image_ids != snapshot["image_ids"]
            or service_container_ids != snapshot["service_container_ids"]
            or migration_head != snapshot["migration_head"]
        ):
            raise ReleaseManagerError("prepared runtime has drifted")
        store.record_observation("activation_preflight", {"completed": True})

    def _observe_release_runtime(
        self,
        store: ReleaseStore,
        manifest: ReleaseManifest,
    ) -> RuntimeObservation:
        snapshot = self._read_snapshot(store)
        original_refs = cast(dict[str, str], snapshot["current_refs"])
        try:
            env_refs = self._root_env_refs()
        except ReleaseManagerError:
            env_state = "unknown"
        else:
            target_refs = {name: manifest.images[name].ref for name in _IMAGE_NAMES}
            if env_refs == original_refs:
                env_state = "original"
            elif env_refs == target_refs:
                env_state = "target"
            else:
                env_state = "mixed"

        groups = [
            step
            for step in build_activation_plan(manifest)
            if step.kind
            in {
                ReleaseStepKind.RECREATE_POSTGRES,
                ReleaseStepKind.RECREATE_REDIS,
                ReleaseStepKind.RECREATE_BACKEND,
                ReleaseStepKind.RECREATE_WEB,
            }
        ]
        states: list[str] = []
        healthy = True
        completed = self._completed_steps(store)
        for step in groups:
            state, group_healthy = self._observe_step_runtime_status(store, manifest, step)
            if (
                (state == "stopped" or (state == "original" and not group_healthy))
                and step.kind is ReleaseStepKind.RECREATE_BACKEND
                and ReleaseStepKind.RECREATE_BACKEND not in completed
            ):
                states.append("original")
                continue
            states.append(state)
            healthy = healthy and group_healthy
        if not states or all(value == "target" for value in states):
            service_state = "target"
        elif all(value == "original" for value in states):
            service_state = "original"
        elif all(value in {"original", "target", "stopped"} for value in states):
            service_state = "prefix"
        else:
            service_state = "ambiguous"
            healthy = False
        migration_state = self._observe_migration_state(store, manifest)
        return RuntimeObservation(
            env_state=env_state,
            service_state=service_state,
            migration_state=migration_state,
            healthy=healthy,
            migration_required=manifest.migration_from != manifest.migration_target,
        )
