"""运行密钥规格常量、无哈希密钥材料校验与服务代际文件操作原语。

注意：本模块不含任何敏感材料摘要/哈希派生逻辑，哈希派生固定保留在
``prepare_runtime_secrets.py`` 以对齐既有安全门禁锚点。
"""

from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import fcntl
import json
import os
import re
import secrets
import shutil
import stat
from collections.abc import Iterator
from pathlib import Path

CANONICAL_SECRET_NAMES = frozenset(
    {
        "vendor_secret_name",
        "vendor_secret_key",
        "data_aes_key",
        "data_hmac_key",
        "api_key_pepper_key",
        "audit_context_key",
        "audit_system_api_context_key",
        "audit_system_realtime_context_key",
        "audit_system_bulk_context_key",
        "alert_credential_public_key",
        "alert_credential_private_key",
        "jwt_secret",
        "ldap_bind_password",
        "metrics_scrape_token",
        "db_owner_password",
        "db_auth_password",
        "db_accept_password",
        "db_send_password",
        "db_callback_password",
        "db_export_password",
        "db_scheduler_password",
        "db_metrics_password",
        "redis_broker_password",
        "redis_auth_password",
        "redis_control_password",
        "redis_tls_server_key",
    }
)
VENDOR_SECRET_NAMES = frozenset({"vendor_secret_name", "vendor_secret_key"})
VENDOR_REVOCATION_TOMBSTONE = b"!"
CONDITIONAL_SECRET_NAMES = frozenset({"api_key_legacy_hmac_pepper"})
LEGACY_API_KEY_PEPPER_NAME = "api_key_legacy_hmac_pepper"
LEGACY_API_KEY_PEPPER_TOMBSTONE = VENDOR_REVOCATION_TOMBSTONE
BROKER_ROLES = ("realtime", "report", "bulk", "callback", "beat", "dispatcher")
BROKER_DERIVED_SECRET_NAMES = frozenset(
    f"redis_broker_{role}_password" for role in BROKER_ROLES
)
BROKER_ACL_NAME = "redis_broker_users.acl"
BACKEND_SECRET_NAMES = (
    CANONICAL_SECRET_NAMES
    | CONDITIONAL_SECRET_NAMES
    | BROKER_DERIVED_SECRET_NAMES
) - {
    "db_owner_password",
    "redis_tls_server_key",
    "redis_broker_password",
}
POSTGRES_SECRET_NAMES = frozenset(
    {
        "db_owner_password",
        "db_auth_password",
        "db_accept_password",
        "db_send_password",
        "db_callback_password",
        "db_export_password",
        "db_scheduler_password",
        "db_metrics_password",
    }
)
MIGRATE_SECRET_NAMES = frozenset(
    {
        "db_owner_password",
        "audit_context_key",
        "audit_system_api_context_key",
        "audit_system_realtime_context_key",
        "audit_system_bulk_context_key",
    }
)
REDIS_SECRET_NAMES = frozenset(
    {
        BROKER_ACL_NAME,
        "redis_broker_password",
        "redis_auth_password",
        "redis_control_password",
        "redis_tls_server_key",
    }
)
REDIS_PASSWORD_NAMES = (
    "redis_broker_password",
    "redis_auth_password",
    "redis_control_password",
)
DATABASE_PASSWORD_NAMES = (
    "db_owner_password",
    "db_auth_password",
    "db_accept_password",
    "db_send_password",
    "db_callback_password",
    "db_export_password",
    "db_scheduler_password",
    "db_metrics_password",
)
BACKEND_UID = 10001
POSTGRES_UID = 70
REDIS_UID = 999
REDIS_GID = 1000
MAX_SECRET_BYTES = 1024 * 1024
REDIS_TLS_CA_PATH = Path("/etc/sms-platform/redis-tls/ca.pem")
REDIS_TLS_CERTIFICATE_PATH = Path("/etc/sms-platform/redis-tls/server.pem")
REDIS_TLS_PUBLIC_METADATA_NAME = "redis-tls-public-metadata.json"
REDIS_TLS_PUBLIC_METADATA_SCHEMA_VERSION = 1
MAX_REDIS_TLS_PUBLIC_BYTES = 1024 * 1024
MAX_REDIS_TLS_METADATA_BYTES = 4096
REDIS_TLS_FULL_STOP_ERROR = (
    "Redis TLS tuple changed or generation metadata is unavailable; "
    "use the documented full-stop three-domain TLS rotation"
)

