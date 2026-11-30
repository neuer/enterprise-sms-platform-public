"""发布包目标镜像预装、运行态观测、prepare 与向前滚动回退编排 Mixin。"""

from __future__ import annotations

import hmac
import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from release_manager_bundle_evidence import (
    _APPROVAL_FIELDS,
    _CHANGE_FIELDS,
    _CONTROL_SMOKE_IMAGE_FIELDS,
    _CONTROL_SMOKE_REPORT_FIELDS,
    _DATA_CHECK_FIELDS,
    _DATA_IMAGE_FIELDS,
    _DATA_REPORT_FIELDS,
    _PROMOTION_IMAGE_FIELDS,
    _PROMOTION_SOURCE_FIELDS,
    _RELEASE_IMAGE_FIELDS,
    _RELEASE_REPORT_FIELDS,
    _RELEASE_SOURCE_FIELDS,
    _RESTORE_BINDING_FIELDS,
    _RESTORE_CHECK_FIELDS,
    _RESTORE_CRYPTO_PROBE_COUNT_FIELDS,
    _RESTORE_CRYPTO_PROBE_COVERAGE_FIELDS,
    _RESTORE_CRYPTO_PROBE_COVERAGE_VALUE_FIELDS,
    _RESTORE_CRYPTO_PROBE_FIELDS,
    _RESTORE_REPORT_FIELDS,
    _TABLE_COUNT_FIELDS,
    _ReleaseBundleEvidenceMixin,
)
from release_manager_bundle_trust import (
    _copy_atomic,
    _expected_bundle_names,
    _read_offline_trust_bytes,
    _validate_staging_bundle,
)
from release_manager_contracts import (
    _BOOTSTRAP_STATE_NAME,
    _CONTAINER_ID_RE,
    _IMAGE_ID_RE,
    _IMAGE_NAMES,
    _MAX_JSON_BYTES,
    _MIGRATION_RE,
    _RECOVERY_STATE_NAME,
    _RUNTIME_SERVICES,
    ReleaseManagerError,
    _hash_file,
    _read_safe_bytes,
    _require_offline_full_update,
    _runtime_attr,
    _safe_id,
    _service_image_name,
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
from render_release_evidence import (  # type: ignore[import-not-found,unused-ignore]
    ReleaseEvidenceError,
    parse_postgres_version_output,
    parse_redis_version_output,
)

__all__ = [
    "_APPROVAL_FIELDS",
    "_CHANGE_FIELDS",
    "_CONTROL_SMOKE_IMAGE_FIELDS",
    "_CONTROL_SMOKE_REPORT_FIELDS",
    "_DATA_CHECK_FIELDS",
    "_DATA_IMAGE_FIELDS",
    "_DATA_REPORT_FIELDS",
    "_PROMOTION_IMAGE_FIELDS",
    "_PROMOTION_SOURCE_FIELDS",
    "_RELEASE_IMAGE_FIELDS",
    "_RELEASE_REPORT_FIELDS",
    "_RELEASE_SOURCE_FIELDS",
    "_RESTORE_BINDING_FIELDS",
    "_RESTORE_CHECK_FIELDS",
    "_RESTORE_CRYPTO_PROBE_COUNT_FIELDS",
    "_RESTORE_CRYPTO_PROBE_COVERAGE_FIELDS",
    "_RESTORE_CRYPTO_PROBE_COVERAGE_VALUE_FIELDS",
    "_RESTORE_CRYPTO_PROBE_FIELDS",
    "_RESTORE_REPORT_FIELDS",
    "_ReleaseBundleValidationMixin",
    "_TABLE_COUNT_FIELDS",
    "_copy_atomic",
    "_expected_bundle_names",
    "_read_offline_trust_bytes",
    "_validate_staging_bundle",
]


class _ReleaseBundleValidationMixin(_ReleaseBundleEvidenceMixin):
    """离线信任根、staging 发布包、证据链与候选镜像校验。"""

    def _freeze_bootstrap_bundle(
        self,
        manifest_path: Path,
        manifest_bytes: bytes,
        staging_files: Sequence[Path],
        store: ReleaseStore,
    ) -> None:
        """在任何生产变更前把已解析闭包复制进受控 release store。"""

        os_mod = _runtime_attr("os", os)
        current_manifest = _read_safe_bytes(
            manifest_path,
            expected_uid=self._staging_uid(),
            expected_mode=0o600,
            maximum=int(_runtime_attr("_MAX_JSON_BYTES", _MAX_JSON_BYTES)),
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
                expected_uid=int(os_mod.geteuid()),
            )
        self._copy_bundle(store, manifest_path, staging_files, manifest)

    def _target_images(
        self,
        manifest: ReleaseManifest,
        artifacts: Path,
    ) -> dict[str, str]:
        if manifest.image_source == OFFLINE_IMAGE_SOURCE:
            app_version = self._release_app_version(manifest, artifacts)
            archives = self._validate_offline_archives(
                manifest,
                artifacts,
            )
            offline_target_ids: dict[str, str] = {}
            for name in _IMAGE_NAMES:
                if not self._inspect_offline_image(
                    manifest,
                    name=name,
                    app_version=app_version,
                    allow_missing=True,
                ):
                    self._run(
                        [
                            "docker",
                            "image",
                            "load",
                            "--quiet",
                            "--platform",
                            "linux/amd64",
                            "--input",
                            str(archives[name].path),
                        ],
                        "production offline image load",
                    )
                    self._inspect_offline_image(
                        manifest,
                        name=name,
                        app_version=app_version,
                        allow_missing=False,
                    )
                offline_target_ids[name] = manifest.images[name].image_id
            return offline_target_ids
        if self.mode == "development":
            for spec in manifest.images.values():
                if spec.changed:
                    if spec.archive_file is None:
                        raise ReleaseManagerError("development archive is unavailable")
                    archive = artifacts / spec.archive_file
                    if spec.archive_sha256 is None or not hmac.compare_digest(
                        _hash_file(archive), spec.archive_sha256
                    ):
                        raise ReleaseManagerError("development archive is not bound")
                    self._run(
                        ["docker", "load", "--input", str(archive)],
                        "development image load",
                    )
        target_ids: dict[str, str] = {}
        for name in _IMAGE_NAMES:
            spec = manifest.images[name]
            result = self._run(
                [
                    "docker",
                    "image",
                    "inspect",
                    "--format",
                    "{{.Id}} {{.Os}}/{{.Architecture}} {{json .RepoDigests}}",
                    spec.ref,
                ],
                "target image inspection",
            )
            fields = self._line(result, "target image inspection").split(" ", 2)
            if len(fields) != 3 or fields[1] != "linux/amd64":
                raise ReleaseManagerError("target image platform is invalid")
            image_id, _, raw_digests = fields
            if _IMAGE_ID_RE.fullmatch(image_id) is None or not hmac.compare_digest(
                image_id, spec.image_id
            ):
                raise ReleaseManagerError("target image ID does not match the manifest")
            try:
                repo_digests = json.loads(raw_digests)
            except json.JSONDecodeError as exc:
                raise ReleaseManagerError("target RepoDigests are invalid") from exc
            if type(repo_digests) is not list or not all(
                type(value) is str for value in repo_digests
            ):
                raise ReleaseManagerError("target RepoDigests are invalid")
            if self.mode == "production" and spec.ref not in repo_digests:
                raise ReleaseManagerError("production target RepoDigest is not preloaded")
            target_ids[name] = image_id
        return target_ids

    def _current_runtime(
        self,
        current_refs: Mapping[str, str],
        services: Sequence[str] = _RUNTIME_SERVICES,
    ) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
        compose = self._compose()
        container_ids: dict[str, str] = {}
        image_ids: dict[str, str] = {}
        service_container_ids: dict[str, str] = {}
        for service in services:
            if service not in _RUNTIME_SERVICES:
                raise ReleaseManagerError("runtime service selection is invalid")
            image_name = _service_image_name(service)
            container = self._line(
                self._run(compose + ["ps", "-q", service], "running container lookup"),
                "running container lookup",
            )
            if re.fullmatch(r"[A-Za-z0-9_.-]+", container) is None:
                raise ReleaseManagerError("running container identifier is invalid")
            inspected = self._line(
                self._run(
                    [
                        "docker",
                        "inspect",
                        "--format",
                        "{{.Id}} {{.Image}} {{.Config.Image}}",
                        container,
                    ],
                    "running container inspection",
                ),
                "running container inspection",
            ).split()
            if (
                len(inspected) != 3
                or _CONTAINER_ID_RE.fullmatch(inspected[0]) is None
                or _IMAGE_ID_RE.fullmatch(inspected[1]) is None
                or inspected[2] != current_refs[image_name]
            ):
                raise ReleaseManagerError("running container does not match root env")
            service_container_ids[service] = inspected[0]
            if image_name in container_ids:
                if not hmac.compare_digest(inspected[1], image_ids[image_name]):
                    raise ReleaseManagerError("backend services do not share the API image")
                continue
            container_ids[image_name] = inspected[0]
            image_ids[image_name] = inspected[1]
        return container_ids, image_ids, service_container_ids

    def _validate_data_majors(
        self,
        evidence: Mapping[str, Mapping[str, object]] | None,
    ) -> None:
        if evidence is None:
            return
        compose = self._compose()
        postgres = self._line(
            self._run(
                compose + ["exec", "-T", "postgres", "postgres", "--version"],
                "current PostgreSQL version observation",
            ),
            "current PostgreSQL version observation",
        )
        redis = self._line(
            self._run(
                compose + ["exec", "-T", "redis", "redis-server", "--version"],
                "current Redis version observation",
            ),
            "current Redis version observation",
        )
        try:
            _, postgres_major = parse_postgres_version_output(postgres)
            _, redis_major = parse_redis_version_output(redis)
        except (ReleaseEvidenceError, ValueError) as exc:
            raise ReleaseManagerError("current data binary version output is invalid") from exc
        if (
            evidence["postgres"]["major"] != postgres_major
            or evidence["redis"]["major"] != redis_major
        ):
            raise ReleaseManagerError("cross-major data image release is forbidden")

    def _observed_migration_head(self) -> str:
        """只读取得当前 Alembic head；空库、复数 head 与畸形输出均失败关闭。"""

        probe = (
            "exec psql --no-psqlrc --set=ON_ERROR_STOP=1 --tuples-only --no-align "
            '--username "$POSTGRES_USER" --dbname "$POSTGRES_DB" '
            '--command "SELECT version_num FROM alembic_version"'
        )
        result = self._line(
            self._run(
                self._compose() + ["exec", "-T", "postgres", "sh", "-ec", probe],
                "current migration observation",
            ),
            "current migration observation",
        )
        if _MIGRATION_RE.fullmatch(result) is None:
            raise ReleaseManagerError("current migration observation is invalid")
        return result

    def _migration_head(self, manifest: ReleaseManifest) -> str:
        result = self._observed_migration_head()
        if result != manifest.migration_from:
            raise ReleaseManagerError("current migration does not match manifest migration.from")
        return result

    def prepare(self, manifest_path: Path) -> None:
        """验证并持久化发布；任一失败都不修改 env 或运行容器。"""

        self._assert_bootstrap_mutation_allowed()
        validate_fn = _runtime_attr("_validate_staging_bundle", _validate_staging_bundle)
        manifest, manifest_bytes, staging_files = cast(
            tuple[ReleaseManifest, bytes, list[Path]],
            validate_fn(manifest_path, self._staging_uid()),
        )
        self._prepare_validated(
            manifest_path,
            manifest,
            manifest_bytes,
            staging_files,
        )

    def _prepare_validated(
        self,
        manifest_path: Path,
        manifest: ReleaseManifest,
        manifest_bytes: bytes,
        staging_files: Sequence[Path],
        *,
        prepared_fields: Mapping[str, object] | None = None,
    ) -> None:
        """消费一次严格解析结果，并把可选发布类型绑定进 prepared 状态。"""

        os_mod = _runtime_attr("os", os)
        if manifest.mode != self.mode:
            raise ReleaseManagerError("staging manifest mode does not match manager mode")
        extra_fields = dict(prepared_fields or {})
        if set(extra_fields) & {
            "prepared_at",
            "release_gate_kind",
            "control_smoke_only",
            "release_scan_performed",
        }:
            raise ReleaseManagerError("prepared release metadata is invalid")
        if self.mode == "production":
            topology = self._production_topology()
            existing_topology = extra_fields.get("production_topology")
            if existing_topology is not None and existing_topology != topology:
                raise ReleaseManagerError("prepared release metadata is invalid")
            extra_fields["production_topology"] = topology
            extra_fields.setdefault("release_kind", "standard")
            _require_offline_full_update(manifest)
            self._reject_historical_production_images(manifest)
        store = ReleaseStore(self.release_root, manifest.release_id)
        try:
            try:
                store.release_dir.lstat()
            except FileNotFoundError:
                release_existed = False
            else:
                release_existed = True
            store.create(manifest_bytes)
            state = store.read_state()
            if state.get("state") == ReleaseState.PREPARED.value:
                if any(state.get(key) != value for key, value in extra_fields.items()):
                    raise ReleaseManagerError("prepared release metadata does not match")
                return
            if state.get("state") != ReleaseState.STAGED.value:
                raise ReleaseManagerError("release is not in a preparable state")
            if release_existed:
                if any(state.get(key) != value for key, value in extra_fields.items()):
                    raise ReleaseManagerError("staged release metadata does not match")
            elif extra_fields:
                store.checkpoint(ReleaseState.STAGED, **extra_fields)
            self._active_store = store
            artifacts = store.release_dir / "artifacts"
            if manifest.image_source == OFFLINE_IMAGE_SOURCE:
                self._freeze_offline_signing_closure(
                    store,
                    manifest,
                    staging_files,
                )
                self._verify_offline_manifest_signature(
                    manifest,
                    store.release_dir / "manifest.json",
                    artifacts,
                    expected_uid=int(os_mod.geteuid()),
                )
            self._copy_bundle(store, manifest_path, staging_files, manifest)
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
            store.transition(
                ReleaseState.STAGED,
                ReleaseState.PREPARED,
                prepared_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                release_gate_kind=release_gate_kind,
                control_smoke_only=release_gate_kind == "release_control_smoke",
                release_scan_performed=release_scan_performed,
                **extra_fields,
            )
        except Exception as exc:
            with suppress(Exception):
                if store.read_state().get("state") == ReleaseState.STAGED.value:
                    store.transition(
                        ReleaseState.STAGED,
                        ReleaseState.FAILED,
                        failure_type=type(exc).__name__,
                    )
            raise ReleaseManagerError(f"release prepare failed ({type(exc).__name__})") from exc
        finally:
            self._active_store = None

    def _reject_historical_production_images(self, candidate: ReleaseManifest) -> None:
        """生产 changed 镜像必须是新制品，不能复用任何已进入发布状态的旧制品。"""

        if self.mode != "production":
            return
        try:
            entries = list(os.scandir(self.release_root))
        except FileNotFoundError:
            return
        except OSError as exc:
            raise ReleaseManagerError("production image history is unavailable") from exc
        historical: dict[str, set[str]] = {name: set() for name in _IMAGE_NAMES}
        eligible = {
            ReleaseState.PREPARED.value,
            ReleaseState.ACTIVATING.value,
            ReleaseState.SUCCEEDED.value,
            ReleaseState.ROLLING_BACK.value,
            ReleaseState.ROLLED_BACK.value,
            ReleaseState.RECOVERY_REQUIRED.value,
        }
        for entry in entries:
            if entry.name in {
                _BOOTSTRAP_STATE_NAME,
                _RECOVERY_STATE_NAME,
                candidate.release_id,
            }:
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise ReleaseManagerError("production image history is unavailable") from exc
            if entry.is_symlink() or not stat.S_ISDIR(info.st_mode):
                raise ReleaseManagerError("production image history is unsafe")
            try:
                release_id = _safe_id(entry.name, "historical release id")
                store = ReleaseStore(self.release_root, release_id)
                state = store.read_state()
                if state.get("state") not in eligible:
                    continue
                manifest = self._stored_manifest(store)
                snapshot = self._read_snapshot(
                    store,
                    allow_legacy_report_worker=True,
                )
            except (ReleaseManagerError, ReleaseStoreError) as exc:
                raise ReleaseManagerError("production image history is unavailable") from exc
            current_refs = cast(dict[str, object], snapshot["current_refs"])
            current_ids = cast(dict[str, object], snapshot["image_ids"])
            for name in _IMAGE_NAMES:
                historical[name].update(
                    {
                        manifest.images[name].ref,
                        manifest.images[name].image_id,
                        cast(str, current_refs[name]),
                        cast(str, current_ids[name]),
                    }
                )
        for name in _IMAGE_NAMES:
            image = candidate.images[name]
            if image.changed and (
                image.ref in historical[name] or image.image_id in historical[name]
            ):
                raise ReleaseManagerError("production release cannot reuse a historical image")

    def prepare_forward_rollback(
        self,
        source_release_id: str,
        manifest_path: Path,
    ) -> None:
        """把已成功发布的回退实现为保持 schema 的新候选发布。"""

        self._assert_bootstrap_mutation_allowed()
        if self.mode != "production":
            raise ReleaseManagerError("forward rollback candidates are production-only")
        source_store = ReleaseStore(self.release_root, source_release_id)
        source_state = source_store.read_state()
        if source_state.get("state") != ReleaseState.SUCCEEDED.value:
            raise ReleaseManagerError("forward rollback source release is not succeeded")
        self._assert_production_topology(source_state)
        source = self._stored_manifest(source_store)
        if source.mode != self.mode:
            raise ReleaseManagerError("forward rollback source mode does not match")
        snapshot = self._read_snapshot(source_store)
        validate_fn = _runtime_attr("_validate_staging_bundle", _validate_staging_bundle)
        candidate, manifest_bytes, staging_files = cast(
            tuple[ReleaseManifest, bytes, list[Path]],
            validate_fn(manifest_path, self._staging_uid()),
        )
        if (
            source.image_source == OFFLINE_IMAGE_SOURCE
            or candidate.image_source == OFFLINE_IMAGE_SOURCE
        ):
            raise ReleaseManagerError(
                "offline production releases do not support forward rollback candidates"
            )
        self._validate_forward_rollback_candidate(source, snapshot, candidate)
        self._prepare_validated(
            manifest_path,
            candidate,
            manifest_bytes,
            staging_files,
            prepared_fields={
                "release_kind": "forward_rollback",
                "forward_rollback_of": source.release_id,
                "forward_rollback_source_commit": source.commit,
                "schema_retained_at": source.migration_target,
            },
        )

    def _validate_forward_rollback_candidate(
        self,
        source: ReleaseManifest,
        snapshot: Mapping[str, object],
        candidate: ReleaseManifest,
    ) -> None:
        if candidate.mode != "production" or candidate.release_id == source.release_id:
            raise ReleaseManagerError("forward rollback candidate identity is invalid")
        if candidate.commit == source.commit:
            raise ReleaseManagerError("forward rollback requires a new commit")
        if (
            candidate.migration_from != source.migration_target
            or candidate.migration_target != source.migration_target
            or candidate.migration_compatibility is not MigrationCompatibility.NONE
        ):
            raise ReleaseManagerError("forward rollback cannot change or downgrade schema")
        current_refs = self._root_env_refs()
        source_refs = {name: source.images[name].ref for name in _IMAGE_NAMES}
        if current_refs != source_refs:
            raise ReleaseManagerError("forward rollback source is not the current baseline")
        for name in ("postgres", "redis"):
            image = candidate.images[name]
            if (
                image.changed
                or image.ref != source.images[name].ref
                or image.image_id != source.images[name].image_id
            ):
                raise ReleaseManagerError("forward rollback cannot replace data images")
        changed = {name for name in ("api", "web") if candidate.images[name].changed}
        if not changed:
            raise ReleaseManagerError("forward rollback must replace an application image")
        original_refs = cast(dict[str, object], snapshot["current_refs"])
        original_ids = cast(dict[str, object], snapshot["image_ids"])
        for name in ("api", "web"):
            image = candidate.images[name]
            differs = image.ref != source.images[name].ref
            if image.changed is not differs:
                raise ReleaseManagerError("forward rollback changed flags are invalid")
            if not image.changed:
                if image.image_id != source.images[name].image_id:
                    raise ReleaseManagerError("unchanged forward rollback image drifted")
                continue
            if (
                image.image_id == source.images[name].image_id
                or image.ref == original_refs[name]
                or image.image_id == original_ids[name]
            ):
                raise ReleaseManagerError(
                    "forward rollback cannot directly restore a previous image"
                )

    def _validate_staged_production_release(
        self,
        store: ReleaseStore,
        manifest: ReleaseManifest,
        state: Mapping[str, object],
    ) -> None:
        """跨进程恢复前重验 staged 类型；缺失或漂移一律失败关闭。"""

        if store.release_id != manifest.release_id:
            raise ReleaseManagerError("staged release identity is invalid")
        self._assert_production_topology(state)
        self._reject_historical_production_images(manifest)
        release_kind = state.get("release_kind")
        if release_kind == "standard":
            _require_offline_full_update(manifest)
            if any(
                field in state
                for field in (
                    "forward_rollback_of",
                    "forward_rollback_source_commit",
                    "schema_retained_at",
                )
            ):
                raise ReleaseManagerError("staged release metadata is invalid")
            return
        if release_kind == "bootstrap":
            raise ReleaseManagerError("staged bootstrap release requires bootstrap manual recovery")
        if release_kind != "forward_rollback":
            raise ReleaseManagerError("staged release metadata is invalid")
        source_release_id = state.get("forward_rollback_of")
        source_commit = state.get("forward_rollback_source_commit")
        retained_schema = state.get("schema_retained_at")
        if type(source_release_id) is not str:
            raise ReleaseManagerError("staged forward rollback metadata is invalid")
        source_store = ReleaseStore(self.release_root, source_release_id)
        source_state = source_store.read_state()
        if source_state.get("state") != ReleaseState.SUCCEEDED.value:
            raise ReleaseManagerError("forward rollback source release is not succeeded")
        self._assert_production_topology(source_state)
        source = self._stored_manifest(source_store)
        if source_commit != source.commit or retained_schema != source.migration_target:
            raise ReleaseManagerError("staged forward rollback metadata is invalid")
        self._validate_forward_rollback_candidate(
            source,
            self._read_snapshot(source_store),
            manifest,
        )
