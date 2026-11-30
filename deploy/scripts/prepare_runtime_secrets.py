#!/usr/bin/env python3
"""为 Compose 生成按服务隔离的最小权限运行密钥副本。"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os as os
import secrets
import shutil as shutil
import stat
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import prepare_runtime_secrets_contracts as _contracts  # noqa: E402
from prepare_runtime_secrets_contracts import (  # noqa: E402
    BACKEND_SECRET_NAMES,
    BACKEND_UID,
    BROKER_ACL_NAME,
    BROKER_DERIVED_SECRET_NAMES,
    BROKER_ROLES,
    CANONICAL_SECRET_NAMES,
    CONDITIONAL_SECRET_NAMES,
    DATABASE_PASSWORD_NAMES,
    LEGACY_API_KEY_PEPPER_NAME,
    LEGACY_API_KEY_PEPPER_TOMBSTONE,
    MAX_REDIS_TLS_METADATA_BYTES,
    MAX_REDIS_TLS_PUBLIC_BYTES,
    MAX_SECRET_BYTES,
    MIGRATE_SECRET_NAMES,
    POSTGRES_SECRET_NAMES,
    POSTGRES_UID,
    REDIS_GID,
    REDIS_PASSWORD_NAMES,
    REDIS_SECRET_NAMES,
    REDIS_TLS_CA_PATH,
    REDIS_TLS_CERTIFICATE_PATH,
    REDIS_TLS_FULL_STOP_ERROR,
    REDIS_TLS_PUBLIC_METADATA_NAME,
    REDIS_TLS_PUBLIC_METADATA_SCHEMA_VERSION,
    REDIS_UID,
    VENDOR_REVOCATION_TOMBSTONE,
    VENDOR_SECRET_NAMES,
    RuntimeSecretsError,
    activate,
    cleanup,
    current_target,
    verify_only_current_generation,
    verify_vendor_revoked,
)

__all__ = [
    "BACKEND_SECRET_NAMES",
    "BACKEND_UID",
    "BROKER_ACL_NAME",
    "BROKER_DERIVED_SECRET_NAMES",
    "BROKER_ROLES",
    "CANONICAL_SECRET_NAMES",
    "CONDITIONAL_SECRET_NAMES",
    "DATABASE_PASSWORD_NAMES",
    "LEGACY_API_KEY_PEPPER_NAME",
    "LEGACY_API_KEY_PEPPER_TOMBSTONE",
    "MAX_REDIS_TLS_METADATA_BYTES",
    "MAX_REDIS_TLS_PUBLIC_BYTES",
    "MAX_SECRET_BYTES",
    "MIGRATE_SECRET_NAMES",
    "POSTGRES_SECRET_NAMES",
    "POSTGRES_UID",
    "REDIS_GID",
    "REDIS_PASSWORD_NAMES",
    "REDIS_SECRET_NAMES",
    "REDIS_TLS_CA_PATH",
    "REDIS_TLS_CERTIFICATE_PATH",
    "REDIS_TLS_FULL_STOP_ERROR",
    "REDIS_TLS_PUBLIC_METADATA_NAME",
    "REDIS_TLS_PUBLIC_METADATA_SCHEMA_VERSION",
    "REDIS_UID",
    "VENDOR_REVOCATION_TOMBSTONE",
    "VENDOR_SECRET_NAMES",
    "RuntimeSecretsError",
    "activate",
    "broker_runtime_material",
    "cleanup",
    "current_target",
    "main",
    "prepare",
    "revoke_vendor",
    "verify_only_current_generation",
    "verify_ordinary_redis_tls_rotation",
    "verify_vendor_revoked",
]

# 保留内部原语重导出，兼容 bootstrap_authority_secrets 与测试直接引用。
_DEV_ONLY_NAMES = _contracts._DEV_ONLY_NAMES
_GENERATION_NAME_PATTERN = _contracts._GENERATION_NAME_PATTERN
_PKCS8_PEM_BEGIN = _contracts._PKCS8_PEM_BEGIN
_PKCS8_PEM_END = _contracts._PKCS8_PEM_END
_SERVICE_PASSWORD_PATTERN = _contracts._SERVICE_PASSWORD_PATTERN
_SERVICE_SECRET_NAMES = _contracts._SERVICE_SECRET_NAMES
_build_parser = _contracts._build_parser
_decode_base64_key = _contracts._decode_base64_key
_ensure_directory = _contracts._ensure_directory
_ensure_runtime_root = _contracts._ensure_runtime_root
_fsync_directory = _contracts._fsync_directory
_lstat = _contracts._lstat
_mode = _contracts._mode
_read_redis_tls_contract_file = _contracts._read_redis_tls_contract_file
_read_runtime_copy = _contracts._read_runtime_copy
_relative_current_target = _contracts._relative_current_target
_remove_generation = _contracts._remove_generation
_require_runtime_root = _contracts._require_runtime_root
_rollback_current = _contracts._rollback_current
_runtime_lock = _contracts._runtime_lock
_validate_distinct_service_passwords = _contracts._validate_distinct_service_passwords
_validate_redis_tls_public_metadata = _contracts._validate_redis_tls_public_metadata
_validate_redis_tls_server_key = _contracts._validate_redis_tls_server_key
_validate_security_key_material = _contracts._validate_security_key_material
_validated_generation_path = _contracts._validated_generation_path
_verify_service_inventory = _contracts._verify_service_inventory
_write_all = _contracts._write_all
_write_copy = _contracts._write_copy
_x25519_public = _contracts._x25519_public


def _read_source_file(
    path: Path,
    logical_name: str,
    *,
    expected_owner: tuple[int, int] | None = None,
) -> bytes:
    metadata = _lstat(path, f"secret {logical_name}")
    if not stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise RuntimeSecretsError(f"secret {logical_name} must be a regular file")
    if _mode(metadata) != 0o600:
        raise RuntimeSecretsError(f"secret {logical_name} mode must be 0600")
    if expected_owner is not None and (
        metadata.st_uid,
        metadata.st_gid,
    ) != expected_owner:
        raise RuntimeSecretsError(
            f"secret {logical_name} owner must match the production contract"
        )

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise RuntimeSecretsError(f"secret {logical_name} cannot be opened safely") from exc
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise RuntimeSecretsError(f"secret {logical_name} must remain a regular file")
        if (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino):
            raise RuntimeSecretsError(f"secret {logical_name} changed during validation")
        if _mode(opened) != 0o600:
            raise RuntimeSecretsError(f"secret {logical_name} mode must remain 0600")
        if expected_owner is not None and (
            opened.st_uid,
            opened.st_gid,
        ) != expected_owner:
            raise RuntimeSecretsError(
                f"secret {logical_name} owner changed during validation"
            )

        value = bytearray()
        while len(value) <= MAX_SECRET_BYTES:
            chunk = os.read(descriptor, min(65536, MAX_SECRET_BYTES + 1 - len(value)))
            if not chunk:
                break
            value.extend(chunk)
        if not value:
            raise RuntimeSecretsError(f"secret {logical_name} violates non-empty policy")
        if len(value) > MAX_SECRET_BYTES:
            raise RuntimeSecretsError(f"secret {logical_name} violates bounded-size policy")
        return bytes(value)
    except OSError as exc:
        raise RuntimeSecretsError(f"secret {logical_name} could not be validated") from exc
    finally:
        os.close(descriptor)


def _validate_source_inventory(
    source_dir: Path,
    mode: str,
    *,
    production_owner: tuple[int, int] = (0, 0),
) -> None:
    metadata = _lstat(source_dir, "source directory")
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise RuntimeSecretsError("source directory must be a non-symlink directory")
    if _mode(metadata) != 0o700:
        raise RuntimeSecretsError("source directory mode must be 0700")
    if mode == "production" and (
        metadata.st_uid,
        metadata.st_gid,
    ) != production_owner:
        raise RuntimeSecretsError(
            "production source directory owner must be root:root"
        )

    try:
        names = {path.name for path in source_dir.iterdir()}
    except OSError as exc:
        raise RuntimeSecretsError("source directory inventory cannot be read") from exc
    allowed = CANONICAL_SECRET_NAMES | CONDITIONAL_SECRET_NAMES
    if mode != "production":
        allowed = allowed | _DEV_ONLY_NAMES
    if not CANONICAL_SECRET_NAMES.issubset(names) or not names.issubset(allowed):
        raise RuntimeSecretsError("source directory inventory violates policy")


def _apply_conditional_source_secrets(
    source_dir: Path,
    values: dict[str, bytes],
    *,
    expected_owner: tuple[int, int] | None,
) -> None:
    """条件性迁移 Secret：源目录有则校验复制，没有则写入 API 专用 tombstone。"""

    names = {path.name for path in source_dir.iterdir()}
    for name in sorted(CONDITIONAL_SECRET_NAMES):
        if name in names:
            values[name] = (
                _read_source_file(source_dir / name, name)
                if expected_owner is None
                else _read_source_file(
                    source_dir / name,
                    name,
                    expected_owner=expected_owner,
                )
            )
            continue
        values[name] = LEGACY_API_KEY_PEPPER_TOMBSTONE


def _validate_source(
    source_dir: Path,
    mode: str,
    *,
    production_owner: tuple[int, int] = (0, 0),
) -> dict[str, bytes]:
    _validate_source_inventory(
        source_dir,
        mode,
        production_owner=production_owner,
    )
    expected_owner = production_owner if mode == "production" else None
    values = {
        name: _read_source_file(
            source_dir / name,
            name,
            expected_owner=expected_owner,
        )
        for name in sorted(CANONICAL_SECRET_NAMES)
    }
    _apply_conditional_source_secrets(
        source_dir,
        values,
        expected_owner=expected_owner,
    )
    _validate_security_key_material(values)
    if mode == "production":
        _validate_distinct_service_passwords(values)
        _validate_redis_tls_server_key(values["redis_tls_server_key"])
    return values


def _serialize_redis_tls_public_metadata(ca: bytes, certificate: bytes) -> bytes:
    value = {
        "schema_version": REDIS_TLS_PUBLIC_METADATA_SCHEMA_VERSION,
        "ca_sha256": hashlib.sha256(ca).hexdigest(),
        "server_certificate_sha256": hashlib.sha256(certificate).hexdigest(),
    }
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")
        + b"\n"
    )


def _redis_tls_public_metadata(
    *,
    ca_path: Path,
    certificate_path: Path,
    expected_owner: tuple[int, int],
) -> bytes:
    ca = _read_redis_tls_contract_file(
        ca_path,
        label="Redis TLS CA",
        expected_mode=0o644,
        expected_owner=expected_owner,
        maximum_bytes=MAX_REDIS_TLS_PUBLIC_BYTES,
    )
    certificate = _read_redis_tls_contract_file(
        certificate_path,
        label="Redis TLS server certificate",
        expected_mode=0o644,
        expected_owner=expected_owner,
        maximum_bytes=MAX_REDIS_TLS_PUBLIC_BYTES,
    )
    return _serialize_redis_tls_public_metadata(ca, certificate)


def broker_runtime_material(seed: bytes) -> dict[str, bytes]:
    """从仅宿主持有的高熵种子派生职责凭据；ACL 只保存 SHA-256 校验值。"""

    seed = seed.rstrip(b"\r\n")
    if _SERVICE_PASSWORD_PATTERN.fullmatch(seed) is None:
        raise RuntimeSecretsError("broker derivation seed has invalid format")
    queues = {"realtime": "realtime", "report": "realtime-report",
              "bulk": "bulk", "callback": "callback"}
    queue_names = tuple(queues.values())
    common = (
        "+ping +client|id +client|getname +client|setname +client|setinfo "
        "+client|getredir +multi +exec +discard"
    )
    consumer_commands = (
        "+get +set +setex +psetex +del +exists +expire +pexpire +ttl +pttl "
        "+mget +lpush +rpush +lpop +rpop +llen +brpop "
        "+zadd +zrem +zrange +zrevrange +zrangebyscore +zrevrangebyscore "
        "+zremrangebyscore +zscore +hget +hset +hdel +hgetall +hkeys "
        "+sadd +srem +smembers +publish +subscribe +psubscribe +unsubscribe "
        "+punsubscribe +eval +evalsha +script|load +watch +unwatch"
    )
    monitor_hash = hashlib.sha256(seed).hexdigest()
    lines = [
        "user default off",
        "user sms_broker on #" + monitor_hash + " resetkeys resetchannels -@all "
        + " ".join("~" + name for name in queue_names) + " +ping +llen +eval",
    ]
    values: dict[str, bytes] = {}
    for role in BROKER_ROLES:
        password = hmac.new(
            seed, f"sms-platform:broker-acl:v1:{role}".encode("ascii"), hashlib.sha256
        ).hexdigest().encode("ascii")
        values[f"redis_broker_{role}_password"] = password
        prefix = (f"user sms_broker_{role} on #" + hashlib.sha256(password).hexdigest()
                  + " resetkeys resetchannels -@all " + common)
        if role in queues:
            queue = queues[role]
            key_rules = (
                f"~{queue} ~_kombu.binding.{queue} "
                f"~unacked:{role} ~unacked_index:{role} ~unacked_mutex:{role} "
                f"~result:{role}:* &result:{role}:*"
            )
            lines.append(prefix + " " + key_rules + " " + consumer_commands)
        else:
            # 调度器和 Outbox 只写队列，不读取消息、结果或任何消费者的 unacked。
            enqueue = " ".join("~" + name for name in queue_names)
            bindings = " ".join("~_kombu.binding." + name for name in queue_names)
            lines.append(prefix + f" ({enqueue} +lpush +llen +exists) "
                         + f"({bindings} +sadd +srem +smembers +exists)")
    # AOF 内部客户端按 default 的 ACL 回放 MULTI/EXEC；不得开放该账号登录。
    # 只合并既有职责的键/命令范围，并补足 AOF 的数据库选择和绝对过期写法。
    replay_rules = {"+select", "+multi", "+exec", "+pexpireat"}
    for line in lines[1:]:
        for token in line.split():
            token = token.strip("()")
            if token.startswith(("~", "+")):
                replay_rules.add(token)
    lines[0] = "user default reset off " + " ".join(sorted(replay_rules))
    values[BROKER_ACL_NAME] = ("\n".join(lines) + "\n").encode("ascii")
    return values


def _materialize_generation(
    *,
    runtime_root: Path,
    values: dict[str, bytes],
    owners: dict[str, tuple[int, int]],
    rollback_after_switch: bool,
    redis_tls_public_metadata: bytes | None = None,
    redis_tls_public_metadata_owner: tuple[int, int] = (0, 0),
) -> None:
    values = {**values, **broker_runtime_material(values["redis_broker_password"])}
    generations_root = runtime_root / "generations"
    _ensure_directory(generations_root, 0o700, "generation root")
    old_target = _relative_current_target(runtime_root)
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=generations_root))
    staging.chmod(0o700)
    final = generations_root / f"generation-{secrets.token_hex(16)}"
    installed = False
    switched = False
    pointer_temp: Path | None = None
    try:
        for service, names in _SERVICE_SECRET_NAMES.items():
            service_dir = staging / service
            service_dir.mkdir(mode=0o700)
            for name in sorted(names):
                _write_copy(service_dir / name, values[name], owners[service], name)
            _fsync_directory(service_dir)
        if redis_tls_public_metadata is not None:
            _write_copy(
                staging / REDIS_TLS_PUBLIC_METADATA_NAME,
                redis_tls_public_metadata,
                redis_tls_public_metadata_owner,
                REDIS_TLS_PUBLIC_METADATA_NAME,
            )
        _verify_service_inventory(staging)
        _fsync_directory(staging)

        os.replace(staging, final)
        installed = True
        _fsync_directory(generations_root)

        pointer_temp = runtime_root / f".current-{secrets.token_hex(8)}"
        os.symlink(f"generations/{final.name}", pointer_temp)
        os.replace(pointer_temp, runtime_root / "current")
        pointer_temp = None
        switched = True
        _fsync_directory(runtime_root)
    except (OSError, RuntimeSecretsError) as exc:
        if switched and rollback_after_switch:
            with contextlib.suppress(OSError, RuntimeSecretsError):
                _rollback_current(runtime_root, old_target)
        if pointer_temp is not None:
            with contextlib.suppress(FileNotFoundError):
                pointer_temp.unlink()
        if not switched or rollback_after_switch:
            candidate = final if installed else staging
            if candidate.exists():
                with contextlib.suppress(RuntimeSecretsError):
                    _remove_generation(candidate, generations_root)
        if isinstance(exc, RuntimeSecretsError):
            raise
        raise RuntimeSecretsError("runtime secret materialization failed") from exc


def prepare(
    *,
    source_dir: Path,
    runtime_root: Path,
    mode: str,
    backend_owner: tuple[int, int],
    postgres_owner: tuple[int, int],
    migrate_owner: tuple[int, int],
    redis_owner: tuple[int, int] | None = None,
    require_root: bool = True,
    redis_tls_ca_path: Path = REDIS_TLS_CA_PATH,
    redis_tls_certificate_path: Path = REDIS_TLS_CERTIFICATE_PATH,
    redis_tls_public_owner: tuple[int, int] = (0, 0),
    production_source_owner: tuple[int, int] = (0, 0),
) -> None:
    """校验核心凭据与 Redis ACL secrets 并原子生成服务级只读副本。"""

    if mode not in {"production", "development"}:
        raise RuntimeSecretsError("secret mode violates policy")
    if require_root and os.geteuid() != 0:
        raise RuntimeSecretsError("production runtime secret preparation requires root")
    owners = {
        "backend": backend_owner,
        "postgres": postgres_owner,
        "migrate": migrate_owner,
        "redis": redis_owner or backend_owner,
    }
    if any(uid < 0 or gid < 0 for uid, gid in owners.values()):
        raise RuntimeSecretsError("runtime owner violates policy")
    if any(value < 0 for value in redis_tls_public_owner):
        raise RuntimeSecretsError("Redis TLS public material owner violates policy")
    if any(value < 0 for value in production_source_owner):
        raise RuntimeSecretsError("production source owner violates policy")

    runtime_root = Path(runtime_root)
    _ensure_runtime_root(runtime_root)
    with _runtime_lock(runtime_root):
        values = _validate_source(
            Path(source_dir),
            mode,
            production_owner=production_source_owner,
        )
        redis_tls_metadata = None
        if mode == "production":
            redis_tls_metadata = _redis_tls_public_metadata(
                ca_path=Path(redis_tls_ca_path),
                certificate_path=Path(redis_tls_certificate_path),
                expected_owner=redis_tls_public_owner,
            )
        _materialize_generation(
            runtime_root=runtime_root,
            values=values,
            owners=owners,
            rollback_after_switch=True,
            redis_tls_public_metadata=redis_tls_metadata,
            redis_tls_public_metadata_owner=redis_tls_public_owner,
        )


def revoke_vendor(
    *,
    source_dir: Path,
    runtime_root: Path,
    mode: str,
    backend_owner: tuple[int, int],
    postgres_owner: tuple[int, int],
    migrate_owner: tuple[int, int],
    redis_owner: tuple[int, int] | None = None,
    require_root: bool = True,
) -> None:
    """生成固定撤销凭据副本，且从不读取 canonical 厂商凭据内容。"""

    if mode != "development":
        raise RuntimeSecretsError("vendor revocation requires development mode")
    if require_root and os.geteuid() != 0:
        raise RuntimeSecretsError("runtime vendor revocation requires root")
    owners = {
        "backend": backend_owner,
        "postgres": postgres_owner,
        "migrate": migrate_owner,
        "redis": redis_owner or backend_owner,
    }
    if any(uid < 0 or gid < 0 for uid, gid in owners.values()):
        raise RuntimeSecretsError("runtime owner violates policy")

    runtime_root = Path(runtime_root)
    _ensure_runtime_root(runtime_root)
    with _runtime_lock(runtime_root):
        source_dir = Path(source_dir)
        _validate_source_inventory(source_dir, mode)
        values = {
            name: _read_source_file(source_dir / name, name)
            for name in sorted(CANONICAL_SECRET_NAMES - VENDOR_SECRET_NAMES)
        }
        _apply_conditional_source_secrets(
            source_dir,
            values,
            expected_owner=None,
        )
        _validate_security_key_material(values)
        for name in VENDOR_SECRET_NAMES:
            values[name] = VENDOR_REVOCATION_TOMBSTONE
        _materialize_generation(
            runtime_root=runtime_root,
            values=values,
            owners=owners,
            rollback_after_switch=False,
        )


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
    _require_runtime_root(runtime_root)
    with _runtime_lock(runtime_root):
        try:
            current_target_value = _relative_current_target(runtime_root)
            if current_target_value is None:
                raise RuntimeSecretsError("current generation is unavailable")
            baseline = _validated_generation_path(runtime_root, baseline_target)
            current = _validated_generation_path(runtime_root, current_target_value)

            source_dir = Path(source_dir)
            _validate_source_inventory(
                source_dir,
                "production",
                production_owner=expected_metadata_owner,
            )
            source_key = _read_source_file(
                source_dir / "redis_tls_server_key",
                "redis_tls_server_key",
                expected_owner=expected_metadata_owner,
            )
            _validate_redis_tls_server_key(source_key)
            host_metadata = _redis_tls_public_metadata(
                ca_path=Path(ca_path),
                certificate_path=Path(certificate_path),
                expected_owner=expected_metadata_owner,
            )
            baseline_metadata = _validate_redis_tls_public_metadata(
                _read_redis_tls_contract_file(
                    baseline / REDIS_TLS_PUBLIC_METADATA_NAME,
                    label="baseline Redis TLS generation metadata",
                    expected_mode=0o400,
                    expected_owner=expected_metadata_owner,
                    maximum_bytes=MAX_REDIS_TLS_METADATA_BYTES,
                )
            )
            current_metadata = _validate_redis_tls_public_metadata(
                _read_redis_tls_contract_file(
                    current / REDIS_TLS_PUBLIC_METADATA_NAME,
                    label="current Redis TLS generation metadata",
                    expected_mode=0o400,
                    expected_owner=expected_metadata_owner,
                    maximum_bytes=MAX_REDIS_TLS_METADATA_BYTES,
                )
            )
            baseline_key = _read_redis_tls_contract_file(
                baseline / "redis" / "redis_tls_server_key",
                label="baseline Redis TLS runtime key",
                expected_mode=0o400,
                expected_owner=expected_redis_owner,
                maximum_bytes=MAX_SECRET_BYTES,
            )
            current_key = _read_redis_tls_contract_file(
                current / "redis" / "redis_tls_server_key",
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


def _owners_for_cli(
    mode: str,
) -> tuple[
    tuple[int, int],
    tuple[int, int],
    tuple[int, int],
    tuple[int, int],
    bool,
]:
    if mode == "development" and sys.platform == "darwin":
        portable = (os.geteuid(), os.getegid())
        return portable, portable, portable, portable, False
    return (BACKEND_UID, BACKEND_UID), (POSTGRES_UID, POSTGRES_UID), (
        BACKEND_UID,
        BACKEND_UID,
    ), (REDIS_UID, REDIS_GID), True


def main(argv: Sequence[str] | None = None) -> int:
    """执行安全预处理 CLI，输出仅包含阶段状态。"""

    args = _build_parser().parse_args(argv)
    try:
        if args.command == "prepare":
            (
                backend_owner,
                postgres_owner,
                migrate_owner,
                redis_owner,
                require_root,
            ) = _owners_for_cli(args.mode)
            prepare(
                source_dir=args.source_dir,
                runtime_root=args.runtime_root,
                mode=args.mode,
                backend_owner=backend_owner,
                postgres_owner=postgres_owner,
                migrate_owner=migrate_owner,
                redis_owner=redis_owner,
                require_root=require_root,
            )
            print("runtime secrets prepared")
        elif args.command == "revoke-vendor":
            (
                backend_owner,
                postgres_owner,
                migrate_owner,
                redis_owner,
                require_root,
            ) = _owners_for_cli(args.mode)
            revoke_vendor(
                source_dir=args.source_dir,
                runtime_root=args.runtime_root,
                mode=args.mode,
                backend_owner=backend_owner,
                postgres_owner=postgres_owner,
                migrate_owner=migrate_owner,
                redis_owner=redis_owner,
                require_root=require_root,
            )
            print("runtime vendor credentials revoked")
        elif args.command == "verify-vendor-revoked":
            verify_vendor_revoked(runtime_root=args.runtime_root)
            print("runtime vendor credentials are revoked")
        elif args.command == "verify-only-current":
            verify_only_current_generation(runtime_root=args.runtime_root)
            print("runtime stale generations are absent")
        elif args.command == "cleanup":
            cleanup(runtime_root=args.runtime_root, remove_all=args.remove_all)
            print("runtime secrets cleaned")
        elif args.command == "current-target":
            print(current_target(runtime_root=args.runtime_root))
        else:
            activate(runtime_root=args.runtime_root, target=args.target)
            print("runtime secrets activated")
    except RuntimeSecretsError as exc:
        print(f"runtime secrets error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
