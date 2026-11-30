"""production manifest 生成器的私有文件读取、离线归档索引闭包与临时物化辅助。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for _entry_dir in (str(Path(__file__).resolve().parent), str(ROOT / "deploy" / "scripts")):
    if _entry_dir not in sys.path:
        sys.path.insert(0, _entry_dir)

from offline_image_archive import (  # noqa: E402
    EvidenceArtifact,
    OfflineImageArchiveError,
    OfflineImageIndex,
    load_offline_image_index_bytes,
)

_IMAGES = ("api", "web", "postgres", "redis")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}")
_DIGEST_REF_RE = re.compile(r"[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}")
_REPORT_FIELDS = {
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
_IMAGE_FIELDS = {
    "ref",
    "image_id",
    "repo_digests",
    "scan_report_sha256",
    "scan_passed",
}
_SOURCE_FIELDS = {
    "app_version",
    "git_sha",
    "schema_revision",
    "openapi_sha256",
    "workflow_repository",
    "workflow_run_id",
    "workflow_run_attempt",
    "sbom_sha256",
}
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_SCHEMA_RE = re.compile(r"[0-9]{4}_[a-z0-9_]+")
_REPOSITORY_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_MAX_EVIDENCE_BYTES = 16 * 1024 * 1024
_MAX_SCAN_OR_SBOM_BYTES = 64 * 1024 * 1024
_MAX_ARCHIVE_BYTES = 8 * 1024 * 1024 * 1024
_SIGNING_KEY_ID_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,126}[A-Za-z0-9])?")
_OPENSSL = "openssl"
_GH = "gh"


class ManifestCreationError(ValueError):
    """最终证据不足以自动生成安全的生产发布清单。"""


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ManifestCreationError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _metadata_identity(metadata: os.stat_result) -> tuple[int, ...]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_mode,
        metadata.st_uid,
        metadata.st_nlink,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _read_private_bytes_with_hash(
    path: Path,
    context: str,
    *,
    maximum_size: int = _MAX_EVIDENCE_BYTES,
) -> tuple[bytes, str, int]:
    if not path.is_absolute():
        raise ManifestCreationError(f"{context} must use an absolute path")
    descriptor = -1
    try:
        before_path = path.lstat()
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        before = os.fstat(descriptor)
        if (
            _metadata_identity(before_path) != _metadata_identity(before)
            or not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.geteuid()
            or before.st_nlink != 1
            or stat.S_IMODE(before.st_mode) not in {0o600, 0o644}
            or not 1 <= before.st_size <= maximum_size
        ):
            raise ManifestCreationError(f"{context} is not an owned single-link regular file")
        chunks: list[bytes] = []
        size = 0
        digest = hashlib.sha256()
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > maximum_size:
                raise ManifestCreationError(f"{context} is too large")
            chunks.append(chunk)
            digest.update(chunk)
        after = os.fstat(descriptor)
        after_path = path.lstat()
        if (
            size != before.st_size
            or _metadata_identity(before) != _metadata_identity(after)
            or _metadata_identity(before) != _metadata_identity(after_path)
        ):
            raise ManifestCreationError(f"{context} changed while reading")
        return b"".join(chunks), digest.hexdigest(), size
    except ManifestCreationError:
        raise
    except OSError as exc:
        raise ManifestCreationError(f"{context} is unavailable") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _read_private_json_with_hash_and_size(
    path: Path,
    context: str,
) -> tuple[dict[str, Any], str, int]:
    payload, digest, size = _read_private_bytes_with_hash(path, context)
    try:
        value = json.loads(
            payload,
            object_pairs_hook=_reject_duplicates,
        )
    except ManifestCreationError:
        raise
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ManifestCreationError(f"{context} is unavailable") from exc
    if type(value) is not dict:
        raise ManifestCreationError(f"{context} is invalid")
    return value, digest, size


def _read_private_json_with_hash(
    path: Path,
    context: str,
) -> tuple[dict[str, Any], str]:
    value, digest, _ = _read_private_json_with_hash_and_size(path, context)
    return value, digest


def _read_private_json(path: Path, context: str) -> dict[str, Any]:
    return _read_private_json_with_hash(path, context)[0]


def _evidence_name(path: Path | None, parent: Path, context: str) -> str | None:
    if path is None:
        return None
    _read_private_json(path, context)
    if path.parent != parent or path.name == "manifest.json":
        raise ManifestCreationError(f"{context} must be a sibling evidence file")
    return path.name


def _bound_evidence(
    path: Path | None,
    context: str,
) -> tuple[dict[str, object] | None, tuple[Path, str, int] | None]:
    if path is None:
        return None, None
    _, digest, size = _read_private_json_with_hash_and_size(path, context)
    binding: dict[str, object] = {
        "file": path.name,
        "sha256": digest,
        "size": size,
    }
    return binding, (path, digest, size)


def _validate_index_artifact(
    root: Path,
    artifact: EvidenceArtifact,
    context: str,
    *,
    maximum_size: int = _MAX_EVIDENCE_BYTES,
) -> None:
    _, digest, size = _read_private_bytes_with_hash(
        root / artifact.file,
        context,
        maximum_size=maximum_size,
    )
    if digest != artifact.sha256 or size != artifact.size:
        raise ManifestCreationError(f"{context} does not match offline image index")


def _validate_offline_index_closure(
    *,
    offline_index_path: Path,
    offline_archive_dir: Path,
    release_report: Path,
    report: dict[str, Any],
    report_sha256: str,
    report_size: int,
    source: dict[str, Any],
) -> tuple[OfflineImageIndex, str]:
    if (
        not offline_index_path.is_absolute()
        or offline_index_path.name != "offline-image-index.json"
        or not offline_archive_dir.is_absolute()
        or offline_archive_dir != offline_index_path.parent / "images"
        or release_report != offline_index_path.parent / "release-gate.json"
    ):
        raise ManifestCreationError("offline evidence paths do not match the fixed layout")
    index_payload, index_sha256, _ = _read_private_bytes_with_hash(
        offline_index_path,
        "offline image index",
    )
    try:
        index = load_offline_image_index_bytes(index_payload)
    except OfflineImageArchiveError as exc:
        raise ManifestCreationError("offline image index is invalid") from exc
    if (
        index.candidate_commit != report["candidate_commit"]
        or index.release_gate.sha256 != report_sha256
        or index.release_gate.size != report_size
    ):
        raise ManifestCreationError("offline image index is not bound to the release gate")

    source_root = offline_index_path.parent
    if index.reproducibility is not None:
        _validate_index_artifact(
            source_root,
            index.reproducibility,
            "reproducibility evidence",
        )
    report_images = report["images"]
    source_sboms = source["sbom_sha256"]
    for name in _IMAGES:
        index_image = index.images[name]
        report_image = report_images[name]
        if (
            index_image.image_id != report_image["image_id"]
            or index_image.scan.sha256 != report_image["scan_report_sha256"]
            or index_image.sbom_candidate.sha256 != source_sboms[name]
        ):
            raise ManifestCreationError(
                f"offline image index image {name} is not bound to release evidence"
            )
        _validate_index_artifact(
            source_root,
            index_image.scan,
            f"Trivy scan for {name}",
            maximum_size=_MAX_SCAN_OR_SBOM_BYTES,
        )
        _validate_index_artifact(
            source_root,
            index_image.sbom_candidate,
            f"candidate SBOM for {name}",
            maximum_size=_MAX_SCAN_OR_SBOM_BYTES,
        )
        if index_image.sbom_rebuild is not None:
            _validate_index_artifact(
                source_root,
                index_image.sbom_rebuild,
                f"rebuild SBOM for {name}",
                maximum_size=_MAX_SCAN_OR_SBOM_BYTES,
            )
    return index, index_sha256


def _stage_private_copy(
    source: Path,
    destination: Path,
    *,
    expected_sha256: str,
    expected_size: int,
    context: str,
) -> Path | None:
    if source == destination:
        _, observed_hash, size = _read_private_bytes_with_hash(
            source,
            context,
            maximum_size=_MAX_ARCHIVE_BYTES,
        )
        if observed_hash != expected_sha256 or size != expected_size:
            raise ManifestCreationError(f"{context} changed before materialization")
        return None

    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    source_descriptor = -1
    destination_descriptor = -1
    try:
        before_path = source.lstat()
        source_descriptor = os.open(
            source,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
        )
        before = os.fstat(source_descriptor)
        if (
            _metadata_identity(before_path) != _metadata_identity(before)
            or not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.geteuid()
            or before.st_nlink != 1
            or stat.S_IMODE(before.st_mode) not in {0o600, 0o644}
            or before.st_size != expected_size
            or not 1 <= before.st_size <= _MAX_ARCHIVE_BYTES
        ):
            raise ManifestCreationError(f"{context} is unsafe during materialization")
        destination_descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        copy_digest = hashlib.sha256()
        copied = 0
        while block := os.read(source_descriptor, 1024 * 1024):
            copied += len(block)
            if copied > expected_size:
                raise ManifestCreationError(f"{context} changed during materialization")
            copy_digest.update(block)
            view = memoryview(block)
            while view:
                written = os.write(destination_descriptor, view)
                if written <= 0:
                    raise ManifestCreationError(f"{context} copy made no forward progress")
                view = view[written:]
        os.fsync(destination_descriptor)
        after = os.fstat(source_descriptor)
        after_path = source.lstat()
        if (
            copied != expected_size
            or copy_digest.hexdigest() != expected_sha256
            or _metadata_identity(before) != _metadata_identity(after)
            or _metadata_identity(before) != _metadata_identity(after_path)
        ):
            raise ManifestCreationError(f"{context} changed during materialization")
    except ManifestCreationError:
        temporary.unlink(missing_ok=True)
        raise
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise ManifestCreationError(f"{context} cannot be materialized") from exc
    finally:
        if source_descriptor >= 0:
            os.close(source_descriptor)
        if destination_descriptor >= 0:
            os.close(destination_descriptor)
    return temporary


def _write_private_temporary(destination: Path, payload: bytes) -> Path:
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return temporary


def _validate_signing_key(path: Path) -> tuple[int, ...]:
    if not path.is_absolute():
        raise ManifestCreationError("signing private key must use an absolute path")
    descriptor = -1
    try:
        before_path = path.lstat()
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        metadata = os.fstat(descriptor)
        if (
            _metadata_identity(before_path) != _metadata_identity(metadata)
            or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_nlink != 1
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or not 1 <= metadata.st_size <= 64 * 1024
        ):
            raise ManifestCreationError(
                "signing private key is not a private single-link regular file"
            )
        return _metadata_identity(metadata)
    except ManifestCreationError:
        raise
    except OSError as exc:
        raise ManifestCreationError("signing private key is unavailable") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
