"""生产 Redis 三域 TLS 公共元数据固化与普通密钥轮换防夹带契约校验。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sys
from pathlib import Path
from typing import Final

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from secret_primitives import (  # noqa: E402
    MAX_SECRET_BYTES,
    REDIS_TLS_SERVER_KEY_NAME,
    RuntimeSecretsError,
    read_pinned_regular_file,
    relative_current_target,
    require_runtime_root,
    runtime_lock,
    validate_canonical_source_inventory,
    validate_pkcs8_pem_private_key,
    validated_generation_path,
)

REDIS_UID: Final = 999
REDIS_GID: Final = 1000
REDIS_TLS_CA_PATH: Final = Path("/etc/sms-platform/redis-tls/ca.pem")
REDIS_TLS_CERTIFICATE_PATH: Final = Path("/etc/sms-platform/redis-tls/server.pem")
REDIS_TLS_PUBLIC_METADATA_NAME: Final = "redis-tls-public-metadata.json"
REDIS_TLS_PUBLIC_METADATA_SCHEMA_VERSION: Final = 1
MAX_REDIS_TLS_PUBLIC_BYTES: Final = 1024 * 1024
MAX_REDIS_TLS_METADATA_BYTES: Final = 4096
REDIS_TLS_FULL_STOP_ERROR: Final = (
    "Redis TLS tuple changed or generation metadata is unavailable; "
    "use the documented full-stop three-domain TLS rotation"
)
_SHA256_HEX_PATTERN: Final = re.compile(r"[0-9a-f]{64}\Z")


def validate_redis_tls_server_key(value: bytes) -> None:
    """校验生产 Redis TLS 私钥为无口令 PKCS#8 PEM。"""

    validate_pkcs8_pem_private_key(value)


def read_redis_tls_contract_file(
    path: Path,
    *,
    label: str,
    expected_mode: int,
    expected_owner: tuple[int, int],
    maximum_bytes: int,
) -> bytes:
    """以 no-follow FD 固定读取 Redis TLS 公共证书材料或 generation 元数据文件。"""

    return read_pinned_regular_file(
        path,
        label=label,
        expected_mode=expected_mode,
        expected_owner=expected_owner,
        maximum_bytes=maximum_bytes,
    )


def serialize_redis_tls_public_metadata(ca: bytes, certificate: bytes) -> bytes:
    """将 CA 与服务端证书 SHA-256 指纹序列化为规范化 ASCII JSON（绝不含私钥摘要）。"""

    value = {
        "schema_version": REDIS_TLS_PUBLIC_METADATA_SCHEMA_VERSION,
        "ca_sha256": hashlib.sha256(ca).hexdigest(),
        "server_certificate_sha256": hashlib.sha256(certificate).hexdigest(),
    }
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")
        + b"\n"
    )


