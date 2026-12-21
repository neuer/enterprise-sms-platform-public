#!/usr/bin/env python3
"""为 Compose 生成按服务隔离的最小权限运行密钥副本。"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from redis_tls_runtime_contract import (  # noqa: E402
    MAX_REDIS_TLS_METADATA_BYTES,
    MAX_REDIS_TLS_PUBLIC_BYTES,
    REDIS_GID,
    REDIS_TLS_CA_PATH,
    REDIS_TLS_CERTIFICATE_PATH,
    REDIS_TLS_FULL_STOP_ERROR,
    REDIS_TLS_PUBLIC_METADATA_NAME,
    REDIS_TLS_PUBLIC_METADATA_SCHEMA_VERSION,
    REDIS_UID,
    build_redis_tls_public_metadata,
    read_redis_tls_contract_file,
    serialize_redis_tls_public_metadata,
    validate_redis_tls_public_metadata,
    validate_redis_tls_server_key,
    verify_ordinary_redis_tls_rotation,
)
from secret_primitives import (  # noqa: E402
    AUDIT_SLOTS,
    BROKER_ACL_NAME,
    BROKER_DERIVED_SLOTS,
    BROKER_ROLES,
    BROKER_ROOT_SLOT,
    CANONICAL_SLOTS,
    CONTROL_ACL_NAME,
    CONTROL_DERIVED_SLOTS,
    DB_ROLE_SLOTS,
    DEV_ONLY_SLOTS,
    GENERATION_NAME_PATTERN,
    MAX_SECRET_BYTES,
    NOTIFY_SOURCE_SLOTS,
    PKCS8_PEM_BEGIN,
    PKCS8_PEM_END,
    REDIS_ACL_SLOTS,
    REDIS_DOMAINS,
    REDIS_PEM_SLOT,
    RELOAD_HASH_FILES,
    RELOAD_HOST_FILES,
    SERVICE_PASSWORD_PATTERN,
    VENDOR_REVOCATION_TOMBSTONE,
    VENDOR_SLOTS,
    RuntimeSecretsError,
    decode_base64_key_32,
    fsync_directory,
    lstat_required,
    read_pinned_regular_file,
    relative_current_target,
    require_runtime_root,
    runtime_lock,
    stat_mode,
    validate_canonical_source_inventory,
    validated_generation_path,
    write_all_bytes,
    x25519_public,
)

CANONICAL_SECRET_NAMES = frozenset(item for item in CANONICAL_SLOTS)
VENDOR_SECRET_NAMES = frozenset(item for item in VENDOR_SLOTS)
DATABASE_PASSWORD_NAMES = tuple(item for item in DB_ROLE_SLOTS)
REDIS_PASSWORD_NAMES = tuple(item for item in REDIS_ACL_SLOTS)
BROKER_DERIVED_SECRET_NAMES = frozenset(item for item in BROKER_DERIVED_SLOTS)
BACKEND_SECRET_NAMES = (
    CANONICAL_SECRET_NAMES | BROKER_DERIVED_SECRET_NAMES | CONTROL_DERIVED_SLOTS
) - {
    "db_owner_password",
    REDIS_PEM_SLOT,
    BROKER_ROOT_SLOT,
}
POSTGRES_SECRET_NAMES = frozenset(DATABASE_PASSWORD_NAMES)
MIGRATE_SECRET_NAMES = frozenset({"db_owner_password", *AUDIT_SLOTS})
REDIS_SECRET_NAMES = frozenset(
    {
        BROKER_ACL_NAME,
        CONTROL_ACL_NAME,
        *RELOAD_HASH_FILES,
        *REDIS_PASSWORD_NAMES,
        REDIS_PEM_SLOT,
    }
)
BACKEND_UID = 10001
POSTGRES_UID = 70

_SERVICE_SECRET_NAMES = {
    "backend": BACKEND_SECRET_NAMES,
    "postgres": POSTGRES_SECRET_NAMES,
    "migrate": MIGRATE_SECRET_NAMES,
    "redis": REDIS_SECRET_NAMES,
    "maintenance": RELOAD_HOST_FILES,
}

__all__ = [
    "BACKEND_SECRET_NAMES",
    "BACKEND_UID",
    "BROKER_ACL_NAME",
    "BROKER_DERIVED_SECRET_NAMES",
    "BROKER_ROLES",
    "CANONICAL_SECRET_NAMES",
    "DATABASE_PASSWORD_NAMES",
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
    "validate_source",
    "verify_only_current_generation",
    "verify_ordinary_redis_tls_rotation",
    "verify_vendor_revoked",
]

# 向后兼容别名，供同目录脚本与既有单测直接引用。
_DEV_ONLY_NAMES = DEV_ONLY_SLOTS
_GENERATION_NAME_PATTERN = GENERATION_NAME_PATTERN
_SERVICE_PASSWORD_PATTERN = SERVICE_PASSWORD_PATTERN
_PKCS8_PEM_BEGIN = PKCS8_PEM_BEGIN
_PKCS8_PEM_END = PKCS8_PEM_END
_mode = stat_mode
_lstat = lstat_required
_x25519_public = x25519_public
_decode_base64_key = decode_base64_key_32
_fsync_directory = fsync_directory
_write_all = write_all_bytes
_require_runtime_root = require_runtime_root
_runtime_lock = runtime_lock
_validated_generation_path = validated_generation_path
_relative_current_target = relative_current_target
_validate_redis_tls_server_key = validate_redis_tls_server_key
_read_redis_tls_contract_file = read_redis_tls_contract_file
_validate_redis_tls_public_metadata = validate_redis_tls_public_metadata
_serialize_redis_tls_public_metadata = serialize_redis_tls_public_metadata
_redis_tls_public_metadata = build_redis_tls_public_metadata
_validate_source_inventory = validate_canonical_source_inventory


def _validate_security_key_material(values: dict[str, bytes]) -> None:
    audit_keys = [
        decode_base64_key_32(values[name], name.replace("_", " "))
        for name in AUDIT_SLOTS
    ]
    if len(set(audit_keys)) != len(audit_keys):
        raise RuntimeSecretsError("audit context keys must be pairwise independent")
    private_value = decode_base64_key_32(
        values["alert_credential_private_key"], "alert credential private key"
    )
    public_value = decode_base64_key_32(
        values["alert_credential_public_key"], "alert credential public key"
    )
    if not secrets.compare_digest(x25519_public(private_value), public_value):
        raise RuntimeSecretsError("alert credential keypair is invalid")


def _validate_distinct_service_passwords(values: dict[str, bytes]) -> None:
    """拒绝可注入、多行、低长度或跨职责复用的运行密码。"""

    redis_passwords = [values[name] for name in REDIS_PASSWORD_NAMES]
    database_passwords = [values[name] for name in DATABASE_PASSWORD_NAMES]
    for normalized, label in (
        (redis_passwords, "Redis ACL passwords"),
        (database_passwords, "database role passwords"),
    ):
        if any(SERVICE_PASSWORD_PATTERN.fullmatch(value) is None for value in normalized):
            raise RuntimeSecretsError(f"{label} violate format policy")
        if any(
            secrets.compare_digest(value, other)
            for index, value in enumerate(normalized)
            for other in normalized[index + 1 :]
        ):
            raise RuntimeSecretsError(f"{label} must be pairwise independent")


def _ensure_directory(path: Path, expected_mode: int, label: str) -> None:
    try:
        path.mkdir(mode=expected_mode, parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeSecretsError(f"{label} cannot be created") from exc
    metadata = lstat_required(path, label)
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise RuntimeSecretsError(f"{label} must be a non-symlink directory")
    if stat_mode(metadata) != expected_mode:
        raise RuntimeSecretsError(f"{label} mode violates policy")


def _ensure_runtime_root(runtime_root: Path) -> None:
    if runtime_root == Path(runtime_root.anchor):
        raise RuntimeSecretsError("runtime root cannot be a filesystem root")
    _ensure_directory(runtime_root, 0o700, "runtime root")


def _write_copy(
    path: Path, value: bytes, owner: tuple[int, int], logical_name: str
) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o400)
    try:
        write_all_bytes(descriptor, value)
        os.fchown(descriptor, owner[0], owner[1])
        os.fchmod(descriptor, 0o400)
        os.fsync(descriptor)
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise RuntimeSecretsError(f"runtime copy {logical_name} is not a regular file")
        if stat_mode(metadata) != 0o400:
            raise RuntimeSecretsError(f"runtime copy {logical_name} mode violates policy")
        if (metadata.st_uid, metadata.st_gid) != owner:
            raise RuntimeSecretsError(f"runtime copy {logical_name} owner violates policy")
        if metadata.st_size == 0:
            raise RuntimeSecretsError(f"runtime copy {logical_name} violates non-empty policy")
    finally:
        os.close(descriptor)


def _remove_generation(path: Path, generations_root: Path) -> None:
    if path.parent != generations_root:
        raise RuntimeSecretsError("generation cleanup escaped the runtime root")
    metadata = lstat_required(path, "runtime generation")
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise RuntimeSecretsError("runtime generation must be a non-symlink directory")
    try:
        shutil.rmtree(path)
    except OSError as exc:
        raise RuntimeSecretsError("runtime generation cleanup failed") from exc


def _rollback_current(runtime_root: Path, old_target: str | None) -> None:
    current = runtime_root / "current"
    if old_target is None:
        with contextlib.suppress(FileNotFoundError):
            current.unlink()
        fsync_directory(runtime_root)
        return
    rollback = runtime_root / f".current-rollback-{secrets.token_hex(8)}"
    os.symlink(old_target, rollback)
    try:
        os.replace(rollback, current)
        fsync_directory(runtime_root)
    finally:
        with contextlib.suppress(FileNotFoundError):
            rollback.unlink()


def _inventory(notify: bool) -> dict[str, frozenset[str]]:
    """保留原有代次读取，启用时按执行 UID 分发新增文件。"""
    if not notify:
        return _SERVICE_SECRET_NAMES
    return {
        **_SERVICE_SECRET_NAMES,
        "backend": BACKEND_SECRET_NAMES | NOTIFY_SOURCE_SLOTS,
        "postgres": POSTGRES_SECRET_NAMES | {"db_channel_password"},
    }


def _verify_service_inventory(generation: Path) -> None:
    notify = (generation / "backend" / "db_channel_password").exists()
    for service, expected_names in _inventory(notify).items():
        service_dir = generation / service
        actual_names = {path.name for path in service_dir.iterdir()}
        if actual_names != expected_names:
            raise RuntimeSecretsError(f"runtime {service} inventory violates policy")


def _read_runtime_copy(path: Path, logical_name: str) -> bytes:
    try:
        return read_pinned_regular_file(
            path,
            label=f"runtime copy {logical_name}",
            expected_mode=0o400,
            maximum_bytes=len(VENDOR_REVOCATION_TOMBSTONE),
        )
    except RuntimeSecretsError as exc:
        raise RuntimeSecretsError(
            f"runtime copy {logical_name} violates revoked policy"
        ) from exc


def verify_vendor_revoked(*, runtime_root: Path) -> None:
    """验证 current generation 只携带固定厂商撤销 tombstone。"""

    runtime_root = Path(runtime_root)
    require_runtime_root(runtime_root)
    with runtime_lock(runtime_root):
        target = relative_current_target(runtime_root)
        if target is None:
            raise RuntimeSecretsError("runtime vendor credentials are not revoked")
        generation = validated_generation_path(runtime_root, target)
        generation_metadata = lstat_required(generation, "current generation")
        if stat_mode(generation_metadata) != 0o700:
            raise RuntimeSecretsError("runtime vendor credentials are not revoked")
        _verify_service_inventory(generation)
        for service in _SERVICE_SECRET_NAMES:
            service_dir = generation / service
            service_metadata = lstat_required(service_dir, f"runtime {service}")
            if (
                not stat.S_ISDIR(service_metadata.st_mode)
                or stat.S_ISLNK(service_metadata.st_mode)
                or stat_mode(service_metadata) != 0o700
            ):
                raise RuntimeSecretsError("runtime vendor credentials are not revoked")
        for name in VENDOR_SECRET_NAMES:
            if _read_runtime_copy(generation / "backend" / name, name) != (
                VENDOR_REVOCATION_TOMBSTONE
            ):
                raise RuntimeSecretsError("runtime vendor credentials are not revoked")


def verify_only_current_generation(*, runtime_root: Path) -> None:
    """验证 runtime generations 只保留 current，且不输出目标元数据。"""

    runtime_root = Path(runtime_root)
    require_runtime_root(runtime_root)
    with runtime_lock(runtime_root):
        target = relative_current_target(runtime_root)
        if target is None:
            raise RuntimeSecretsError("runtime stale generation cleanup is incomplete")
        current = validated_generation_path(runtime_root, target)
        generations_root = runtime_root / "generations"
        try:
            entries = list(generations_root.iterdir())
        except OSError as exc:
            raise RuntimeSecretsError(
                "runtime stale generation cleanup is incomplete"
            ) from exc
        if entries != [current]:
            raise RuntimeSecretsError("runtime stale generation cleanup is incomplete")


def current_target(*, runtime_root: Path) -> str:
    """持锁读取严格校验后的当前 generation 元数据。"""

    runtime_root = Path(runtime_root)
    require_runtime_root(runtime_root)
    with runtime_lock(runtime_root):
        target = relative_current_target(runtime_root)
        if target is None:
            raise RuntimeSecretsError("current generation is not available")
        return target


def activate(*, runtime_root: Path, target: str) -> None:
    """持锁原子激活已存在且位于 generations 根下的 generation。"""

    runtime_root = Path(runtime_root)
    require_runtime_root(runtime_root)
    with runtime_lock(runtime_root):
        if relative_current_target(runtime_root) is None:
            raise RuntimeSecretsError("current generation is not available")
        validated_generation_path(runtime_root, target)
        pointer_temp = runtime_root / f".current-activate-{secrets.token_hex(8)}"
        try:
            os.symlink(target, pointer_temp)
            os.replace(pointer_temp, runtime_root / "current")
            fsync_directory(runtime_root)
        except OSError as exc:
            raise RuntimeSecretsError("generation activation failed") from exc
        finally:
            with contextlib.suppress(FileNotFoundError):
                pointer_temp.unlink()


def cleanup(*, runtime_root: Path, remove_all: bool) -> None:
    """在持锁状态下清理旧 generation 或全部运行副本。"""

    runtime_root = Path(runtime_root)
    try:
        runtime_root.lstat()
    except FileNotFoundError:
        return
    _ensure_runtime_root(runtime_root)
    with runtime_lock(runtime_root):
        generations_root = runtime_root / "generations"
        try:
            generations_metadata = generations_root.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(generations_metadata.st_mode) or stat.S_ISLNK(
            generations_metadata.st_mode
        ):
            raise RuntimeSecretsError("generation root must be a non-symlink directory")
        if stat_mode(generations_metadata) != 0o700:
            raise RuntimeSecretsError("generation root mode violates policy")

        current_target_value = relative_current_target(runtime_root)
        current_path = (
            runtime_root / current_target_value
            if current_target_value is not None
            else None
        )
        if remove_all and current_target_value is not None:
            try:
                (runtime_root / "current").unlink()
                fsync_directory(runtime_root)
            except OSError as exc:
                raise RuntimeSecretsError("current runtime pointer cleanup failed") from exc
        entries = list(generations_root.iterdir())
        for entry in entries:
            if not remove_all and entry == current_path:
                continue
            _remove_generation(entry, generations_root)
        fsync_directory(generations_root)
        fsync_directory(runtime_root)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Prepare least-privilege runtime secrets")
    subparsers = parser.add_subparsers(dest="command", required=True)

    prepare_parser = subparsers.add_parser("prepare")
    prepare_parser.add_argument("--require-notify", action="store_true")
    prepare_parser.add_argument("--source-dir", type=Path, required=True)
    prepare_parser.add_argument("--runtime-root", type=Path, required=True)
    prepare_parser.add_argument(
        "--mode", choices=("production", "development"), default="production"
    )

    revoke_parser = subparsers.add_parser("revoke-vendor")
    revoke_parser.add_argument("--require-notify", action="store_true")
    revoke_parser.add_argument("--source-dir", type=Path, required=True)
    revoke_parser.add_argument("--runtime-root", type=Path, required=True)
    revoke_parser.add_argument("--mode", choices=("development",), required=True)

    verify_revoked_parser = subparsers.add_parser("verify-vendor-revoked")
    verify_revoked_parser.add_argument("--runtime-root", type=Path, required=True)

    verify_current_parser = subparsers.add_parser("verify-only-current")
    verify_current_parser.add_argument("--runtime-root", type=Path, required=True)

    cleanup_parser = subparsers.add_parser("cleanup")
    cleanup_parser.add_argument("--runtime-root", type=Path, required=True)
    cleanup_group = cleanup_parser.add_mutually_exclusive_group(required=True)
    cleanup_group.add_argument("--stale", action="store_true")
    cleanup_group.add_argument("--all", action="store_true", dest="remove_all")

    current_parser = subparsers.add_parser("current-target")
    current_parser.add_argument("--runtime-root", type=Path, required=True)

    activate_parser = subparsers.add_parser("activate")
    activate_parser.add_argument("--runtime-root", type=Path, required=True)
    activate_parser.add_argument("--target", required=True)
    return parser


def _read_source_file(
    path: Path,
    logical_name: str,
    *,
    expected_owner: tuple[int, int] | None = None,
) -> bytes:
    return read_pinned_regular_file(
        path,
        label=f"secret {logical_name}",
        require_single_link=logical_name in NOTIFY_SOURCE_SLOTS,
        expected_mode=0o600,
        maximum_bytes=MAX_SECRET_BYTES,
        expected_owner=expected_owner,
    )


def _with_notification_slots(
    source: Path, values: dict[str, bytes], mode: str, owner: tuple[int, int] | None
) -> dict[str, bytes]:
    """拒绝截断、错配、复用、类别混用及真实通道凭据进入开发环境。"""
    if not any(os.path.lexists(source / key) for key in NOTIFY_SOURCE_SLOTS):
        return values
    extra = {
        name: _read_source_file(source / name, name, expected_owner=owner)
        for name in sorted(NOTIFY_SOURCE_SLOTS)
    }
    db = extra["db_channel_password"].rstrip(b"\r\n")
    if not SERVICE_PASSWORD_PATTERN.fullmatch(db) or any(
        secrets.compare_digest(db, values[k].rstrip(b"\r\n"))
        for k in (*DATABASE_PASSWORD_NAMES, *REDIS_PASSWORD_NAMES)
    ):
        raise RuntimeSecretsError("unsafe channel database credential")
    keys = {
        name: decode_base64_key_32(extra[name], name)
        for name in (
            "api_host_ingress_private_key",
            "channel_endpoint_public_key",
            "channel_endpoint_private_key",
            "notify_credential_pepper",
            "notify_plan_binding_key",
            "notify_cursor_key",
        )
    }
    if not secrets.compare_digest(
        x25519_public(keys["channel_endpoint_private_key"]), keys["channel_endpoint_public_key"]
    ):
        raise RuntimeSecretsError("channel keypair mismatch")
    if len(set(keys.values())) != len(keys) or any(
        secrets.compare_digest(value.rstrip(b"\r\n"), old.rstrip(b"\r\n"))
        for name, value in extra.items()
        if name in keys
        for old in values.values()
    ):
        raise RuntimeSecretsError("notification keys must be independent")

    def strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate credential key")
        return obj

    try:
        for field in (
            "host_intent_verify_pubkeys",
            "channel_wecom_credentials",
            "channel_smtp_credentials",
        ):
            obj = json.loads(extra[field], object_pairs_hook=strict_object)
            if not isinstance(obj, dict):
                raise RuntimeSecretsError("notification configuration must be an object")
            if field == "host_intent_verify_pubkeys":
                for kid, raw in obj.items():
                    if (
                        not re.fullmatch(
                            r"[1-9][0-9]{0,18}:[A-Za-z0-9_.-]{1,64}:[A-Za-z0-9_.-]{1,64}",
                            kid,
                        )
                        or not isinstance(raw, str)
                    ):
                        raise RuntimeSecretsError("invalid host public key")
                    decode_base64_key_32(raw.encode("ascii"), field)
            elif mode != "production":
                if set(obj) != {"mock"} or obj["mock"] is not True:
                    raise RuntimeSecretsError("real channel credentials forbidden")
            elif "mock" in obj:
                raise RuntimeSecretsError("mock channel credentials forbidden")
    except (ValueError, UnicodeError, RecursionError):
        raise RuntimeSecretsError("invalid channel credential format") from None
    return {**values, **extra}


def validate_source(
    source_dir: Path,
    mode: str,
    *,
    production_owner: tuple[int, int] = (0, 0),
) -> dict[str, bytes]:
    """校验权威密钥目录全部 26 件凭据及其独立性与格式契约。"""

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
    _validate_security_key_material(values)
    if mode == "production":
        _validate_distinct_service_passwords(values)
        validate_redis_tls_server_key(values[REDIS_PEM_SLOT])
    return _with_notification_slots(source_dir, values, mode, expected_owner)


_validate_source = validate_source


def broker_runtime_material(seed: bytes) -> dict[str, bytes]:
    """从仅宿主持有的高熵种子派生职责凭据；ACL 只保存 SHA-256 校验值。"""

    seed = seed.rstrip(b"\r\n")
    if SERVICE_PASSWORD_PATTERN.fullmatch(seed) is None:
        raise RuntimeSecretsError("broker derivation seed has invalid format")
    queues = {
        "realtime": "realtime",
        "report": "realtime-report",
        "bulk": "bulk",
        "callback": "callback",
    }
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
    # Redis 7 ACL 文件格式固定要求 #<sha256_hex>；输入为宿主持有的高熵机器根种子而非人类口令。
    monitor_hash = hashlib.sha256(seed).hexdigest()  # codeql[py/weak-sensitive-data-hashing]
    lines = [
        "user default off",
        "user sms_broker on #"
        + monitor_hash
        + " resetkeys resetchannels -@all "
        + " ".join("~" + name for name in queue_names)
        + " +ping +llen +eval",
    ]
    values: dict[str, bytes] = {}
    for role in BROKER_ROLES:
        # Redis 7 ACL 文件格式固定要求 #<sha256_hex>；输入为 256-bit HMAC 随机派生令牌而非口令。
        derived_token = hmac.new(  # codeql[py/weak-sensitive-data-hashing]
            seed, f"sms-platform:broker-acl:v1:{role}".encode("ascii"), hashlib.sha256
        ).hexdigest().encode("ascii")
        values[f"redis_broker_{role}_password"] = derived_token
        acl_digest = hashlib.sha256(  # codeql[py/weak-sensitive-data-hashing]
            derived_token
        ).hexdigest()
        prefix = (
            f"user sms_broker_{role} on #"
            + acl_digest
            + " resetkeys resetchannels -@all "
            + common
        )
        if role == "channel":
            # 消费者不能回写队列。恢复由 PG Outbox 的 dispatcher 重新投递。
            lines.append(
                prefix + " (~channel +brpop +rpop +lpop +llen +exists) "
                "(~_kombu.binding.channel +smembers +exists) "
                "(~unacked:channel ~unacked_index:channel ~unacked_mutex:channel "
                "~result:channel:* &result:channel:* +hset +hget +hdel +hgetall +hkeys "
                "+zadd +zrem +zrange +zrevrangebyscore +get +set +exists +del +pexpire "
                "+expire +watch +unwatch +setex +publish +subscribe +unsubscribe)"
            )
        elif role in queues:
            queue = queues[role]
            key_rules = (
                f"~{queue} ~_kombu.binding.{queue} "
                f"~unacked:{role} ~unacked_index:{role} ~unacked_mutex:{role} "
                f"~result:{role}:* &result:{role}:*"
            )
            lines.append(prefix + " " + key_rules + " " + consumer_commands)
        else:
            # 调度器和 Outbox 只写队列，不读取消息、结果或任何消费者的 unacked。
            if role not in {"beat", "dispatcher"}:
                raise RuntimeSecretsError("unregistered broker producer")
            targets = (*queue_names, "channel") if role == "dispatcher" else queue_names
            enqueue = " ".join("~" + name for name in targets)
            bindings = " ".join("~_kombu.binding." + name for name in targets)
            lines.append(
                prefix
                + (" +info|memory" if role == "dispatcher" else "")
                + f" ({enqueue} +lpush +llen +exists) "
                + f"({bindings} +sadd +srem +smembers +exists)"
            )
    # AOF 内部客户端按 default 的 ACL 回放 MULTI/EXEC；不得开放该账号登录。
    # 只合并既有职责的键/命令范围，并补足 AOF 的数据库选择和绝对过期写法。
    replay_rules = {"+select", "+multi", "+exec", "+pexpireat"}
    for line in lines[1:]:
        for token in line.split():
            token = token.strip("()")
            if token != "+info|memory" and token.startswith(("~", "+")):
                replay_rules.add(token)
    lines[0] = "user default reset off " + " ".join(sorted(replay_rules))
    values[BROKER_ACL_NAME] = ("\n".join(lines) + "\n").encode("ascii")
    return values


def control_runtime_material(broker: bytes, control: bytes) -> dict[str, bytes]:
    """隔离派生预载和执行凭据。仅持任一域根文件均不足以生成身份。"""
    broker, control = (item.rstrip(b"\r\n") for item in (broker, control))
    if any(SERVICE_PASSWORD_PATTERN.fullmatch(value) is None for value in (broker, control)):
        raise RuntimeSecretsError("control seed has invalid format")
    result: dict[str, bytes] = {}

    def derive(role: str) -> str:
        message = b"sms-platform:control-acl:v1:" + role.encode() + b":" + control
        key = hmac.digest(broker, message, "sha256").hex().encode()
        result[f"redis_control_{role}_password"] = key
        return hashlib.sha256(key).hexdigest()  # codeql[py/weak-sensitive-data-hashing]

    ctrl, loader = derive("channel_ctrl"), derive("channel_loader")
    result[CONTROL_ACL_NAME] = (
        f"user channel_ctrl reset on #{ctrl} -@all +ping +time "
        "(~ch_rl:* +evalsha +zadd +zremrangebyscore +zcard +zrange +pexpire +pttl) "
        "(~ch_tok:* +get +set +del +pexpire +pttl) (~ch_script:v1 +get)\n"
        f"user channel_loader reset on #{loader} -@all +ping +script|load "
        "(~ch_script:v1 +set +get)\n"
    ).encode("ascii")
    return result


def maintenance_material(values: dict[str, bytes]) -> dict[str, bytes]:
    """仅在宿主组合三域根，原凭据重制副本时在役实例仍可热载。"""
    seeds = [values[f"redis_{d}_password"].rstrip(b"\r\n") for d in REDIS_DOMAINS]
    if any(SERVICE_PASSWORD_PATTERN.fullmatch(item) is None for item in seeds):
        raise RuntimeSecretsError("invalid maintenance seed")
    secret = hmac.digest(seeds[0], b"\0".join(seeds[1:]), "sha256")
    result: dict[str, bytes] = {}
    for domain in REDIS_DOMAINS:
        message = f"sms-platform:acl-activate:v1:{domain}".encode("ascii")
        key = hmac.digest(secret, message, "sha256").hex().encode("ascii")
        digest = hashlib.sha256(key).hexdigest()  # codeql[py/weak-sensitive-data-hashing]
        result[f"redis_{domain}_reload_key"] = key
        result[f"redis_{domain}_reload.acl"] = (
            f"user sms_acl_bootstrap reset on #{digest} -@all +acl|load\n".encode("ascii")
        )
    return result


def _materialize_generation(
    *,
    runtime_root: Path,
    values: dict[str, bytes],
    owners: dict[str, tuple[int, int]],
    rollback_after_switch: bool,
    redis_tls_public_metadata: bytes | None = None,
    redis_tls_public_metadata_owner: tuple[int, int] = (0, 0),
) -> None:
    values = {
        **values,
        **broker_runtime_material(values[BROKER_ROOT_SLOT]),
        **control_runtime_material(values[BROKER_ROOT_SLOT], values["redis_control_password"]),
        **maintenance_material(values),
    }
    owners = {**owners, "maintenance": (os.geteuid(), os.getegid())}
    generations_root = runtime_root / "generations"
    _ensure_directory(generations_root, 0o700, "generation root")
    old_target = relative_current_target(runtime_root)
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=generations_root))
    staging.chmod(0o700)
    final = generations_root / f"generation-{secrets.token_hex(16)}"
    installed = False
    switched = False
    pointer_temp: Path | None = None
    try:
        for service, names in _inventory("db_channel_password" in values).items():
            service_dir = staging / service
            service_dir.mkdir(mode=0o700)
            for name in sorted(names):
                _write_copy(service_dir / name, values[name], owners[service], name)
            fsync_directory(service_dir)
        if redis_tls_public_metadata is not None:
            _write_copy(
                staging / REDIS_TLS_PUBLIC_METADATA_NAME,
                redis_tls_public_metadata,
                redis_tls_public_metadata_owner,
                REDIS_TLS_PUBLIC_METADATA_NAME,
            )
        _verify_service_inventory(staging)
        fsync_directory(staging)

        os.replace(staging, final)
        installed = True
        fsync_directory(generations_root)

        pointer_temp = runtime_root / f".current-{secrets.token_hex(8)}"
        os.symlink(f"generations/{final.name}", pointer_temp)
        os.replace(pointer_temp, runtime_root / "current")
        pointer_temp = None
        switched = True
        fsync_directory(runtime_root)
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
    require_notify: bool = False,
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
    with runtime_lock(runtime_root):
        values = _validate_source(
            Path(source_dir),
            mode,
            production_owner=production_source_owner,
        )
        if require_notify and not values.keys() >= NOTIFY_SOURCE_SLOTS:
            raise RuntimeSecretsError("notification material required")
        redis_tls_metadata = None
        if mode == "production":
            redis_tls_metadata = build_redis_tls_public_metadata(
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
    require_notify: bool = False,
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
    with runtime_lock(runtime_root):
        source_dir = Path(source_dir)
        _validate_source_inventory(source_dir, mode)
        values = {
            name: _read_source_file(source_dir / name, name)
            for name in sorted(CANONICAL_SECRET_NAMES - VENDOR_SECRET_NAMES)
        }
        _validate_security_key_material(values)
        values = _with_notification_slots(source_dir, values, mode, None)
        if require_notify and not values.keys() >= NOTIFY_SOURCE_SLOTS:
            raise RuntimeSecretsError("notification material required")
        for name in VENDOR_SECRET_NAMES:
            values[name] = VENDOR_REVOCATION_TOMBSTONE
        _materialize_generation(
            runtime_root=runtime_root,
            values=values,
            owners=owners,
            rollback_after_switch=False,
        )


OwnerPair = tuple[int, int]


def _owners_for_cli(mode: str) -> tuple[OwnerPair, OwnerPair, OwnerPair, OwnerPair, bool]:
    if mode == "development" and sys.platform == "darwin":
        portable = (os.geteuid(), os.getegid())
        return portable, portable, portable, portable, False
    backend = (BACKEND_UID, BACKEND_UID)
    return backend, (POSTGRES_UID, POSTGRES_UID), backend, (REDIS_UID, REDIS_GID), True


def main(argv: Sequence[str] | None = None) -> int:
    """执行安全预处理 CLI，输出仅包含阶段状态。"""

    args = _build_parser().parse_args(argv)
    try:
        if args.command == "prepare":
            b_own, p_own, m_own, r_own, req_root = _owners_for_cli(args.mode)
            prepare(
                require_notify=args.require_notify,
                source_dir=args.source_dir,
                runtime_root=args.runtime_root,
                mode=args.mode,
                backend_owner=b_own,
                postgres_owner=p_own,
                migrate_owner=m_own,
                redis_owner=r_own,
                require_root=req_root,
            )
            print("runtime secrets prepared")
        elif args.command == "revoke-vendor":
            b_own, p_own, m_own, r_own, req_root = _owners_for_cli(args.mode)
            revoke_vendor(
                require_notify=args.require_notify,
                source_dir=args.source_dir,
                runtime_root=args.runtime_root,
                mode=args.mode,
                backend_owner=b_own,
                postgres_owner=p_own,
                migrate_owner=m_own,
                redis_owner=r_own,
                require_root=req_root,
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
