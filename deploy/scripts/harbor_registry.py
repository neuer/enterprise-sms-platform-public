"""内网 OCI 清单读写。只读一个定长 JSON 层，不解包任何仓库提供的路径。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from release_contract import DIGEST, ReleaseError, parse_manifest, unique_keys

ARTIFACT = "application/vnd.sms-platform.release.v2+json"
MEDIA = "application/vnd.oci.image.manifest.v1+json"
LIMIT = 65536


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _oras(*args: str, cwd: Path | None = None, lookup: bool = False) -> bytes | None:
    """使用预配置的凭据助手和 CA，禁止记录客户端输出或忽略 TLS 错误。"""
    try:
        result = subprocess.run(
            ["oras", *args],
            cwd=cwd,
            capture_output=True,
            timeout=90,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReleaseError("OCI client unavailable or timed out") from exc
    if result.returncode != 0:
        tag = args[-1]
        # ORAS 1.3 的本地 OCI 和 Registry 404 两种格式，其他错误一律停止。
        absent = (f'failed to find "{tag}": not found', f'failed to find "{tag}": {tag}: not found')
        if lookup and result.stderr.strip().endswith(tuple(s.encode() for s in absent)):
            return None
        raise ReleaseError("registry lookup or transfer failed")
    return result.stdout


def resolve(tag: str) -> str | None:
    """仅明确的仓库 not found 响应允许新推送。"""
    raw = _oras("manifest", "fetch", "--descriptor", tag, lookup=True)
    if raw is None:
        return None
    digest = json.loads(raw, object_pairs_hook=unique_keys)["digest"]
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ReleaseError("invalid registry descriptor")
    return digest


def verify_pair(project: str, digest: str, descriptor: bytes, data: bytes) -> dict[str, Any]:
    """将获批 OCI 摘要、单层描述、原始清单字节和四个镜像关联起来。"""
    if len(descriptor) > LIMIT or sha(descriptor) != digest:
        raise ReleaseError("OCI digest mismatch")
    doc = json.loads(descriptor, object_pairs_hook=unique_keys)
    if (
        not isinstance(doc, dict)
        or doc.get("schemaVersion") != 2
        or doc.get("mediaType") != MEDIA
        or doc.get("artifactType") != ARTIFACT
        or not isinstance(doc.get("layers"), list)
        or len(doc["layers"]) != 1
    ):
        raise ReleaseError("unexpected OCI release format")
    layer = doc["layers"][0]
    if (
        not isinstance(layer, dict)
        or layer.get("mediaType") != "application/json"
        or layer.get("size") != len(data)
        or not 0 < len(data) <= LIMIT
        or layer.get("digest") != sha(data)
    ):
        raise ReleaseError("invalid OCI release layer")
    manifest = parse_manifest(data, expected=sha(data)[7:], project=project)
    return {**manifest, "digest": digest}


def fetch(project: str, digest: str) -> tuple[bytes, bytes]:
    """直接按摘要读取，不使用标签或可执行的文件名。"""
    if not DIGEST.fullmatch(digest):
        raise ReleaseError("expected OCI digest")
    repo = project + "/release@"
    header = _oras("manifest", "fetch", "--output", "-", repo + digest) or b""
    if len(header) > LIMIT or sha(header) != digest:
        raise ReleaseError("untrusted OCI descriptor")
    layers = json.loads(header, object_pairs_hook=unique_keys)["layers"]
    if not isinstance(layers, list) or len(layers) != 1:
        raise ReleaseError("expected one OCI layer")
    blob = layers[0]["digest"]
    if not DIGEST.fullmatch(blob) or not 0 < layers[0]["size"] <= LIMIT:
        raise ReleaseError("invalid OCI blob descriptor")
    data = _oras("blob", "fetch", "--output", "-", repo + blob) or b""
    verify_pair(project, digest, header, data)
    return header, data


def publish_manifest(project: str, release_id: str, data: bytes, created: str) -> str:
    """最后发布清单。重试必须回读到同一份清单，不允许覆盖已有版本。"""
    tag = f"{project}/release:{release_id}"
    digest = resolve(tag)
    if digest is None:
        with tempfile.TemporaryDirectory(prefix="sms-manifest-") as tmp:
            path = Path(tmp) / "manifest.json"
            path.write_bytes(data)
            os.chmod(path, 0o600)
            _oras(
                "push",
                "--artifact-type",
                ARTIFACT,
                "--annotation",
                "org.opencontainers.image.created=" + created,
                "--export-manifest",
                "descriptor.json",
                tag,
                "manifest.json:application/json",
                cwd=path.parent,
            )
            digest = sha((path.parent / "descriptor.json").read_bytes())
            if resolve(tag) != digest:
                raise ReleaseError("release tag did not resolve to published digest")
    if fetch(project, digest)[1] != data:
        raise ReleaseError("release tag already binds a different manifest")
    return digest
