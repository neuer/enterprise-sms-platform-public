"""空主机首装、启动门禁、服务激活（含 outbox-dispatcher）、回退补偿与重启对账。"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
import subprocess
import uuid
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, NoReturn, cast

from release_manager_bundle import _validate_staging_bundle
from release_manager_contracts import (
    _BACKEND_SERVICES,
    _BEAT_SCHEDULE_DESTINATION,
    _BEAT_SCHEDULE_VOLUME_LOGICAL_NAME,
    _BOOTSTRAP_CONTAINMENT_SERVICES,
    _BOOTSTRAP_STATE_FIELDS,
    _BOOTSTRAP_STATE_NAME,
    _CONTAINER_ID_RE,
    _DEFAULT_COMPOSE_PROJECT_NAME,
    _DIRECTORY,
    _ENV_IMAGE_KEYS,
    _HEALTHCHECK_SERVICES,
    _IMAGE_ID_RE,
    _IMAGE_NAMES,
    _MAX_JSON_BYTES,
    _NOFOLLOW,
    _PRODUCTION_STORAGE_BIND_PATHS,
    _RECOVERY_STATE_NAME,
    _REPORT_HASH_RE,
    _RUNTIME_SERVICES,
    _WORKER_QUEUES,
    _WORKER_SERVICES,
    ReconciliationDecision,
    ReleaseManagerError,
    ReleaseStep,
    ReleaseStepKind,
    RuntimeObservation,
    _ActivationStepError,
    _exact_object,
    _FinalRuntimeError,
    _offline_full_update,
    _parse_utc,
    _read_json,
    _read_safe_bytes,
    _reject_duplicate_keys,
    _ReleaseInterrupted,
    _runtime_attr,
    _safe_id,
    _service_image_name,
    activation_commands,
    build_activation_plan,
)
from release_manifest import (
    OFFLINE_IMAGE_SOURCE,
    MigrationCompatibility,
    ReleaseManifest,
    ReleaseManifestError,
    load_manifest_bytes,
)
from release_store import (
    ReleaseState,
    ReleaseStore,
    ReleaseStoreError,
)


class _ReleaseActivationMixin:
    """编排 postgres/redis/api/worker-*/outbox-dispatcher/beat/web 的首装、激活与回退。"""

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

    def _production_topology(self) -> dict[str, object]:
        if self.mode != "production":
            raise ReleaseManagerError("production topology is unavailable in development")
        compose = self._compose()
        files: list[dict[str, str]] = []
        for index, token in enumerate(compose):
            if token != "-f":
                continue
            try:
                path = Path(compose[index + 1])
                relative = path.relative_to(self.control_root).as_posix()
                digest = hashlib.sha256(_read_safe_bytes(path, maximum=_MAX_JSON_BYTES)).hexdigest()
            except (IndexError, OSError, ValueError) as exc:
                raise ReleaseManagerError("production compose topology is invalid") from exc
            files.append({"name": relative, "sha256": digest})
        if not files:
            raise ReleaseManagerError("production compose topology is invalid")
        if self._production_redis_mode is None:
            raise ReleaseManagerError("production compose topology is invalid")
        observed_mode = self._production_redis_ha_mode()
        if observed_mode != self._production_redis_mode:
            raise ReleaseManagerError("production compose topology is unstable")
        identity = {
            "schema_version": 1,
            "redis_ha_mode": observed_mode,
            "compose_files": files,
            "root_env_non_image_sha256": self._root_env_non_image_sha256(),
        }
        topology_id = hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return {**identity, "topology_id": topology_id}

    def _root_env_non_image_sha256(self) -> str:
        try:
            raw = self._read_environment_bytes()
            lines = raw.decode("utf-8").splitlines(keepends=True)
        except (ReleaseManagerError, UnicodeError) as exc:
            raise ReleaseManagerError("root env is unavailable") from exc
        image_keys = frozenset(_ENV_IMAGE_KEYS.values())
        retained: list[str] = []
        seen: set[str] = set()
        for line in lines:
            body = line.rstrip("\r\n")
            if "=" in body:
                key = body.split("=", 1)[0].strip()
                if key in image_keys:
                    if key in seen:
                        raise ReleaseManagerError("root env image references are invalid")
                    seen.add(key)
                    continue
            retained.append(line)
        if seen != image_keys:
            raise ReleaseManagerError("root env image references are invalid")
        return hashlib.sha256("".join(retained).encode("utf-8")).hexdigest()

    def _assert_production_topology(self, state: Mapping[str, object]) -> None:
        if self.mode != "production":
            return
        try:
            actual = self._production_topology()
        except ReleaseManagerError as exc:
            raise ReleaseManagerError("prepared production topology has drifted") from exc
        if state.get("production_topology") != actual:
            raise ReleaseManagerError("prepared production topology has drifted")

    def _assert_bootstrap_mutation_allowed(self, release_id: str | None = None) -> None:
        if self.mode != "production":
            return
        state = self._read_bootstrap_state()
        if state is None or state["status"] == "succeeded":
            return
        internal_release = self._bootstrap_execution_release_id
        if internal_release == state["release_id"] and (
            release_id is None or release_id == internal_release
        ):
            return
        raise ReleaseManagerError("unfinished production bootstrap requires manual recovery")

    def assert_production_start_allowed(self) -> None:
        """普通生产启动只能恢复一个已封存、当前且无未决副作用的 release。"""

        try:
            self._assert_production_start_allowed()
        except ReleaseStoreError as exc:
            raise ReleaseManagerError("production release baseline is unavailable") from exc

    def _assert_production_start_allowed(self) -> None:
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
            expected_uid=os.geteuid(),
            expected_mode=0o600,
            maximum=_MAX_JSON_BYTES,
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
                expected_uid=os.geteuid(),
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
        bind_paths = _runtime_attr(
            "_PRODUCTION_STORAGE_BIND_PATHS",
            _PRODUCTION_STORAGE_BIND_PATHS,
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

    @property
    def _bootstrap_state_path(self) -> Path:
        return self.release_root / _BOOTSTRAP_STATE_NAME

    def _read_bootstrap_state(self) -> dict[str, Any] | None:
        try:
            self._bootstrap_state_path.lstat()
        except FileNotFoundError:
            return None
        state = _exact_object(
            _read_json(self._bootstrap_state_path, "production bootstrap state"),
            _BOOTSTRAP_STATE_FIELDS,
            "production bootstrap state",
        )
        if (
            state["schema_version"] != 1
            or state["status"] not in {"running", "succeeded", "failed"}
            or type(state["release_id"]) is not str
            or type(state["commit"]) is not str
            or type(state["manifest_sha256"]) is not str
            or _REPORT_HASH_RE.fullmatch(state["manifest_sha256"]) is None
            or type(state["production_topology"]) is not dict
            or type(state["phase"]) is not str
            or type(state["started_at"]) is not str
            or type(state["updated_at"]) is not str
            or (state["failure_type"] is not None and type(state["failure_type"]) is not str)
        ):
            raise ReleaseManagerError("production bootstrap state is invalid")
        _safe_id(state["release_id"], "bootstrap release id")
        _safe_id(state["phase"], "bootstrap phase")
        _parse_utc(state["started_at"], "bootstrap started_at")
        _parse_utc(state["updated_at"], "bootstrap updated_at")
        return state

    def _write_bootstrap_state(self, state: Mapping[str, object]) -> None:
        rendered = (json.dumps(state, sort_keys=True, separators=(",", ":")) + "\n").encode()
        ReleaseStore._atomic_write(self._bootstrap_state_path, rendered)

    def _freeze_bootstrap_bundle(
        self,
        manifest_path: Path,
        manifest_bytes: bytes,
        staging_files: Sequence[Path],
        store: ReleaseStore,
    ) -> None:
        """在任何生产变更前把已解析闭包复制进受控 release store。"""

        current_manifest = _read_safe_bytes(
            manifest_path,
            expected_uid=self._staging_uid(),
            expected_mode=0o600,
            maximum=_MAX_JSON_BYTES,
        )
        if not hmac.compare_digest(current_manifest, manifest_bytes):
            raise ReleaseManagerError(
                "production bootstrap manifest changed before it could be frozen"
            )
        store.create(manifest_bytes)
        try:
            manifest = load_manifest_bytes(manifest_bytes)
        except ReleaseManifestError as exc:
            raise ReleaseManagerError("production bootstrap manifest is invalid") from exc
        if manifest.image_source == OFFLINE_IMAGE_SOURCE:
            self._freeze_offline_signing_closure(
                store,
                manifest,
                staging_files,
            )
            self._verify_offline_manifest_signature(
                manifest,
                store.release_dir / "manifest.json",
                store.release_dir / "artifacts",
                expected_uid=os.geteuid(),
            )
        self._copy_bundle(store, manifest_path, staging_files, manifest)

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

        if self.mode != "production" or not confirmed_empty_host:
            raise ReleaseManagerError(
                "production bootstrap requires explicit empty-host confirmation"
            )
        manifest, manifest_bytes, staging_files = _validate_staging_bundle(
            manifest_path,
            self._staging_uid(),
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
                expected_uid=os.geteuid(),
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
        return _ReleaseActivationMixin._render_env_refs(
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
        raw = _read_safe_bytes(
            store.release_dir / "events.jsonl",
            expected_uid=os.geteuid(),
            expected_mode=0o600,
            maximum=_MAX_JSON_BYTES,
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

    def _read_snapshot(
        self,
        store: ReleaseStore,
        *,
        allow_legacy_report_worker: bool = False,
    ) -> dict[str, Any]:
        snapshot = _read_json(store.release_dir / "current-snapshot.json", "release snapshot")
        required = {
            "current_commit",
            "current_refs",
            "container_ids",
            "image_ids",
            "migration_head",
            "service_container_ids",
            "target_commit",
            "target_image_ids",
        }
        if set(snapshot) != required:
            raise ReleaseManagerError("release snapshot fields are invalid")
        for field in ("current_refs", "container_ids", "image_ids", "target_image_ids"):
            value = snapshot[field]
            if type(value) is not dict or set(value) != set(_IMAGE_NAMES):
                raise ReleaseManagerError("release snapshot mapping is invalid")
        service_ids = snapshot["service_container_ids"]
        expected_services = set(_RUNTIME_SERVICES)
        accepted_services = {frozenset(expected_services)}
        if allow_legacy_report_worker:
            accepted_services.add(frozenset(expected_services - {"worker-report"}))
        if type(service_ids) is not dict or frozenset(service_ids) not in accepted_services:
            raise ReleaseManagerError("release snapshot service mapping is invalid")
        return snapshot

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
                beat_volume_name, beat_volume_source = self._beat_schedule_volume_binding(manifest)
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

    def _write_compensation_env(
        self,
        store: ReleaseStore,
        manifest: ReleaseManifest,
        keep_data: set[str],
    ) -> None:
        snapshot = self._read_snapshot(store)
        refs = cast(dict[str, str], snapshot["current_refs"]).copy()
        for name in keep_data:
            refs[name] = manifest.images[name].ref
        original = _read_safe_bytes(
            store.release_dir / "original.env",
            expected_uid=os.geteuid(),
            expected_mode=0o600,
            maximum=_MAX_JSON_BYTES,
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

    def _preflight_activation(
        self,
        store: ReleaseStore,
        manifest: ReleaseManifest,
    ) -> None:
        snapshot = self._read_snapshot(store)
        store.record_intent("activation_preflight", {"source": "runtime"})
        if manifest.image_source == OFFLINE_IMAGE_SOURCE:
            artifacts = store.release_dir / "artifacts"
            self._verify_offline_manifest_signature(
                manifest,
                store.release_dir / "manifest.json",
                artifacts,
                expected_uid=os.geteuid(),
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
                expected_uid=os.geteuid(),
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