_SERVICE_SECRET_NAMES = {
    "backend": BACKEND_SECRET_NAMES,
    "postgres": POSTGRES_SECRET_NAMES,
    "migrate": MIGRATE_SECRET_NAMES,
    "redis": REDIS_SECRET_NAMES,
}
_DEV_ONLY_NAMES = frozenset({"dev-apikeys.txt"})
_GENERATION_NAME_PATTERN = re.compile(r"generation-[0-9a-f]{32}\Z")
_SERVICE_PASSWORD_PATTERN = re.compile(rb"[A-Za-z0-9_+/=-]{32,128}\Z")
_PKCS8_PEM_BEGIN = b"-----" + b"BEGIN " + b"PRIVATE " + b"KEY-----\n"
_PKCS8_PEM_END = b"\n-----" + b"END " + b"PRIVATE " + b"KEY-----"


class RuntimeSecretsError(RuntimeError):
    """运行密钥准备未满足安全策略。"""


def _mode(metadata: os.stat_result) -> int:
    return stat.S_IMODE(metadata.st_mode)


def _lstat(path: Path, label: str) -> os.stat_result:
    try:
        return path.lstat()
    except OSError as exc:
        raise RuntimeSecretsError(f"{label} is unavailable") from exc


def _x25519_public(private_value: bytes) -> bytes:
    scalar = bytearray(private_value)
    scalar[0] &= 248
    scalar[31] &= 127
    scalar[31] |= 64
    number = int.from_bytes(scalar, "little")
    modulus = 2**255 - 19
    x_1 = 9
    x_2, z_2 = 1, 0
    x_3, z_3 = x_1, 1
    swap = 0
    for position in range(254, -1, -1):
        bit = (number >> position) & 1
        swap ^= bit
        if swap:
            x_2, x_3 = x_3, x_2
            z_2, z_3 = z_3, z_2
        swap = bit
        a = (x_2 + z_2) % modulus
        aa = (a * a) % modulus
        b = (x_2 - z_2) % modulus
        bb = (b * b) % modulus
        e = (aa - bb) % modulus
        c = (x_3 + z_3) % modulus
        d = (x_3 - z_3) % modulus
        da = (d * a) % modulus
        cb = (c * b) % modulus
        x_3 = ((da + cb) ** 2) % modulus
        z_3 = (x_1 * ((da - cb) ** 2)) % modulus
        x_2 = (aa * bb) % modulus
        z_2 = (e * (aa + 121665 * e)) % modulus
    if swap:
        x_2, x_3 = x_3, x_2
        z_2, z_3 = z_3, z_2
    public_value = (x_2 * pow(z_2, modulus - 2, modulus)) % modulus
    return public_value.to_bytes(32, "little")


def _decode_base64_key(value: bytes, label: str) -> bytes:
    try:
        decoded = base64.b64decode(value.strip(), validate=True)
    except (binascii.Error, ValueError) as error:
        raise RuntimeSecretsError(f"{label} is invalid") from error
    if len(decoded) != 32:
        raise RuntimeSecretsError(f"{label} is invalid")
    return decoded


def _validate_security_key_material(values: dict[str, bytes]) -> None:
    principal_audit_key = _decode_base64_key(
        values["audit_context_key"], "audit context key"
    )
    audit_keys = [principal_audit_key]
    for domain in ("api", "realtime", "bulk"):
        audit_keys.append(
            _decode_base64_key(
                values[f"audit_system_{domain}_context_key"],
                f"audit system {domain} context key",
            )
        )
    if len({key for key in audit_keys}) != len(audit_keys):
        raise RuntimeSecretsError("audit context keys must be pairwise independent")
    private_value = _decode_base64_key(
        values["alert_credential_private_key"], "alert credential private key"
    )
    public_value = _decode_base64_key(
        values["alert_credential_public_key"], "alert credential public key"
    )
    if not secrets.compare_digest(_x25519_public(private_value), public_value):
        raise RuntimeSecretsError("alert credential keypair is invalid")


