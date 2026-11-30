"""发布包 staging 原语、离线签名信任链、Git/迁移图与环境引用核验 Mixin。"""

from __future__ import annotations

import ast
import hashlib
import hmac
import os
import re
import stat
import uuid
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import cast

from offline_image_archive import (
    OfflineImageArchive,
    OfflineImageArchiveError,
    OfflineImageIndex,
    load_offline_image_index_bytes,
    validate_offline_image_archive,
)
from release_manager_contracts import (
    _DIRECTORY,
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
    _REPO_DIGEST_RE,
    _SAFE_DEVELOPMENT_REF_RE,
    _SAFE_ID_RE,
    ReleaseManagerError,
    _bound_evidence_metadata,
    _hash_file,
    _read_safe_bytes,
    _runtime_attr,
    _validate_staging_directory,
)
from release_manager_topology import _ReleaseTopologyMixin
from release_manifest import (
    OFFLINE_IMAGE_SOURCE,
    ReleaseManifest,
    ReleaseManifestError,
    load_manifest_bytes,
    validate_changed_images,
)
from release_store import ReleaseStore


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
            maximum=int(_runtime_attr("_MAX_JSON_BYTES", _MAX_JSON_BYTES)),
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


class _ReleaseBundleTrustMixin(_ReleaseTopologyMixin):
    """封装发布包原子复制、离线签名与镜像归档信任链、Git 及迁移有向图检查。"""

    def _copy_bundle(
        self,
        store: ReleaseStore,
        manifest_path: Path,
        files: Sequence[Path],
        manifest: ReleaseManifest,
    ) -> None:
        artifacts = store.release_dir / "artifacts"
        max_json_bytes = int(_runtime_attr("_MAX_JSON_BYTES", _MAX_JSON_BYTES))
        expected_sizes = {
            spec.archive_file: spec.archive_size
            for spec in manifest.images.values()
            if spec.archive_file is not None and spec.archive_size is not None
        }
        maximum_sizes = {
            cast(str, manifest.evidence["release_gate"]): max_json_bytes,
        }
        if manifest.signing is not None:
            expected_sizes[manifest.signing["file"]] = 64
        offline_index = manifest.evidence.get("offline_image_index")
        if offline_index is not None:
            if not isinstance(offline_index, Mapping):
                raise ReleaseManagerError("offline image index binding is invalid")
            maximum_sizes[cast(str, offline_index["file"])] = max_json_bytes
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
                maximum_sizes[cast(str, data_name)] = max_json_bytes
            backup_binding = manifest.evidence["backup_restore_change"]
            if backup_binding is not None:
                if not isinstance(backup_binding, Mapping):
                    raise ReleaseManagerError("backup evidence mapping is invalid")
                for filename in backup_binding.values():
                    maximum_sizes[cast(str, filename)] = max_json_bytes
        copy_fn = _runtime_attr("_copy_atomic", _copy_atomic)
        for source in files:
            if source == manifest_path:
                continue
            copy_fn(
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
        copy_fn = _runtime_attr("_copy_atomic", _copy_atomic)
        copy_fn(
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
        signing_key_id_path = cast(
            Path,
            _runtime_attr("_OFFLINE_SIGNING_KEY_ID", _OFFLINE_SIGNING_KEY_ID),
        )
        signing_public_key_path = cast(
            Path,
            _runtime_attr("_OFFLINE_SIGNING_PUBLIC_KEY", _OFFLINE_SIGNING_PUBLIC_KEY),
        )
        openssl_bin = str(_runtime_attr("_OPENSSL", _OPENSSL))
        max_json_bytes = int(_runtime_attr("_MAX_JSON_BYTES", _MAX_JSON_BYTES))
        read_trust = _runtime_attr("_read_offline_trust_bytes", _read_offline_trust_bytes)
        key_id_payload = cast(bytes, read_trust(signing_key_id_path, maximum=256))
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
        read_trust(signing_public_key_path, maximum=max_json_bytes)
        _read_safe_bytes(
            manifest_path,
            expected_uid=expected_uid,
            expected_mode=0o600,
            maximum=max_json_bytes,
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

    def _validate_offline_image_index(
        self,
        manifest: ReleaseManifest,
        artifacts: Path,
    ) -> OfflineImageIndex:
        os_mod = _runtime_attr("os", os)
        binding = manifest.evidence.get("offline_image_index")
        if not isinstance(binding, Mapping):
            raise ReleaseManagerError("offline image index binding is unavailable")
        index_path = artifacts / binding["file"]
        raw = _read_safe_bytes(
            index_path,
            expected_uid=int(os_mod.geteuid()),
            expected_mode=0o600,
            maximum=int(_runtime_attr("_MAX_JSON_BYTES", _MAX_JSON_BYTES)),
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
            str(_runtime_attr("_OFFLINE_IMAGE_INSPECT_FORMAT", _OFFLINE_IMAGE_INSPECT_FORMAT)),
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

        max_json_bytes = int(_runtime_attr("_MAX_JSON_BYTES", _MAX_JSON_BYTES))
        parents: dict[str, str | None] = {}
        for path in paths:
            try:
                module = ast.parse(
                    _read_safe_bytes(path, maximum=max_json_bytes),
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