def validate_redis_tls_public_metadata(value: bytes) -> bytes:
    """校验 generation 内固化的 Redis TLS 公共指纹元数据格式与规范化字节表示。"""

    try:
        decoded = json.loads(value.decode("ascii"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeSecretsError("Redis TLS generation metadata is invalid") from exc
    if (
        not isinstance(decoded, dict)
        or set(decoded) != {"schema_version", "ca_sha256", "server_certificate_sha256"}
        or decoded.get("schema_version") != REDIS_TLS_PUBLIC_METADATA_SCHEMA_VERSION
        or any(
            not isinstance(decoded.get(name), str)
            or _SHA256_HEX_PATTERN.fullmatch(decoded[name]) is None
            for name in ("ca_sha256", "server_certificate_sha256")
        )
    ):
        raise RuntimeSecretsError("Redis TLS generation metadata is invalid")
    canonical = (
        json.dumps(decoded, sort_keys=True, separators=(",", ":")).encode("ascii")
        + b"\n"
    )
    if not secrets.compare_digest(value, canonical):
        raise RuntimeSecretsError("Redis TLS generation metadata is invalid")
    return canonical


def build_redis_tls_public_metadata(
    *,
    ca_path: Path,
    certificate_path: Path,
    expected_owner: tuple[int, int],
) -> bytes:
    """从宿主受控路径读取 CA 与服务端证书并生成公共指纹元数据。"""

    ca = read_redis_tls_contract_file(
        ca_path,
        label="Redis TLS CA",
        expected_mode=0o644,
        expected_owner=expected_owner,
        maximum_bytes=MAX_REDIS_TLS_PUBLIC_BYTES,
    )
    certificate = read_redis_tls_contract_file(
        certificate_path,
        label="Redis TLS server certificate",
        expected_mode=0o644,
        expected_owner=expected_owner,
        maximum_bytes=MAX_REDIS_TLS_PUBLIC_BYTES,
    )
    return serialize_redis_tls_public_metadata(ca, certificate)


def verify_ordinary_redis_tls_rotation(
    *,
    source_dir: Path,
    runtime_root: Path,
    baseline_target: str,
    ca_path: Path = REDIS_TLS_CA_PATH,
    certificate_path: Path = REDIS_TLS_CERTIFICATE_PATH,
    expected_redis_owner: tuple[int, int] = (REDIS_UID, REDIS_GID),
    expected_metadata_owner: tuple[int, int] = (0, 0),
    require_root: bool = True,
) -> None:
    """确认普通 backend 轮换没有夹带 Redis TLS 三域 tuple 变化。"""

    if require_root and os.geteuid() != 0:
        raise RuntimeSecretsError("Redis TLS rotation verification requires root")
    if any(
        value < 0
        for owner in (expected_redis_owner, expected_metadata_owner)
        for value in owner
    ):
        raise RuntimeSecretsError(REDIS_TLS_FULL_STOP_ERROR)

    runtime_root = Path(runtime_root)
    require_runtime_root(runtime_root)
    with runtime_lock(runtime_root):
        try:
            current_target_value = relative_current_target(runtime_root)
            if current_target_value is None:
                raise RuntimeSecretsError("current generation is unavailable")
            baseline = validated_generation_path(runtime_root, baseline_target)
            current = validated_generation_path(runtime_root, current_target_value)

            source_dir = Path(source_dir)
            validate_canonical_source_inventory(
                source_dir,
                "production",
                production_owner=expected_metadata_owner,
            )
            source_key = read_pinned_regular_file(
                source_dir / REDIS_TLS_SERVER_KEY_NAME,
                label=f"secret {REDIS_TLS_SERVER_KEY_NAME}",
                expected_mode=0o600,
                expected_owner=expected_metadata_owner,
                maximum_bytes=MAX_SECRET_BYTES,
            )
            validate_redis_tls_server_key(source_key)
            host_metadata = build_redis_tls_public_metadata(
                ca_path=Path(ca_path),
                certificate_path=Path(certificate_path),
                expected_owner=expected_metadata_owner,
            )
            baseline_metadata = validate_redis_tls_public_metadata(
                read_redis_tls_contract_file(
                    baseline / REDIS_TLS_PUBLIC_METADATA_NAME,
                    label="baseline Redis TLS generation metadata",
                    expected_mode=0o400,
                    expected_owner=expected_metadata_owner,
                    maximum_bytes=MAX_REDIS_TLS_METADATA_BYTES,
                )
            )
            current_metadata = validate_redis_tls_public_metadata(
                read_redis_tls_contract_file(
                    current / REDIS_TLS_PUBLIC_METADATA_NAME,
                    label="current Redis TLS generation metadata",
                    expected_mode=0o400,
                    expected_owner=expected_metadata_owner,
                    maximum_bytes=MAX_REDIS_TLS_METADATA_BYTES,
                )
            )
            baseline_key = read_redis_tls_contract_file(
                baseline / "redis" / REDIS_TLS_SERVER_KEY_NAME,
                label="baseline Redis TLS runtime key",
                expected_mode=0o400,
                expected_owner=expected_redis_owner,
                maximum_bytes=MAX_SECRET_BYTES,
            )
            current_key = read_redis_tls_contract_file(
                current / "redis" / REDIS_TLS_SERVER_KEY_NAME,
                label="current Redis TLS runtime key",
                expected_mode=0o400,
                expected_owner=expected_redis_owner,
                maximum_bytes=MAX_SECRET_BYTES,
            )
        except RuntimeSecretsError as exc:
            raise RuntimeSecretsError(REDIS_TLS_FULL_STOP_ERROR) from exc

        if not (
            secrets.compare_digest(baseline_metadata, current_metadata)
            and secrets.compare_digest(current_metadata, host_metadata)
            and secrets.compare_digest(baseline_key, current_key)
            and secrets.compare_digest(current_key, source_key)
        ):
            raise RuntimeSecretsError(REDIS_TLS_FULL_STOP_ERROR)