def _validate_distinct_service_passwords(values: dict[str, bytes]) -> None:
    """拒绝可注入、多行、低长度或跨职责复用的运行密码。"""

    redis_passwords = [values[name] for name in REDIS_PASSWORD_NAMES]
    database_passwords = [values[name] for name in DATABASE_PASSWORD_NAMES]
    for normalized, label in (
        (redis_passwords, "Redis ACL passwords"),
        (database_passwords, "database role passwords"),
    ):
        if any(
            _SERVICE_PASSWORD_PATTERN.fullmatch(value) is None for value in normalized
        ):
            raise RuntimeSecretsError(f"{label} violate format policy")
        if any(
            secrets.compare_digest(value, other)
            for index, value in enumerate(normalized)
            for other in normalized[index + 1 :]
        ):
            raise RuntimeSecretsError(f"{label} must be pairwise independent")


def _validate_redis_tls_server_key(value: bytes) -> None:
    """生产 Redis TLS 私钥必须是无口令 PKCS#8 PEM；具体配对由启动预检复验。"""

    stripped = value.strip()
    if (
        len(stripped) > 64 * 1024
        or not stripped.startswith(_PKCS8_PEM_BEGIN)
        or not stripped.endswith(_PKCS8_PEM_END)
        or b"\x00" in stripped
    ):
        raise RuntimeSecretsError("redis TLS server key must be unencrypted PKCS#8 PEM")


def _read_redis_tls_contract_file(
    path: Path,
    *,
    label: str,
    expected_mode: int,
    expected_owner: tuple[int, int],
    maximum_bytes: int,
) -> bytes:
    """以 no-follow FD 固化 Redis TLS 公共材料或 generation 文件。"""

    metadata = _lstat(path, label)
    if not stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise RuntimeSecretsError(f"{label} must be a non-symlink regular file")
    if _mode(metadata) != expected_mode:
        raise RuntimeSecretsError(f"{label} mode violates policy")
    if (metadata.st_uid, metadata.st_gid) != expected_owner:
        raise RuntimeSecretsError(f"{label} owner violates policy")
    if metadata.st_size <= 0 or metadata.st_size > maximum_bytes:
        raise RuntimeSecretsError(f"{label} size violates policy")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise RuntimeSecretsError(f"{label} cannot be opened safely") from exc
    try:
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino)
            or _mode(opened) != expected_mode
            or (opened.st_uid, opened.st_gid) != expected_owner
            or opened.st_size <= 0
            or opened.st_size > maximum_bytes
        ):
            raise RuntimeSecretsError(f"{label} changed during validation")
        value = bytearray()
        while len(value) <= maximum_bytes:
            chunk = os.read(descriptor, min(65536, maximum_bytes + 1 - len(value)))
            if not chunk:
                break
            value.extend(chunk)
        if not value or len(value) > maximum_bytes:
            raise RuntimeSecretsError(f"{label} size violates policy")
        return bytes(value)
    except OSError as exc:
        raise RuntimeSecretsError(f"{label} could not be validated") from exc
    finally:
        os.close(descriptor)


