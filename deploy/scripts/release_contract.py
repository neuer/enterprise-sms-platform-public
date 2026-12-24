"""内网提升机和宿主共用的发布清单、Harbor 项目与镜像身份契约。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

ROLES = ("api", "web", "postgres", "redis")
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
HASH = re.compile(r"[a-f0-9]{64}")
REVISION = re.compile(r"[0-9]{4}_[a-z0-9_]+")
RELEASE_ID_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9._-]{0,62}[A-Za-z0-9])?")
HEX40_RE = re.compile(r"[0-9a-f]{40}")
PROJECT = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*"
    r"(?::[1-9][0-9]{0,4})?/[a-z0-9]+(?:[._-][a-z0-9]+)*"
)


class ReleaseError(RuntimeError):
    """发布制品、运行身份或状态不满足发布要求。"""


def private_file(path: Path) -> bytes:
    """在同一文件描述符上检查所有者、权限并读取小型交接文件。"""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        with os.fdopen(os.open(path, flags), "rb") as stream:
            meta = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(meta.st_mode)
                or meta.st_uid != os.geteuid()
                or stat.S_IMODE(meta.st_mode) != 0o600
                or meta.st_nlink != 1
            ):
                raise ReleaseError("release input must be a private regular file (0600)")
            data = stream.read(65537)
            if len(data) > 65536:
                raise ReleaseError("release input exceeds size limit")
            return data
    except OSError as exc:
        raise ReleaseError("private release input missing or unsafe") from exc


def harbor_project(path: Path) -> str:
    """项目由本机独立指定，禁止从候选清单选择拉取目的地。"""
    value = private_file(path).decode("ascii").removesuffix("\n")
    if not PROJECT.fullmatch(value):
        raise ReleaseError("expected a single Harbor host/project without credentials or scheme")
    return value


def data_revisions(root: Path) -> dict[str, str]:
    """按实际构建输入标记数据镜像，纯应用提交不改变其来源标签。"""
    result = {}
    for role in ("postgres", "redis"):
        paths = [
            f"deploy/{role}.Dockerfile",
            "deploy/install-retained-apk.sh",
            f"deploy/vendor-apk/{role}/x86_64/SHA256SUMS",
        ]
        if role == "redis":
            paths.extend(
                [
                    "deploy/redis-domain-entrypoint.sh",
                    "deploy/redis-domain-healthcheck.sh",
                    "deploy/redis-acl-apply.sh",
                ]
            )
        result[role] = "sha256:" + _file_set(root, paths)
    return result


def control_digest(root: Path) -> str:
    """只绑定宿主实际使用的控制文件，日常更新无需覆盖现役 checkout。"""
    files = [
        "deploy/sms-compose",
        "deploy/provision-db-roles.sh",
        "deploy/initdb/01-create-app-role.sh",
        "scripts/verify_web_transport.py",
    ]
    for pattern in ("deploy/docker-compose*.yml", "deploy/scripts/*.py", "deploy/systemd/**/*"):
        files.extend(p.relative_to(root).as_posix() for p in root.glob(pattern) if p.is_file())
    return _file_set(root, files)


def _file_set(root: Path, files: list[str]) -> str:
    digest = hashlib.sha256()
    for name in sorted(files):
        path = root / name
        if path.is_symlink() or not path.is_file():
            raise ReleaseError("unsafe or missing host control file")
        digest.update(name.encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ReleaseError("duplicate JSON key")
    return result


def parse_manifest(raw: bytes, *, expected: str, project: str) -> dict[str, Any]:
    """校验原始清单摘要、四个项目路径及各自绑定的 Trivy 镜像 ID。"""
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ReleaseError("manifest SHA-256 mismatch")
    doc = json.loads(raw, object_pairs_hook=unique_keys)
    fields = {
        "schema_version",
        "release_id",
        "git_sha",
        "app_version",
        "schema_revision",
        "migration_revisions",
        "built_at",
        "control_sha256",
        "gate_sha256",
        "data_gate_sha256",
        "images",
        "workflow_run_id",
        "workflow_run_attempt",
        "data_revisions",
    }
    if (
        not isinstance(doc, dict)
        or set(doc) != fields
        or type(doc["schema_version"]) is not int
        or doc["schema_version"] != 2
    ):
        raise ReleaseError("production requires a Harbor v2 manifest")
    for key, pattern in (
        ("release_id", RELEASE_ID_RE),
        ("git_sha", HEX40_RE),
        ("app_version", re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")),
        ("schema_revision", REVISION),
        ("control_sha256", HASH),
        ("gate_sha256", HASH),
        ("data_gate_sha256", HASH),
    ):
        if not isinstance(doc[key], str) or not pattern.fullmatch(doc[key]):
            raise ReleaseError(f"invalid manifest {key}")
    for key in ("workflow_run_id", "workflow_run_attempt"):
        if type(doc[key]) is not int or doc[key] < 1:
            raise ReleaseError("invalid workflow identity")
    identity = (
        f"v{doc['app_version']}-{doc['git_sha'][:12]}-"
        f"{doc['workflow_run_id']}-{doc['workflow_run_attempt']}"
    )
    data = doc["data_revisions"]
    if (
        not isinstance(data, dict)
        or set(data) != {"postgres", "redis"}
        or not all(isinstance(v, str) and DIGEST.fullmatch(v) for v in data.values())
    ):
        raise ReleaseError("invalid data image sources")
    if (
        doc["release_id"] != identity
        or not isinstance(doc["built_at"], str)
        or datetime.fromisoformat(doc["built_at"]).tzinfo is None
    ):
        raise ReleaseError("invalid release ID or build time")
    revisions = doc["migration_revisions"]
    if (
        not isinstance(revisions, list)
        or not all(isinstance(r, str) and REVISION.fullmatch(r) for r in revisions)
        or doc["schema_revision"] not in revisions
        or len(revisions) != len(set(revisions))
    ):
        raise ReleaseError("manifest migration graph is invalid")
    images = doc["images"]
    if not isinstance(images, dict) or set(images) != set(ROLES):
        raise ReleaseError("manifest requires exactly four images")
    for role, entry in images.items():
        if (
            not isinstance(entry, dict)
            or set(entry) != {"ref", "image_id"}
            or not isinstance(entry["ref"], str)
            or not entry["ref"].startswith(f"{project}/{role}@")
            or not DIGEST.fullmatch(entry["ref"].partition("@")[2])
            or not isinstance(entry["image_id"], str)
            or not DIGEST.fullmatch(entry["image_id"])
        ):
            raise ReleaseError(f"invalid Harbor ref or image ID for {role}")
    return {
        **doc,
        "manifest_sha256": expected,
        "images": {role: entry["ref"] for role, entry in images.items()},
        "image_ids": {role: entry["image_id"] for role, entry in images.items()},
    }


def check_image(
    info: Mapping[str, Any], *, role: str, ref: str, image_id: str, source: Mapping[str, Any]
) -> None:
    """同时核对远端摘要、本地配置摘要、服务器架构和构建标签。"""
    labels = (info.get("Config") or {}).get("Labels") or {}
    if not isinstance(info.get("RepoDigests"), list):
        raise ReleaseError("missing image repository digests")
    if (
        info.get("Id") != image_id
        or ref not in (info.get("RepoDigests") or [])
        or (info.get("Os"), info.get("Architecture")) != ("linux", "amd64")
        or labels.get("org.opencontainers.image.revision")
        != source["data_revisions"].get(role, source["git_sha"])
        or labels.get("org.opencontainers.image.version") != source["app_version"]
        or labels.get("com.sms-platform.schema-revision") != source["schema_revision"]
    ):
        raise ReleaseError("Harbor image identity mismatch")

ROLLING = "compatible_rolling"
PRE_NOTIFY = "0003_retire_import_test_market"
NOTIFY = "0004_qingluan_v2_foundation"


def require_rolling_pair(
    previous: Mapping[str, Any] | None,
    candidate: Mapping[str, Any],
    approval: Mapping[str, Any],
) -> None:
    """先验清单、数据库与独立 W/R 窗口。绝不隐式升级数据镜像。"""
    if previous is None or approval.get("rollback_compatible") is not True:
        raise ReleaseError("confirmed rollback compatibility required")
    revision = previous["schema_revision"]
    if (
        revision not in {PRE_NOTIFY, NOTIFY}
        or revision not in candidate["migration_revisions"]
        or candidate["schema_revision"] not in candidate["migration_revisions"]
        or (candidate["schema_revision"] != revision
            and (revision, candidate["schema_revision"]) != (PRE_NOTIFY, NOTIFY))
        or any(
            previous["images"][role] != candidate["images"][role]
            for role in ("redis", "postgres", "web")
        )
        or previous["images"]["api"] == candidate["images"]["api"]
    ):
        raise ReleaseError("rolling requires compatible API and completed W/R windows")
