"""发布包 staging 校验、离线信任链与证据核验 Mixin。"""

from __future__ import annotations

import ast
import hashlib
import hmac
import json
import os
import re
import stat
import uuid
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from offline_image_archive import (
    OfflineImageArchive,
    OfflineImageArchiveError,
    OfflineImageIndex,
    load_offline_image_index_bytes,
    validate_offline_image_archive,
)
from release_manager_contracts import (
    _APP_VERSION_RE,
    _BOOTSTRAP_STATE_NAME,
    _CONTAINER_ID_RE,
    _CONTROL_SMOKE_PURPOSE,
    _DIRECTORY,
    _DRILL_DATABASE_RE,
    _ENV_IMAGE_KEYS,
    _IMAGE_ID_RE,
    _IMAGE_NAMES,
    _MAX_JSON_BYTES,
    _MAX_SIGNATURE_BYTES,
    _MIGRATION_RE,
    _NOFOLLOW,
    _OFFLINE_IMAGE_INSPECT_FORMAT,
    _OFFLINE_SIGNING_KEY_ID,
    _OFFLINE_SIGNING_PUBLIC_KEY,
    _OFFLINE_SIGNING_TRUST_GID,
    _OFFLINE_SIGNING_TRUST_MODE,
    _OFFLINE_SIGNING_TRUST_UID,
    _OPENSSL,
    _POSTGRES_NORMALIZED_VERSION_RE,
    _PRODUCTION_RELEASE_ROOT,
    _RECOVERY_STATE_NAME,
    _REDIS_NORMALIZED_VERSION_RE,
    _REPO_DIGEST_RE,
    _REPORT_HASH_RE,
    _RUNTIME_ROOT_NAME,
    _RUNTIME_SERVICES,
    _SAFE_DEVELOPMENT_REF_RE,
    _SAFE_ID_RE,
    _SMOKE_PARENT_RE,
    _WORKFLOW_REPOSITORY_RE,
    ReleaseManagerError,
    _bound_evidence_metadata,
    _exact_object,
    _hash_file,
    _parse_utc,
    _read_bound_json,
    _read_json,
    _read_safe_bytes,
    _require_offline_full_update,
    _runtime_attr,
    _safe_id,
    _service_image_name,
    _validate_staging_directory,
)
from release_manifest import (
    OFFLINE_IMAGE_SOURCE,
    MigrationCompatibility,
    ReleaseManifest,
    ReleaseManifestError,
    load_manifest_bytes,
    release_evidence_ref,
    validate_changed_images,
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

_RELEASE_REPORT_FIELDS = frozenset(
    {
        "schema_version",
        "gate_type",
        "candidate_commit",
        "source",
        "generated_at",
        "trivy_image",
        "images",
        "promotion_source",
        "passed",
    }
)
_RELEASE_SOURCE_FIELDS = frozenset(
    {
        "app_version",
        "git_sha",
        "schema_revision",
        "openapi_sha256",
        "workflow_repository",
        "workflow_run_id",
        "workflow_run_attempt",
        "sbom_sha256",
    }
)
_RELEASE_IMAGE_FIELDS = frozenset(
    {"ref", "image_id", "repo_digests", "scan_report_sha256", "scan_passed"}
)
_PROMOTION_SOURCE_FIELDS = frozenset({"report_sha256", "candidate_commit", "source", "images"})
_PROMOTION_IMAGE_FIELDS = frozenset({"ref", "image_id", "scan_report_sha256"})
_CONTROL_SMOKE_REPORT_FIELDS = frozenset(
    {
        "schema_version",
        "gate_type",
        "candidate_commit",
        "generated_at",
        "purpose",
        "scan_performed",
        "authorized_for_control_smoke",
        "images",
    }
)
_CONTROL_SMOKE_IMAGE_FIELDS = frozenset({"ref", "image_id", "platform"})
_DATA_REPORT_FIELDS = frozenset(
    {
        "schema_version",
        "gate_type",
        "candidate_commit",
        "generated_at",
        "images",
        "checks",
        "passed",
    }
)
_DATA_IMAGE_FIELDS = frozenset({"ref", "image_id", "platform", "version", "major"})
_DATA_CHECK_FIELDS = frozenset(
    {
        "postgres_role_constraints",
        "postgres_restart_persistence",
        "redis_aof_restart_persistence",
    }
)
_CHANGE_FIELDS = frozenset(
    {
        "schema_version",
        "record_type",
        "change_id",
        "release_id",
        "target_commit",
        "target_postgres_image_id",
        "approval",
        "restore",
    }
)
_APPROVAL_FIELDS = frozenset({"status", "approved_by", "approved_at"})
_RESTORE_BINDING_FIELDS = frozenset({"snapshot_id", "report_sha256"})
_RESTORE_REPORT_FIELDS = frozenset(
    {
        "schema_version",
        "status",
        "metric_scope",
        "business_rto_evidence",
        "snapshot_id",
        "recovery_crypto_generation_id",
        "backup_passphrase_generation_id",
        "git_commit",
        "database",
        "started_at",
        "finished_at",
        "restore_seconds",
        "restore_budget_seconds",
        "within_restore_budget",
        "checks",
        "crypto_probe_receipts",
        "table_counts",
    }
)
_RESTORE_CHECK_FIELDS = frozenset(
    {
        "alembic_version",
        "role_flags",
        "audit_privileges",
        "crypto_generation_binding",
        "historical_ciphertext_validation",
        "pre_migration_crypto_validation",
        "post_migration_crypto_validation",
    }
)
_TABLE_COUNT_FIELDS = frozenset({"sms_batch", "audit_log", "raw_vendor_log", "sms_message"})
_RESTORE_CRYPTO_PROBE_FIELDS = frozenset({"schema_version", "status", "counts", "coverage"})
_RESTORE_CRYPTO_PROBE_COUNT_FIELDS = frozenset(
    {
        "audit_context_keys",
        "encrypted_columns",
        "encrypted_rows",
        "ciphertext_samples_verified",
        "key_version_columns",
        "referenced_key_versions",
        "sms_message_rows",
    }
)
_RESTORE_CRYPTO_PROBE_COVERAGE_FIELDS = frozenset(
    {
        "app.callback_secret_enc",
        "blacklist.phone_enc",
        "callback_task.callback_secret_enc",
        "import_phone.phone_enc",
        "raw_vendor_log.payload_enc",
        "reply_event.content_enc",
        "reply_event.phone_enc",
        "report_event.phone_enc",
        "sensitive_metadata_archive.value_enc",
        "sms_batch.display_content_enc",
        "sms_batch.send_content_enc",
        "sms_message.phone_enc",
        "sms_reply.phone_enc",
        "sms_template.content_enc",
        "sms_template.name_enc",
        "unmatched_report.phone_enc",
    }
)
_RESTORE_CRYPTO_PROBE_COVERAGE_VALUE_FIELDS = frozenset({"rows", "key_versions_verified"})


def _read_offline_trust_bytes(path: Path, *, maximum: int) -> bytes:
    """读取固定 root 信任材料，并拒绝任何所有权或元数据漂移。"""

    try:
        before = path.lstat()
        descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW)
    except OSError as exc:
        raise ReleaseManagerError("offline release trust material is unavailable") from exc
    try:
        trust_uid = _runtime_attr("_OFFLINE_SIGNING_TRUST_UID", _OFFLINE_SIGNING_TRUST_UID)
        trust_gid = _runtime_attr("_OFFLINE_SIGNING_TRUST_GID", _OFFLINE_SIGNING_TRUST_GID)
        trust_mode = _runtime_attr(
            "_OFFLINE_SIGNING_TRUST_MODE",
            _OFFLINE_SIGNING_TRUST_MODE,
        )
        opened = os.fstat(descriptor)
        identity = (
            before.st_dev,
            before.st_ino,
            before.st_mode,
            before.st_uid,
            before.st_gid,
            before.st_nlink,
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        )
        if identity != (
            opened.st_dev,
            opened.st_ino,
            opened.st_mode,
            opened.st_uid,
            opened.st_gid,
            opened.st_nlink,
            opened.st_size,
            opened.st_mtime_ns,
            opened.st_ctime_ns,
        ):
            raise ReleaseManagerError("offline release trust material changed while opening")
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_uid != trust_uid
            or opened.st_gid != trust_gid
            or opened.st_nlink != 1
            or stat.S_IMODE(opened.st_mode) != trust_mode
            or not 1 <= opened.st_size <= maximum
        ):
            raise ReleaseManagerError("offline release trust material is unsafe")
        chunks: list[bytes] = []
        size = 0
        while chunk := os.read(descriptor, min(64 * 1024, maximum + 1 - size)):
            chunks.append(chunk)
            size += len(chunk)
            if size > maximum:
                raise ReleaseManagerError("offline release trust material is oversized")
        payload = b"".join(chunks)
        if size != opened.st_size:
            raise ReleaseManagerError("offline release trust material is incomplete")
        after = os.fstat(descriptor)
        if identity != (
            after.st_dev,
            after.st_ino,
            after.st_mode,
            after.st_uid,
            after.st_gid,
            after.st_nlink,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise ReleaseManagerError("offline release trust material changed while reading")
        return payload
    finally:
        os.close(descriptor)


def _expected_bundle_names(manifest: ReleaseManifest) -> set[str]:
    names = {"manifest.json", cast(str, manifest.evidence["release_gate"])}
    if manifest.signing is not None:
        names.add(manifest.signing["file"])
    offline_index = manifest.evidence.get("offline_image_index")
    if offline_index is not None:
        if not isinstance(offline_index, Mapping):
            raise ReleaseManagerError("staging offline image index mapping is invalid")
        names.add(offline_index["file"])
    for spec in manifest.images.values():
        if spec.archive_file is not None:
            names.add(spec.archive_file)
    data_name = manifest.evidence["data_images"]
    if data_name is not None:
        if manifest.schema_version == 2:
            filename, _, _ = _bound_evidence_metadata(
                data_name,
                "staging data image evidence",
            )
            names.add(filename)
        else:
            names.add(cast(str, data_name))
    backup = manifest.evidence["backup_restore_change"]
    if backup is not None:
        if not isinstance(backup, Mapping):
            raise ReleaseManagerError("staging backup evidence mapping is invalid")
        if manifest.schema_version == 2:
            for label in ("record", "restore_report"):
                filename, _, _ = _bound_evidence_metadata(
                    backup.get(label),
                    f"staging backup evidence {label}",
                )
                names.add(filename)
        else:
            names.update(cast(str, value) for value in backup.values())
    return names


def _validate_staging_bundle(
    manifest_path: Path,
    expected_uid: int,
) -> tuple[ReleaseManifest, bytes, list[Path]]:
    if not manifest_path.is_absolute() or manifest_path.name != "manifest.json":
        raise ReleaseManagerError("staging manifest path must be absolute")
    _validate_staging_directory(manifest_path.parent.parent, expected_uid)
    _validate_staging_directory(manifest_path.parent, expected_uid)
    try:
        manifest_info = manifest_path.lstat()
    except OSError as exc:
        raise ReleaseManagerError("staging manifest is unavailable") from exc
    if (
        stat.S_ISLNK(manifest_info.st_mode)
        or not stat.S_ISREG(manifest_info.st_mode)
        or manifest_info.st_uid != expected_uid
        or stat.S_IMODE(manifest_info.st_mode) != 0o600
    ):
        raise ReleaseManagerError("staging manifest ownership or mode is unsafe")
    try:
        manifest_bytes = _read_safe_bytes(
            manifest_path,
            expected_uid=expected_uid,
            expected_mode=0o600,
            maximum=_runtime_attr("_MAX_JSON_BYTES", _MAX_JSON_BYTES),
        )
        manifest = load_manifest_bytes(manifest_bytes)
    except ReleaseManifestError as exc:
        raise ReleaseManagerError("staging manifest is invalid") from exc
    expected = _expected_bundle_names(manifest)
    try:
        entries = list(os.scandir(manifest_path.parent))
    except OSError as exc:
        raise ReleaseManagerError("staging bundle inventory is unavailable") from exc
    if {entry.name for entry in entries} != expected:
        raise ReleaseManagerError("staging bundle is not a closed file set")
    for entry in entries:
        info = entry.stat(follow_symlinks=False)
        if (
            entry.is_symlink()
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != expected_uid
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise ReleaseManagerError("staging bundle file ownership or mode is unsafe")
    return manifest, manifest_bytes, [manifest_path.parent / name for name in sorted(expected)]


def _copy_atomic(
    source: Path,
    destination: Path,
    *,
    expected_size: int | None = None,
    maximum_size: int | None = None,
) -> None:
    source_info = source.lstat()
    if source_info.st_mode is None or not stat.S_ISREG(source_info.st_mode):
        raise ReleaseManagerError("staging source is not a regular file")
    if expected_size is not None and source_info.st_size != expected_size:
        raise ReleaseManagerError("staging source size does not match manifest")
    if maximum_size is not None and source_info.st_size > maximum_size:
        raise ReleaseManagerError("staging source exceeds the allowed size")
    try:
        destination_info = destination.lstat()
    except FileNotFoundError:
        destination_info = None
    if destination_info is not None:
        if stat.S_ISLNK(destination_info.st_mode) or not stat.S_ISREG(destination_info.st_mode):
            raise ReleaseManagerError("stored artifact path is unsafe")
        if expected_size is not None and destination_info.st_size != expected_size:
            raise ReleaseManagerError("stored artifact size does not match manifest")
        if maximum_size is not None and destination_info.st_size > maximum_size:
            raise ReleaseManagerError("stored artifact exceeds the allowed size")
        if not hmac.compare_digest(_hash_file(source), _hash_file(destination)):
            raise ReleaseManagerError("stored artifact differs from staging")
        return
    temporary = destination.parent / f".{destination.name}.{uuid.uuid4().hex}.tmp"
    source_fd = os.open(source, os.O_RDONLY | _NOFOLLOW)
    destination_fd = -1
    try:
        opened = os.fstat(source_fd)
        if (
            (opened.st_dev, opened.st_ino, opened.st_size)
            != (source_info.st_dev, source_info.st_ino, source_info.st_size)
            or (expected_size is not None and opened.st_size != expected_size)
            or (maximum_size is not None and opened.st_size > maximum_size)
        ):
            raise ReleaseManagerError("staging source changed while opening")
        destination_fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW,
            0o600,
        )
        os.fchmod(destination_fd, 0o600)
        copied = 0
        while True:
            chunk = os.read(source_fd, 1024 * 1024)
            if not chunk:
                break
            copied += len(chunk)
            if expected_size is not None and copied > expected_size:
                raise ReleaseManagerError("staging source changed while copying")
            if maximum_size is not None and copied > maximum_size:
                raise ReleaseManagerError("staging source exceeds the allowed size")
            view = memoryview(chunk)
            while view:
                written = os.write(destination_fd, view)
                if written <= 0:
                    raise OSError("artifact copy made no progress")
                view = view[written:]
        after = os.fstat(source_fd)
        if copied != opened.st_size or (
            opened.st_dev,
            opened.st_ino,
            opened.st_mode,
            opened.st_uid,
            opened.st_gid,
            opened.st_nlink,
            opened.st_size,
            opened.st_mtime_ns,
            opened.st_ctime_ns,
        ) != (
            after.st_dev,
            after.st_ino,
            after.st_mode,
            after.st_uid,
            after.st_gid,
            after.st_nlink,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise ReleaseManagerError("staging source changed while copying")
        os.fsync(destination_fd)
        os.close(destination_fd)
        destination_fd = -1
        os.replace(temporary, destination)
        os.chmod(destination, 0o600, follow_symlinks=False)
        directory_fd = os.open(destination.parent, os.O_RDONLY | _DIRECTORY | _NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        os.close(source_fd)
        if destination_fd >= 0:
            os.close(destination_fd)
        with suppress(FileNotFoundError):
            temporary.unlink()


class _ReleaseBundleValidationMixin:
    """离线信任根、staging 发布包、证据链与候选镜像校验。"""

    def _copy_bundle(
        self,
        store: ReleaseStore,
        manifest_path: Path,
        files: Sequence[Path],
        manifest: ReleaseManifest,
    ) -> None:
        artifacts = store.release_dir / "artifacts"
        expected_sizes = {
            spec.archive_file: spec.archive_size
            for spec in manifest.images.values()
            if spec.archive_file is not None and spec.archive_size is not None
        }
        maximum_sizes = {
            cast(str, manifest.evidence["release_gate"]): _MAX_JSON_BYTES,
        }
        if manifest.signing is not None:
            expected_sizes[manifest.signing["file"]] = 64
        offline_index = manifest.evidence.get("offline_image_index")
        if offline_index is not None:
            if not isinstance(offline_index, Mapping):
                raise ReleaseManagerError("offline image index binding is invalid")
            maximum_sizes[cast(str, offline_index["file"])] = _MAX_JSON_BYTES
        if manifest.schema_version == 2:
            data_binding = manifest.evidence["data_images"]
            if data_binding is not None:
                filename, _, size = _bound_evidence_metadata(
                    data_binding,
                    "data image evidence",
                )
                expected_sizes[filename] = size
            backup_binding = manifest.evidence["backup_restore_change"]
            if backup_binding is not None:
                if not isinstance(backup_binding, Mapping):
                    raise ReleaseManagerError("backup evidence mapping is invalid")
                for label in ("record", "restore_report"):
                    filename, _, size = _bound_evidence_metadata(
                        backup_binding.get(label),
                        f"backup evidence {label}",
                    )
                    expected_sizes[filename] = size
        else:
            data_name = manifest.evidence["data_images"]
            if data_name is not None:
                maximum_sizes[cast(str, data_name)] = _MAX_JSON_BYTES
            backup_binding = manifest.evidence["backup_restore_change"]
            if backup_binding is not None:
                if not isinstance(backup_binding, Mapping):
                    raise ReleaseManagerError("backup evidence mapping is invalid")
                for filename in backup_binding.values():
                    maximum_sizes[cast(str, filename)] = _MAX_JSON_BYTES
        for source in files:
            if source == manifest_path:
                continue
            _copy_atomic(
                source,
                artifacts / source.name,
                expected_size=expected_sizes.get(source.name),
                maximum_size=maximum_sizes.get(source.name),
            )

    def _freeze_offline_signing_closure(
        self,
        store: ReleaseStore,
        manifest: ReleaseManifest,
        staging_files: Sequence[Path],
    ) -> None:
        """只冻结 Ed25519 签名，再允许复制已签名的大闭包。"""

        if manifest.image_source != OFFLINE_IMAGE_SOURCE:
            return
        if manifest.signing is None:
            raise ReleaseManagerError("offline release signing metadata is unavailable")
        signature_name = manifest.signing["file"]
        matches = [path for path in staging_files if path.name == signature_name]
        if len(matches) != 1:
            raise ReleaseManagerError("offline release signature is unavailable")
        _copy_atomic(
            matches[0],
            store.release_dir / "artifacts" / signature_name,
            expected_size=64,
        )

    def _verify_offline_manifest_signature(
        self,
        manifest: ReleaseManifest,
        manifest_path: Path,
        artifacts: Path,
        *,
        expected_uid: int,
    ) -> None:
        """用主机固定信任根验证离线清单的确切冻结字节。"""

        if manifest.image_source != OFFLINE_IMAGE_SOURCE:
            return
        if manifest.signing is None:
            raise ReleaseManagerError("offline release signing metadata is unavailable")
        signing_key_id_path = _runtime_attr(
            "_OFFLINE_SIGNING_KEY_ID",
            _OFFLINE_SIGNING_KEY_ID,
        )
        signing_public_key_path = _runtime_attr(
            "_OFFLINE_SIGNING_PUBLIC_KEY",
            _OFFLINE_SIGNING_PUBLIC_KEY,
        )
        openssl_bin = _runtime_attr("_OPENSSL", _OPENSSL)
        key_id_payload = _read_offline_trust_bytes(
            signing_key_id_path,
            maximum=256,
        )
        if key_id_payload.endswith(b"\n"):
            key_id_payload = key_id_payload[:-1]
        if not key_id_payload or b"\n" in key_id_payload or b"\r" in key_id_payload:
            raise ReleaseManagerError("offline release signing key ID is invalid")
        try:
            key_id = key_id_payload.decode("ascii")
        except UnicodeError as exc:
            raise ReleaseManagerError("offline release signing key ID is invalid") from exc
        if (
            _SAFE_ID_RE.fullmatch(key_id) is None
            or ".." in key_id
            or not hmac.compare_digest(key_id, manifest.signing["key_id"])
        ):
            raise ReleaseManagerError("offline release signing key ID is not trusted")
        _read_offline_trust_bytes(
            signing_public_key_path,
            maximum=_MAX_JSON_BYTES,
        )
        _read_safe_bytes(
            manifest_path,
            expected_uid=expected_uid,
            expected_mode=0o600,
            maximum=_MAX_JSON_BYTES,
        )
        signature_path = artifacts / manifest.signing["file"]
        signature = _read_safe_bytes(
            signature_path,
            expected_uid=expected_uid,
            expected_mode=0o600,
            maximum=_MAX_SIGNATURE_BYTES,
        )
        if len(signature) != 64:
            raise ReleaseManagerError("offline release signature is invalid")
        self._run(
            [
                openssl_bin,
                "pkeyutl",
                "-verify",
                "-pubin",
                "-inkey",
                str(signing_public_key_path),
                "-sigfile",
                str(signature_path),
                "-rawin",
                "-in",
                str(manifest_path),
            ],
            "offline manifest signature verification",
        )

    def _release_app_version(
        self,
        manifest: ReleaseManifest,
        artifacts: Path,
    ) -> str:
        report = _exact_object(
            _read_bound_json(
                artifacts / cast(str, manifest.evidence["release_gate"]),
                cast(str, manifest.evidence["release_gate_sha256"]),
                "release evidence",
            ),
            _RELEASE_REPORT_FIELDS,
            "release evidence",
        )
        source = self._validate_release_source(
            report["source"],
            manifest,
            "release source evidence",
        )
        return cast(str, source["app_version"])

    def _validate_offline_image_index(
        self,
        manifest: ReleaseManifest,
        artifacts: Path,
    ) -> OfflineImageIndex:
        binding = manifest.evidence.get("offline_image_index")
        if not isinstance(binding, Mapping):
            raise ReleaseManagerError("offline image index binding is unavailable")
        index_path = artifacts / binding["file"]
        raw = _read_safe_bytes(
            index_path,
            expected_uid=os.geteuid(),
            expected_mode=0o600,
            maximum=_MAX_JSON_BYTES,
        )
        if not hmac.compare_digest(
            hashlib.sha256(raw).hexdigest(),
            binding["sha256"],
        ):
            raise ReleaseManagerError("offline image index hash does not match manifest")
        try:
            index = load_offline_image_index_bytes(raw)
        except OfflineImageArchiveError as exc:
            raise ReleaseManagerError("offline image index is invalid") from exc
        release_gate_path = artifacts / cast(str, manifest.evidence["release_gate"])
        try:
            release_gate_size = release_gate_path.stat(follow_symlinks=False).st_size
        except OSError as exc:
            raise ReleaseManagerError("offline release evidence is unavailable") from exc
        if (
            index.candidate_commit != manifest.commit
            or index.release_gate.file != manifest.evidence["release_gate"]
            or index.release_gate.sha256 != manifest.evidence["release_gate_sha256"]
            or index.release_gate.size != release_gate_size
        ):
            raise ReleaseManagerError("offline image index is not bound to release evidence")
        for name in _IMAGE_NAMES:
            spec = manifest.images[name]
            image = index.images[name]
            if (
                image.image_id != spec.image_id
                or image.archive.file != f"images/{spec.archive_file}"
                or image.archive.sha256 != spec.archive_sha256
                or image.archive.size != spec.archive_size
            ):
                raise ReleaseManagerError("offline image index is not bound to manifest")
        return index

    def _validate_offline_archives(
        self,
        manifest: ReleaseManifest,
        artifacts: Path,
    ) -> dict[str, OfflineImageArchive]:
        """在任何导入前一次性验证四个冻结 archive 的文件边界与摘要。"""

        self._validate_offline_image_index(manifest, artifacts)
        validated: dict[str, OfflineImageArchive] = {}
        try:
            for name in _IMAGE_NAMES:
                spec = manifest.images[name]
                if (
                    spec.archive_file is None
                    or spec.archive_sha256 is None
                    or spec.archive_size is None
                ):
                    raise OfflineImageArchiveError(
                        "offline release archive declaration is incomplete"
                    )
                validated[name] = validate_offline_image_archive(
                    (artifacts / spec.archive_file).absolute(),
                    name=name,
                    expected_sha256=spec.archive_sha256,
                    expected_size=spec.archive_size,
                )
        except OfflineImageArchiveError as exc:
            raise ReleaseManagerError("offline release archive validation failed") from exc
        return validated

    def _inspect_offline_image(
        self,
        manifest: ReleaseManifest,
        *,
        name: str,
        app_version: str,
        allow_missing: bool,
    ) -> bool:
        spec = manifest.images[name]
        context = "offline target image inspection"
        argv = [
            "docker",
            "image",
            "inspect",
            "--format",
            _runtime_attr("_OFFLINE_IMAGE_INSPECT_FORMAT", _OFFLINE_IMAGE_INSPECT_FORMAT),
            spec.image_id,
        ]
        if self._active_store is not None:
            self._active_store.record_intent("external_command", {"check": context})
        result = self.runner.run(argv, cwd=self.root)
        if result.returncode != 0:
            if allow_missing:
                if self._active_store is not None:
                    self._active_store.record_observation(
                        "external_command",
                        {"check": context, "present": False},
                    )
                return False
            raise ReleaseManagerError(f"{context} failed")
        expected = (
            f"{spec.image_id}|linux/amd64|{app_version}|"
            f"{manifest.commit}|{manifest.migration_target}"
        )
        if not hmac.compare_digest(self._line(result, context), expected):
            raise ReleaseManagerError("offline target image identity is invalid")
        if self._active_store is not None:
            self._active_store.record_observation(
                "external_command",
                {"check": context, "passed": True},
            )
        return True

    def _current_git_commit(self) -> str:
        """读取干净工作树的唯一 HEAD，供发布与启动门禁共同绑定。"""

        status = self._run(
            self._git_argv(
                "status",
                "--porcelain",
                "--untracked-files=normal",
            ),
            "Git cleanliness check",
            git=True,
        )
        if status.stdout:
            raise ReleaseManagerError("Git worktree is not clean")
        commit = self._line(
            self._run(
                self._git_argv("rev-parse", "HEAD"),
                "Git commit check",
                git=True,
            ),
            "Git commit check",
        )
        if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
            raise ReleaseManagerError("Git commit is invalid")
        return commit

    def _validate_git(self, manifest: ReleaseManifest) -> str:
        if self.mode == "production" and not hmac.compare_digest(
            self.control_root.name,
            manifest.commit,
        ):
            raise ReleaseManagerError("control snapshot does not match the manifest")
        commit = self._current_git_commit()
        if not hmac.compare_digest(commit, manifest.commit):
            raise ReleaseManagerError("Git commit does not match the manifest")
        return commit

    def _validate_migration_direction(self, manifest: ReleaseManifest) -> None:
        """静态证明 target 沿 Alembic down_revision 链向前继承自 from。"""

        versions = self.control_root / "backend" / "migrations" / "versions"
        try:
            metadata = versions.lstat()
            paths = sorted(versions.glob("*.py"))
        except OSError as exc:
            raise ReleaseManagerError("migration graph is unavailable") from exc
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode) or not paths:
            raise ReleaseManagerError("migration graph is unavailable")

        parents: dict[str, str | None] = {}
        for path in paths:
            try:
                module = ast.parse(
                    _read_safe_bytes(path, maximum=_MAX_JSON_BYTES),
                    filename=path.name,
                )
            except (SyntaxError, ValueError) as exc:
                raise ReleaseManagerError("migration graph is invalid") from exc
            assignments: dict[str, object] = {}
            for statement in module.body:
                target: ast.expr | None = None
                value: ast.expr | None = None
                if isinstance(statement, ast.AnnAssign):
                    target, value = statement.target, statement.value
                elif isinstance(statement, ast.Assign) and len(statement.targets) == 1:
                    target, value = statement.targets[0], statement.value
                if (
                    not isinstance(target, ast.Name)
                    or target.id not in {"revision", "down_revision"}
                    or value is None
                ):
                    continue
                if target.id in assignments:
                    raise ReleaseManagerError("migration graph is invalid")
                try:
                    assignments[target.id] = ast.literal_eval(value)
                except (ValueError, SyntaxError) as exc:
                    raise ReleaseManagerError("migration graph is invalid") from exc
            revision = assignments.get("revision")
            parent = assignments.get("down_revision")
            if (
                type(revision) is not str
                or _MIGRATION_RE.fullmatch(revision) is None
                or (parent is not None and type(parent) is not str)
                or (type(parent) is str and _MIGRATION_RE.fullmatch(parent) is None)
                or revision in parents
            ):
                raise ReleaseManagerError("migration graph is invalid")
            parents[revision] = parent

        if manifest.migration_from not in parents or manifest.migration_target not in parents:
            raise ReleaseManagerError("migration endpoints are absent from the candidate graph")
        cursor = manifest.migration_target
        visited: set[str] = set()
        while cursor != manifest.migration_from:
            if cursor in visited:
                raise ReleaseManagerError("migration graph contains a cycle")
            visited.add(cursor)
            parent = parents.get(cursor)
            if parent is None:
                raise ReleaseManagerError(
                    "migration target is not a forward descendant of migration.from"
                )
            cursor = parent

    def _root_env_refs(self) -> dict[str, str]:
        try:
            lines = self._read_environment_bytes().decode("utf-8").splitlines()
        except (ReleaseManagerError, UnicodeError) as exc:
            raise ReleaseManagerError("root env is unavailable") from exc
        by_key = {value: name for name, value in _ENV_IMAGE_KEYS.items()}
        refs: dict[str, str] = {}
        seen: set[str] = set()
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key not in by_key:
                continue
            if key in seen or not value or value != value.strip():
                raise ReleaseManagerError("root env image references are invalid")
            seen.add(key)
            refs[by_key[key]] = value
        if seen != set(by_key):
            raise ReleaseManagerError("root env must define exactly four image references")
        for ref in refs.values():
            if self.mode == "production":
                valid = (
                    _REPO_DIGEST_RE.fullmatch(ref) is not None
                    or _IMAGE_ID_RE.fullmatch(ref) is not None
                )
            else:
                valid = (
                    _SAFE_DEVELOPMENT_REF_RE.fullmatch(ref) is not None
                    and ".." not in ref
                    and "//" not in ref
                )
            if not valid:
                raise ReleaseManagerError("root env image reference is unsafe")
        return refs

    def _current_refs(self, manifest: ReleaseManifest) -> dict[str, str]:
        refs = self._root_env_refs()
        try:
            validate_changed_images(manifest, refs)
        except ReleaseManifestError as exc:
            raise ReleaseManagerError("changed images do not match root env") from exc
        return refs

    def _validate_control_smoke_context(self, manifest: ReleaseManifest) -> None:
        if manifest.mode != "development" or self.mode != "development":
            raise ReleaseManagerError(
                "control smoke release evidence is only valid for development"
            )
        if os.environ.get("SMS_RELEASE_SMOKE") != "1":
            raise ReleaseManagerError("control smoke context is not fully gated")
        if os.environ.get("SMS_RELEASE_ROOT") != str(self.release_root):
            raise ReleaseManagerError("control smoke context is not fully gated")
        if self.release_root == _PRODUCTION_RELEASE_ROOT:
            raise ReleaseManagerError("control smoke context is not fully gated")
        validated_root = self._validate_smoke_release_root()
        if validated_root == _PRODUCTION_RELEASE_ROOT:
            raise ReleaseManagerError("control smoke context is not fully gated")
        runtime_value = os.environ.get("SMS_RUNTIME_ROOT")
        if not runtime_value:
            raise ReleaseManagerError("control smoke context is not fully gated")
        runtime_root = Path(runtime_value)
        raw_runtime = str(runtime_root)
        if (
            not runtime_root.is_absolute()
            or ".." in runtime_root.parts
            or runtime_root.name != _RUNTIME_ROOT_NAME
            or runtime_root.parent != self.release_root.parent
            or any(ord(character) < 32 or ord(character) == 127 for character in raw_runtime)
        ):
            raise ReleaseManagerError("control smoke context is not fully gated")
        try:
            runtime_info = runtime_root.lstat()
            runtime_resolved = runtime_root.resolve(strict=True)
            parent_resolved = self.release_root.parent.resolve(strict=True)
        except (FileNotFoundError, OSError) as exc:
            raise ReleaseManagerError("control smoke context is not fully gated") from exc
        if (
            stat.S_ISLNK(runtime_info.st_mode)
            or not stat.S_ISDIR(runtime_info.st_mode)
            or runtime_info.st_uid != os.geteuid()
            or stat.S_IMODE(runtime_info.st_mode) != 0o700
            or runtime_resolved.parent != parent_resolved
        ):
            raise ReleaseManagerError("control smoke context is not fully gated")
        compose_project = os.environ.get("COMPOSE_PROJECT_NAME")
        if (
            type(compose_project) is not str
            or compose_project != self.release_root.parent.name
            or _SMOKE_PARENT_RE.fullmatch(compose_project) is None
        ):
            raise ReleaseManagerError("control smoke context is not fully gated")

    def _validate_release_runtime_context(self, manifest: ReleaseManifest) -> None:
        """在任何发布运行态读取或写入前重验隔离 control-smoke 身份。"""

        if (
            self.mode == "development"
            and manifest.evidence["release_gate_kind"] == "release_control_smoke"
        ):
            self._validate_control_smoke_context(manifest)

    def _validate_control_smoke_evidence(
        self,
        manifest: ReleaseManifest,
        artifacts: Path,
    ) -> None:
        path = artifacts / cast(str, manifest.evidence["release_gate"])
        report = _exact_object(
            _read_bound_json(
                path,
                cast(str, manifest.evidence["release_gate_sha256"]),
                "control smoke evidence",
            ),
            _CONTROL_SMOKE_REPORT_FIELDS,
            "control smoke evidence",
        )
        if (
            report["schema_version"] != 1
            or report["gate_type"] != "release_control_smoke"
            or report["candidate_commit"] != manifest.commit
            or report["purpose"] != _CONTROL_SMOKE_PURPOSE
            or report["scan_performed"] is not False
            or report["authorized_for_control_smoke"] is not True
        ):
            raise ReleaseManagerError("control smoke evidence is not a bound authorized report")
        _parse_utc(report["generated_at"], "control smoke evidence generated_at")
        images = _exact_object(
            report["images"],
            frozenset(_IMAGE_NAMES),
            "control smoke evidence images",
        )
        for name in _IMAGE_NAMES:
            image = _exact_object(
                images[name],
                _CONTROL_SMOKE_IMAGE_FIELDS,
                "control smoke image evidence",
            )
            if (
                image["ref"] != manifest.images[name].ref
                or image["image_id"] != manifest.images[name].image_id
                or image["platform"] != "linux/amd64"
            ):
                raise ReleaseManagerError("control smoke image evidence is not bound")

    def _validate_release_evidence(
        self,
        manifest: ReleaseManifest,
        artifacts: Path,
    ) -> tuple[str, bool]:
        gate_kind = cast(str, manifest.evidence["release_gate_kind"])
        if gate_kind == "release_control_smoke":
            self._validate_control_smoke_context(manifest)
            self._validate_control_smoke_evidence(manifest, artifacts)
            return gate_kind, False
        path = artifacts / cast(str, manifest.evidence["release_gate"])
        report = _exact_object(
            _read_bound_json(
                path,
                cast(str, manifest.evidence["release_gate_sha256"]),
                "release evidence",
            ),
            _RELEASE_REPORT_FIELDS,
            "release evidence",
        )
        if (
            report["schema_version"] != 1
            or report["gate_type"] != "release"
            or report["passed"] is not True
            or report["candidate_commit"] != manifest.commit
        ):
            raise ReleaseManagerError("release evidence is not a passing bound report")
        _parse_utc(report["generated_at"], "release evidence generated_at")
        release_source = self._validate_release_source(
            report["source"],
            manifest,
            "release source evidence",
        )
        if (
            type(report["trivy_image"]) is not str
            or _REPO_DIGEST_RE.fullmatch(report["trivy_image"]) is None
        ):
            raise ReleaseManagerError("release evidence scanner is not digest pinned")
        if manifest.image_source == OFFLINE_IMAGE_SOURCE:
            self._validate_offline_image_index(manifest, artifacts)
        images = _exact_object(
            report["images"],
            frozenset(_IMAGE_NAMES),
            "release evidence images",
        )
        offline = manifest.image_source == OFFLINE_IMAGE_SOURCE
        for name in _IMAGE_NAMES:
            image = _exact_object(
                images[name],
                _RELEASE_IMAGE_FIELDS,
                "release image evidence",
            )
            repo_digests = image["repo_digests"]
            if type(repo_digests) is not list or not all(
                type(value) is str and _REPO_DIGEST_RE.fullmatch(value) is not None
                for value in repo_digests
            ):
                raise ReleaseManagerError("release RepoDigests evidence is invalid")
            if (
                image["ref"] != release_evidence_ref(manifest, name)
                or image["image_id"] != manifest.images[name].image_id
                or type(image["scan_report_sha256"]) is not str
                or _REPORT_HASH_RE.fullmatch(image["scan_report_sha256"]) is None
                or image["scan_passed"] is not True
            ):
                raise ReleaseManagerError("release image evidence is not bound")
            if (
                self.mode == "production"
                and not offline
                and manifest.images[name].ref not in repo_digests
            ):
                raise ReleaseManagerError("production release evidence lacks target RepoDigest")
        promotion = report["promotion_source"]
        if self.mode == "development":
            if promotion is not None:
                raise ReleaseManagerError("development release evidence cannot be promoted")
            return gate_kind, True
        if offline:
            if promotion is not None:
                raise ReleaseManagerError("offline release evidence cannot have a promotion source")
            return gate_kind, True
        source = _exact_object(
            promotion,
            _PROMOTION_SOURCE_FIELDS,
            "promotion source evidence",
        )
        if (
            source["candidate_commit"] != manifest.commit
            or type(source["report_sha256"]) is not str
            or _REPORT_HASH_RE.fullmatch(source["report_sha256"]) is None
        ):
            raise ReleaseManagerError("promotion source evidence is not bound")
        promoted_source = self._validate_release_source(
            source["source"],
            manifest,
            "promotion source metadata",
        )
        if promoted_source != release_source:
            raise ReleaseManagerError("promotion source metadata is not bound")
        source_images = _exact_object(
            source["images"],
            frozenset(_IMAGE_NAMES),
            "promotion source images",
        )
        for name in _IMAGE_NAMES:
            source_image = _exact_object(
                source_images[name],
                _PROMOTION_IMAGE_FIELDS,
                "promotion source image",
            )
            if (
                source_image["ref"] != f"sms-platform-release-{name}:{manifest.commit}"
                or source_image["image_id"] != manifest.images[name].image_id
                or type(source_image["scan_report_sha256"]) is not str
                or _REPORT_HASH_RE.fullmatch(source_image["scan_report_sha256"]) is None
            ):
                raise ReleaseManagerError("promotion source image is not bound")
        return gate_kind, True

    def _validate_release_source(
        self,
        value: object,
        manifest: ReleaseManifest,
        context: str,
    ) -> dict[str, Any]:
        source = _exact_object(value, _RELEASE_SOURCE_FIELDS, context)
        sboms = _exact_object(
            source["sbom_sha256"],
            frozenset(_IMAGE_NAMES),
            f"{context} SBOMs",
        )
        workflow_repository = source["workflow_repository"]
        if (
            type(source["app_version"]) is not str
            or _APP_VERSION_RE.fullmatch(source["app_version"]) is None
            or source["git_sha"] != manifest.commit
            or source["schema_revision"] != manifest.migration_target
            or type(source["openapi_sha256"]) is not str
            or _REPORT_HASH_RE.fullmatch(source["openapi_sha256"]) is None
            or type(workflow_repository) is not str
            or _WORKFLOW_REPOSITORY_RE.fullmatch(workflow_repository) is None
            or (self.mode == "production" and workflow_repository == "local")
            or type(source["workflow_run_id"]) is not int
            or type(source["workflow_run_attempt"]) is not int
            or source["workflow_run_id"] < (1 if workflow_repository != "local" else 0)
            or source["workflow_run_attempt"] < (1 if workflow_repository != "local" else 0)
            or any(
                type(digest) is not str or _REPORT_HASH_RE.fullmatch(digest) is None
                for digest in sboms.values()
            )
        ):
            raise ReleaseManagerError(f"{context} is invalid")
        return source

    def _validate_data_evidence(
        self,
        manifest: ReleaseManifest,
        artifacts: Path,
    ) -> dict[str, dict[str, object]] | None:
        binding = manifest.evidence["data_images"]
        if binding is None:
            return None
        if manifest.schema_version == 2:
            filename, expected_sha256, expected_size = _bound_evidence_metadata(
                binding,
                "data image evidence",
            )
            payload = _read_bound_json(
                artifacts / filename,
                expected_sha256,
                "data image evidence",
                expected_size=expected_size,
            )
        else:
            filename = cast(str, binding)
            payload = _read_json(artifacts / filename, "data image evidence")
        report = _exact_object(
            payload,
            _DATA_REPORT_FIELDS,
            "data image evidence",
        )
        if (
            report["schema_version"] != 1
            or report["gate_type"] != "data_images"
            or report["passed"] is not True
            or report["candidate_commit"] != manifest.commit
        ):
            raise ReleaseManagerError("data image evidence is not a passing bound report")
        _parse_utc(report["generated_at"], "data image evidence generated_at")
        checks = _exact_object(report["checks"], _DATA_CHECK_FIELDS, "data image checks")
        if any(checks[name] is not True for name in _DATA_CHECK_FIELDS):
            raise ReleaseManagerError("data image checks did not all pass")
        images = _exact_object(
            report["images"],
            frozenset({"postgres", "redis"}),
            "data image evidence images",
        )
        validated: dict[str, dict[str, object]] = {}
        for name in ("postgres", "redis"):
            image = _exact_object(images[name], _DATA_IMAGE_FIELDS, "data image evidence")
            version = image["version"]
            major = image["major"]
            if (
                type(version) is not str
                or type(major) is not int
                or major <= 0
                or (
                    name == "postgres"
                    and _POSTGRES_NORMALIZED_VERSION_RE.fullmatch(version) is None
                )
                or (name == "redis" and _REDIS_NORMALIZED_VERSION_RE.fullmatch(version) is None)
                or int(version.split(".", 1)[0]) != major
            ):
                raise ReleaseManagerError("data image version evidence is invalid")
            if (
                image["ref"] != release_evidence_ref(manifest, name)
                or image["image_id"] != manifest.images[name].image_id
                or image["platform"] != "linux/amd64"
            ):
                raise ReleaseManagerError("data image evidence is not bound")
            validated[name] = image
        return validated

    @staticmethod
    def _validate_restore_crypto_probe_receipt(
        value: object,
        context: str,
    ) -> str:
        probe = _exact_object(value, _RESTORE_CRYPTO_PROBE_FIELDS, context)
        counts = _exact_object(
            probe["counts"],
            _RESTORE_CRYPTO_PROBE_COUNT_FIELDS,
            context,
        )
        coverage = _exact_object(
            probe["coverage"],
            _RESTORE_CRYPTO_PROBE_COVERAGE_FIELDS,
            context,
        )
        status = probe["status"]
        if (
            probe["schema_version"] != 2
            or status not in {"performed", "not_applicable_empty"}
            or any(type(item) is not int or item < 0 for item in counts.values())
        ):
            raise ReleaseManagerError("restore report crypto receipt is invalid")
        encrypted_rows = 0
        samples = 0
        sms_message_rows = -1
        for label in _RESTORE_CRYPTO_PROBE_COVERAGE_FIELDS:
            item = _exact_object(
                coverage[label],
                _RESTORE_CRYPTO_PROBE_COVERAGE_VALUE_FIELDS,
                context,
            )
            rows = item["rows"]
            verified = item["key_versions_verified"]
            if (
                type(rows) is not int
                or rows < 0
                or type(verified) is not int
                or verified < 0
                or (rows == 0) != (verified == 0)
                or verified > rows
            ):
                raise ReleaseManagerError("restore report crypto receipt is invalid")
            encrypted_rows += rows
            samples += verified
            if label == "sms_message.phone_enc":
                sms_message_rows = rows
        if (
            counts["audit_context_keys"] != 4
            or counts["encrypted_columns"] != len(_RESTORE_CRYPTO_PROBE_COVERAGE_FIELDS)
            or counts["key_version_columns"] < 1
            or counts["encrypted_rows"] != encrypted_rows
            or counts["ciphertext_samples_verified"] != samples
            or counts["sms_message_rows"] != sms_message_rows
            or (
                status == "performed"
                and (
                    counts["encrypted_rows"] < 1
                    or counts["ciphertext_samples_verified"] < 1
                    or counts["referenced_key_versions"] < 1
                )
            )
            or (
                status == "not_applicable_empty"
                and (counts["encrypted_rows"] != 0 or counts["ciphertext_samples_verified"] != 0)
            )
        ):
            raise ReleaseManagerError("restore report crypto receipt is invalid")
        return cast(str, status)

    def _validate_backup_evidence(
        self,
        manifest: ReleaseManifest,
        artifacts: Path,
    ) -> None:
        binding = manifest.evidence["backup_restore_change"]
        if binding is None:
            return
        if not isinstance(binding, Mapping):
            raise ReleaseManagerError("backup evidence mapping is invalid")
        if manifest.schema_version == 2:
            record_name, record_sha256, record_size = _bound_evidence_metadata(
                binding.get("record"),
                "backup change record",
            )
            report_name, report_sha256, report_size = _bound_evidence_metadata(
                binding.get("restore_report"),
                "backup restore report",
            )
            change_path = artifacts / record_name
            report_path = artifacts / report_name
            change_payload = _read_bound_json(
                change_path,
                record_sha256,
                "backup change record",
                expected_size=record_size,
            )
            report_payload = _read_bound_json(
                report_path,
                report_sha256,
                "restore report",
                expected_size=report_size,
            )
        else:
            change_path = artifacts / cast(str, binding["record"])
            report_path = artifacts / cast(str, binding["restore_report"])
            change_payload = _read_json(change_path, "backup change record")
            report_payload = _read_json(report_path, "restore report")
        change = _exact_object(
            change_payload,
            _CHANGE_FIELDS,
            "backup change record",
        )
        approval = _exact_object(change["approval"], _APPROVAL_FIELDS, "backup approval")
        restore_binding = _exact_object(
            change["restore"],
            _RESTORE_BINDING_FIELDS,
            "backup restore binding",
        )
        if (
            change["schema_version"] != 1
            or change["record_type"] != "postgres_backup_restore_change"
            or change["release_id"] != manifest.release_id
            or change["target_commit"] != manifest.commit
            or change["target_postgres_image_id"] != manifest.images["postgres"].image_id
            or approval["status"] != "approved"
        ):
            raise ReleaseManagerError("backup change record is not approved and bound")
        _safe_id(change["change_id"], "change id")
        _safe_id(approval["approved_by"], "approver")
        _safe_id(restore_binding["snapshot_id"], "snapshot id")
        report_hash = restore_binding["report_sha256"]
        if type(report_hash) is not str or _REPORT_HASH_RE.fullmatch(report_hash) is None:
            raise ReleaseManagerError("restore report binding is invalid")
        if not hmac.compare_digest(_hash_file(report_path), report_hash):
            raise ReleaseManagerError("restore report does not match its change record")
        report = _exact_object(
            report_payload,
            _RESTORE_REPORT_FIELDS,
            "restore report",
        )
        checks = _exact_object(report["checks"], _RESTORE_CHECK_FIELDS, "restore checks")
        counts = _exact_object(report["table_counts"], _TABLE_COUNT_FIELDS, "table counts")
        crypto_receipts = _exact_object(
            report["crypto_probe_receipts"],
            frozenset({"pre_migration", "post_migration"}),
            "restore crypto probe receipts",
        )
        pre_crypto_status = self._validate_restore_crypto_probe_receipt(
            crypto_receipts["pre_migration"],
            "pre-migration restore crypto probe receipt",
        )
        post_crypto_status = self._validate_restore_crypto_probe_receipt(
            crypto_receipts["post_migration"],
            "post-migration restore crypto probe receipt",
        )
        if any(
            cast(dict[str, object], cast(dict[str, object], crypto_receipts[name])["counts"])[
                "sms_message_rows"
            ]
            != counts["sms_message"]
            for name in ("pre_migration", "post_migration")
        ):
            raise ReleaseManagerError("restore report crypto receipt is not bound")
        if (
            report["schema_version"] != 2
            or report["status"] != "success"
            or report["metric_scope"] != "database_restore"
            or report["business_rto_evidence"] is not False
            or report["within_restore_budget"] is not True
            or type(report["database"]) is not str
            or _DRILL_DATABASE_RE.fullmatch(report["database"]) is None
            or report["git_commit"] != manifest.commit
            or report["snapshot_id"] != restore_binding["snapshot_id"]
            or type(report["recovery_crypto_generation_id"]) is not str
            or _SAFE_ID_RE.fullmatch(report["recovery_crypto_generation_id"]) is None
            or type(report["backup_passphrase_generation_id"]) is not str
            or _SAFE_ID_RE.fullmatch(report["backup_passphrase_generation_id"]) is None
            or checks["role_flags"] != "7|true"
            or checks["audit_privileges"] != "true"
            or checks["crypto_generation_binding"] != "matched_host_generation_ids"
            or checks["alembic_version"] != manifest.migration_target
            or checks["pre_migration_crypto_validation"] != pre_crypto_status
            or checks["post_migration_crypto_validation"] != post_crypto_status
            or checks["historical_ciphertext_validation"] != pre_crypto_status
            or any(
                type(counts[name]) is not int or counts[name] < 0 for name in _TABLE_COUNT_FIELDS
            )
        ):
            raise ReleaseManagerError("restore report does not satisfy the release contract")
        for duration_field in ("restore_seconds", "restore_budget_seconds"):
            duration = report[duration_field]
            if type(duration) not in {int, float} or duration < 0:
                raise ReleaseManagerError("restore report durations are invalid")
        started = _parse_utc(report["started_at"], "restore started_at")
        finished = _parse_utc(report["finished_at"], "restore finished_at")
        approved = _parse_utc(approval["approved_at"], "approval approved_at")
        if not started <= finished <= approved:
            raise ReleaseManagerError("restore and approval timestamps are out of order")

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

    def _write_snapshot(
        self,
        store: ReleaseStore,
        *,
        current_commit: str,
        current_refs: Mapping[str, str],
        container_ids: Mapping[str, str],
        image_ids: Mapping[str, str],
        migration_head: str,
        manifest: ReleaseManifest,
        service_container_ids: Mapping[str, str],
        target_image_ids: Mapping[str, str],
    ) -> None:
        payload = {
            "current_commit": current_commit,
            "current_refs": dict(current_refs),
            "container_ids": dict(container_ids),
            "image_ids": dict(image_ids),
            "migration_head": migration_head,
            "service_container_ids": dict(service_container_ids),
            "target_commit": manifest.commit,
            "target_image_ids": dict(target_image_ids),
        }
        rendered = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode()
        ReleaseStore._atomic_write(store.release_dir / "current-snapshot.json", rendered)

    def prepare(self, manifest_path: Path) -> None:
        """验证并持久化发布；任一失败都不修改 env 或运行容器。"""

        self._assert_bootstrap_mutation_allowed()
        manifest, manifest_bytes, staging_files = _validate_staging_bundle(
            manifest_path,
            self._staging_uid(),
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
                    expected_uid=os.geteuid(),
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
        candidate, manifest_bytes, staging_files = _validate_staging_bundle(
            manifest_path,
            self._staging_uid(),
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