def _validate_redis_tls_public_metadata(value: bytes) -> bytes:
    try:
        decoded = json.loads(value.decode("ascii"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeSecretsError("Redis TLS generation metadata is invalid") from exc
    if (
        not isinstance(decoded, dict)
        or set(decoded)
        != {"schema_version", "ca_sha256", "server_certificate_sha256"}
        or decoded.get("schema_version") != REDIS_TLS_PUBLIC_METADATA_SCHEMA_VERSION
        or any(
            not isinstance(decoded.get(name), str)
            or re.fullmatch(r"[0-9a-f]{64}", decoded[name]) is None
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


def _ensure_directory(path: Path, expected_mode: int, label: str) -> None:
    try:
        path.mkdir(mode=expected_mode, parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeSecretsError(f"{label} cannot be created") from exc
    metadata = _lstat(path, label)
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise RuntimeSecretsError(f"{label} must be a non-symlink directory")
    if _mode(metadata) != expected_mode:
        raise RuntimeSecretsError(f"{label} mode violates policy")


def _ensure_runtime_root(runtime_root: Path) -> None:
    if runtime_root == Path(runtime_root.anchor):
        raise RuntimeSecretsError("runtime root cannot be a filesystem root")
    _ensure_directory(runtime_root, 0o700, "runtime root")


@contextlib.contextmanager
def _runtime_lock(runtime_root: Path) -> Iterator[None]:
    lock_path = runtime_root / "prepare.lock"
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise RuntimeSecretsError("runtime lock cannot be opened safely") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise RuntimeSecretsError("runtime lock must be a regular file")
        os.fchmod(descriptor, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeSecretsError("runtime lock is already held") from exc
        yield
    except OSError as exc:
        raise RuntimeSecretsError("runtime lock operation failed") from exc
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _fsync_directory(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_all(descriptor: int, value: bytes) -> None:
    offset = 0
    while offset < len(value):
        written = os.write(descriptor, value[offset:])
        if written <= 0:
            raise OSError("short write")
        offset += written


def _write_copy(
    path: Path, value: bytes, owner: tuple[int, int], logical_name: str
) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o400)
    try:
        _write_all(descriptor, value)
        os.fchown(descriptor, owner[0], owner[1])
        os.fchmod(descriptor, 0o400)
        os.fsync(descriptor)
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise RuntimeSecretsError(f"runtime copy {logical_name} is not a regular file")
        if _mode(metadata) != 0o400:
            raise RuntimeSecretsError(f"runtime copy {logical_name} mode violates policy")
        if (metadata.st_uid, metadata.st_gid) != owner:
            raise RuntimeSecretsError(f"runtime copy {logical_name} owner violates policy")
        if metadata.st_size == 0:
            raise RuntimeSecretsError(f"runtime copy {logical_name} violates non-empty policy")
    finally:
        os.close(descriptor)


def _require_runtime_root(runtime_root: Path) -> None:
    metadata = _lstat(runtime_root, "runtime root")
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise RuntimeSecretsError("runtime root must be a non-symlink directory")
    if _mode(metadata) != 0o700:
        raise RuntimeSecretsError("runtime root mode violates policy")


def _validated_generation_path(runtime_root: Path, target: str) -> Path:
    if Path(target).is_absolute():
        raise RuntimeSecretsError("generation target must be relative")
    name = target.removeprefix("generations/")
    if target != f"generations/{name}" or not _GENERATION_NAME_PATTERN.fullmatch(name):
        raise RuntimeSecretsError("generation target is not canonical")

    generations_root = runtime_root / "generations"
    generations_metadata = _lstat(generations_root, "generation root")
    if not stat.S_ISDIR(generations_metadata.st_mode) or stat.S_ISLNK(
        generations_metadata.st_mode
    ):
        raise RuntimeSecretsError("generation root must be a non-symlink directory")
    if _mode(generations_metadata) != 0o700:
        raise RuntimeSecretsError("generation root mode violates policy")

    generation = generations_root / name
    if generation.parent != generations_root:
        raise RuntimeSecretsError("generation target escapes the generation root")
    generation_metadata = _lstat(generation, "current generation")
    if not stat.S_ISDIR(generation_metadata.st_mode) or stat.S_ISLNK(
        generation_metadata.st_mode
    ):
        raise RuntimeSecretsError("current generation must be a non-symlink directory")
    return generation


def _relative_current_target(runtime_root: Path) -> str | None:
    current = runtime_root / "current"
    try:
        metadata = current.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RuntimeSecretsError("current runtime pointer cannot be inspected") from exc
    if not stat.S_ISLNK(metadata.st_mode):
        raise RuntimeSecretsError("current runtime pointer must be a symbolic link")
    target = os.readlink(current)
    _validated_generation_path(runtime_root, target)
    return target


def _remove_generation(path: Path, generations_root: Path) -> None:
    if path.parent != generations_root:
        raise RuntimeSecretsError("generation cleanup escaped the runtime root")
    metadata = _lstat(path, "runtime generation")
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
        _fsync_directory(runtime_root)
        return
    rollback = runtime_root / f".current-rollback-{secrets.token_hex(8)}"
    os.symlink(old_target, rollback)
    try:
        os.replace(rollback, current)
        _fsync_directory(runtime_root)
    finally:
        with contextlib.suppress(FileNotFoundError):
            rollback.unlink()


def _verify_service_inventory(generation: Path) -> None:
    for service, expected_names in _SERVICE_SECRET_NAMES.items():
        service_dir = generation / service
        actual_names = {path.name for path in service_dir.iterdir()}
        if actual_names != expected_names:
            raise RuntimeSecretsError(f"runtime {service} inventory violates policy")


def _read_runtime_copy(path: Path, logical_name: str) -> bytes:
    metadata = _lstat(path, f"runtime copy {logical_name}")
    if (
        not stat.S_ISREG(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or _mode(metadata) != 0o400
    ):
        raise RuntimeSecretsError(f"runtime copy {logical_name} violates revoked policy")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise RuntimeSecretsError(
            f"runtime copy {logical_name} violates revoked policy"
        ) from exc
    try:
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino)
            or _mode(opened) != 0o400
        ):
            raise RuntimeSecretsError(
                f"runtime copy {logical_name} violates revoked policy"
            )
        value = os.read(descriptor, len(VENDOR_REVOCATION_TOMBSTONE) + 1)
    except OSError as exc:
        raise RuntimeSecretsError(
            f"runtime copy {logical_name} violates revoked policy"
        ) from exc
    finally:
        os.close(descriptor)
    return value


def verify_vendor_revoked(*, runtime_root: Path) -> None:
    """验证 current generation 只携带固定厂商撤销 tombstone。"""

    runtime_root = Path(runtime_root)
    _require_runtime_root(runtime_root)
    with _runtime_lock(runtime_root):
        target = _relative_current_target(runtime_root)
        if target is None:
            raise RuntimeSecretsError("runtime vendor credentials are not revoked")
        generation = _validated_generation_path(runtime_root, target)
        generation_metadata = _lstat(generation, "current generation")
        if _mode(generation_metadata) != 0o700:
            raise RuntimeSecretsError("runtime vendor credentials are not revoked")
        _verify_service_inventory(generation)
        for service in _SERVICE_SECRET_NAMES:
            service_dir = generation / service
            service_metadata = _lstat(service_dir, f"runtime {service}")
            if (
                not stat.S_ISDIR(service_metadata.st_mode)
                or stat.S_ISLNK(service_metadata.st_mode)
                or _mode(service_metadata) != 0o700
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
    _require_runtime_root(runtime_root)
    with _runtime_lock(runtime_root):
        target = _relative_current_target(runtime_root)
        if target is None:
            raise RuntimeSecretsError("runtime stale generation cleanup is incomplete")
        current = _validated_generation_path(runtime_root, target)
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
    _require_runtime_root(runtime_root)
    with _runtime_lock(runtime_root):
        target = _relative_current_target(runtime_root)
        if target is None:
            raise RuntimeSecretsError("current generation is not available")
        return target


def activate(*, runtime_root: Path, target: str) -> None:
    """持锁原子激活已存在且位于 generations 根下的 generation。"""

    runtime_root = Path(runtime_root)
    _require_runtime_root(runtime_root)
    with _runtime_lock(runtime_root):
        if _relative_current_target(runtime_root) is None:
            raise RuntimeSecretsError("current generation is not available")
        _validated_generation_path(runtime_root, target)
        pointer_temp = runtime_root / f".current-activate-{secrets.token_hex(8)}"
        try:
            os.symlink(target, pointer_temp)
            os.replace(pointer_temp, runtime_root / "current")
            _fsync_directory(runtime_root)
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
    with _runtime_lock(runtime_root):
        generations_root = runtime_root / "generations"
        try:
            generations_metadata = generations_root.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(generations_metadata.st_mode) or stat.S_ISLNK(
            generations_metadata.st_mode
        ):
            raise RuntimeSecretsError("generation root must be a non-symlink directory")
        if _mode(generations_metadata) != 0o700:
            raise RuntimeSecretsError("generation root mode violates policy")

        current_target_value = _relative_current_target(runtime_root)
        current_path = (
            runtime_root / current_target_value
            if current_target_value is not None
            else None
        )
        if remove_all and current_target_value is not None:
            try:
                (runtime_root / "current").unlink()
                _fsync_directory(runtime_root)
            except OSError as exc:
                raise RuntimeSecretsError("current runtime pointer cleanup failed") from exc
        entries = list(generations_root.iterdir())
        for entry in entries:
            if not remove_all and entry == current_path:
                continue
            _remove_generation(entry, generations_root)
        _fsync_directory(generations_root)
        _fsync_directory(runtime_root)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Prepare least-privilege runtime secrets")
    subparsers = parser.add_subparsers(dest="command", required=True)

    prepare_parser = subparsers.add_parser("prepare")
    prepare_parser.add_argument("--source-dir", type=Path, required=True)
    prepare_parser.add_argument("--runtime-root", type=Path, required=True)
    prepare_parser.add_argument(
        "--mode", choices=("production", "development"), default="production"
    )

    revoke_parser = subparsers.add_parser("revoke-vendor")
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
