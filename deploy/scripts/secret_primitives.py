"""部署与密钥脚本共用的纯标准库密码学、权威清单与防符号链接文件系统原语。"""

from __future__ import annotations

import base64
import binascii
import contextlib
import fcntl
import os
import re
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Final, Literal

RING_SLOTS: Final[tuple[str, ...]] = (
    "data_aes_key",
    "data_hmac_key",
    "api_key_pepper_key",
    "jwt_secret",
)
AUDIT_SLOTS: Final[tuple[str, ...]] = (
    "audit_context_key",
    "audit_system_api_context_key",
    "audit_system_realtime_context_key",
    "audit_system_bulk_context_key",
)
ALERT_X25519_SLOTS: Final[tuple[str, str]] = (
    "alert_credential_private_key",
    "alert_credential_public_key",
)
SCRAPE_SLOT: Final = "metrics_scrape_token"
DIRECTORY_BIND_SLOT: Final = "ldap_bind_password"
REDIS_PEM_SLOT: Final = "redis_tls_server_key"
BACKUP_ARCHIVE_SLOT: Final = "sms-backup-passphrase"
VENDOR_SLOTS: Final[frozenset[str]] = frozenset(
    {"vendor_secret_name", "vendor_secret_key"}
)
VENDOR_REVOCATION_TOMBSTONE: Final = b"!"
DB_ROLE_SLOTS: Final[tuple[str, ...]] = (
    "db_owner_password",
    "db_auth_password",
    "db_accept_password",
    "db_send_password",
    "db_callback_password",
    "db_export_password",
    "db_scheduler_password",
    "db_metrics_password",
)
BROKER_ROOT_SLOT: Final = "redis_broker_password"
CONTROL_ROOT_SLOT: Final = "redis_control_password"
REDIS_ACL_SLOTS: Final[tuple[str, ...]] = (
    BROKER_ROOT_SLOT,
    "redis_auth_password",
    CONTROL_ROOT_SLOT,
)
INTERNAL_SLOTS: Final[tuple[str, ...]] = (
    *RING_SLOTS,
    *AUDIT_SLOTS,
    *ALERT_X25519_SLOTS,
    SCRAPE_SLOT,
    *DB_ROLE_SLOTS,
    *REDIS_ACL_SLOTS,
)
EXTERNAL_SLOTS: Final[frozenset[str]] = frozenset(
    {
        *VENDOR_SLOTS,
        DIRECTORY_BIND_SLOT,
        REDIS_PEM_SLOT,
    }
)
CANONICAL_SLOTS: Final[frozenset[str]] = frozenset(INTERNAL_SLOTS) | EXTERNAL_SLOTS

BROKER_ROLES: Final[tuple[str, ...]] = (
    "realtime",
    "report",
    "bulk",
    "callback",
    "beat",
    "dispatcher",
    "channel",
)
# 旧的 26 个权威槽位与键环格式保持不变。D132 有独立的增量与派生清单。
NOTIFY_SOURCE_SLOTS: Final[frozenset[str]] = frozenset({
    "db_channel_password", "host_intent_verify_pubkeys", "api_host_ingress_private_key",
    "channel_endpoint_public_key", "channel_endpoint_private_key",
    "notify_credential_pepper", "notify_plan_binding_key", "notify_cursor_key",
    "channel_wecom_credentials", "channel_smtp_credentials",
})
CONTROL_ACL_NAME: Final = "redis_control_channel.acl"
CONTROL_DERIVED_SLOTS: Final = frozenset({
    "redis_control_channel_ctrl_password", "redis_control_channel_loader_password",
})
REDIS_DOMAINS: Final = ("auth", "control", "broker")
RELOAD_HASH_FILES: Final = frozenset(f"redis_{name}_reload.acl" for name in REDIS_DOMAINS)
RELOAD_HOST_FILES: Final = frozenset(f"redis_{name}_reload_key" for name in REDIS_DOMAINS)
BROKER_DERIVED_SLOTS: Final[frozenset[str]] = frozenset(
    f"redis_broker_{role}_password" for role in BROKER_ROLES
)
BROKER_ACL_NAME: Final = "redis_broker_users.acl"
DEV_ONLY_SLOTS: Final[frozenset[str]] = frozenset({"dev-apikeys.txt"})

MAX_SECRET_BYTES: Final = 1024 * 1024
GENERATION_NAME_PATTERN: Final = re.compile(r"generation-[0-9a-f]{32}\Z")
SERVICE_PASSWORD_PATTERN: Final = re.compile(rb"[A-Za-z0-9_+/=-]{32,128}\Z")
PKCS8_PEM_BEGIN: Final = b"-----" + b"BEGIN " + b"PRIVATE " + b"KEY-----\n"
PKCS8_PEM_END: Final = b"\n-----" + b"END " + b"PRIVATE " + b"KEY-----"

PathSafetyStatus = Literal["ok", "not_normalized", "symlink_ancestor"]


class RuntimeSecretsError(RuntimeError):
    """运行密钥准备或契约校验未满足安全策略。"""


class LockFileNotRegularError(OSError):
    """锁文件路径不是普通文件。"""


def stat_mode(metadata: os.stat_result) -> int:
    """提取文件或目录的低 12 位权限位。"""

    return stat.S_IMODE(metadata.st_mode)


def lstat_required(path: Path, label: str) -> os.stat_result:
    """不跟随符号链接读取路径元数据，失败统一抛出 RuntimeSecretsError。"""

    try:
        return path.lstat()
    except OSError as exc:
        raise RuntimeSecretsError(f"{label} is unavailable") from exc


def lstat_optional(path: Path) -> os.stat_result | None:
    """不跟随符号链接读取可选路径元数据，不存在返回 None。"""

    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def inspect_safe_absolute_path(path: Path) -> PathSafetyStatus:
    """校验规范化绝对路径，并确认非系统顶级祖先目录不含符号链接。"""

    if not path.is_absolute() or ".." in path.parts:
        return "not_normalized"
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        if len(current.parts) >= 3:
            ancestor = lstat_optional(current)
            if ancestor is not None and stat.S_ISLNK(ancestor.st_mode):
                return "symlink_ancestor"
    return "ok"


def x25519_public(private_value: bytes) -> bytes:
    """纯标准库 RFC 7748 X25519 标量乘，从 32 字节私钥派生公钥。"""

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


def decode_base64_key_32(value: bytes, label: str) -> bytes:
    """严格解码 Base64 编码的 32 字节对称或非对称密钥。"""

    try:
        decoded = base64.b64decode(value.strip(), validate=True)
    except (binascii.Error, ValueError) as error:
        raise RuntimeSecretsError(f"{label} is invalid") from error
    if len(decoded) != 32:
        raise RuntimeSecretsError(f"{label} is invalid")
    return decoded


def validate_pkcs8_pem_private_key(value: bytes) -> None:
    """生产 Redis TLS 私钥必须是无口令 PKCS#8 PEM；具体配对由启动预检复验。"""

    stripped = value.strip()
    if (
        len(stripped) > 64 * 1024
        or not stripped.startswith(PKCS8_PEM_BEGIN)
        or not stripped.endswith(PKCS8_PEM_END)
        or b"\x00" in stripped
    ):
        raise RuntimeSecretsError("redis TLS server key must be unencrypted PKCS#8 PEM")


def fsync_directory(path: Path) -> None:
    """以 O_DIRECTORY | O_NOFOLLOW 打开目录并刷盘，确保原子重命名或链接持久化。"""

    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_all_bytes(descriptor: int, value: bytes) -> None:
    """循环向文件描述符写入完整字节串，短写零字节时立即报错。"""

    offset = 0
    while offset < len(value):
        written = os.write(descriptor, value[offset:])
        if written <= 0:
            raise OSError("short write")
        offset += written


def acquire_exclusive_lock(
    lock_path: Path,
    *,
    owner: tuple[int, int] | None = None,
) -> int:
    """以 O_NOFOLLOW 打开 0600 普通锁文件并获取非阻塞排他 flock。"""

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(lock_path, flags, 0o600)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise LockFileNotRegularError("lock target must be a regular file")
        os.fchmod(descriptor, 0o600)
        if owner is not None and os.geteuid() == 0:
            os.fchown(descriptor, owner[0], owner[1])
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def release_exclusive_lock(descriptor: int) -> None:
    """释放 flock 并关闭锁文件描述符。"""

    with contextlib.suppress(OSError):
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    os.close(descriptor)


def read_pinned_regular_file(
    path: Path,
    *,
    require_single_link: bool = False,
    label: str,
    expected_mode: int,
    maximum_bytes: int,
    expected_owner: tuple[int, int] | None = None,
) -> bytes:
    """以 O_NOFOLLOW FD 固定读取非空普通文件，复核权限、属主、inode 与大小上界。"""

    metadata = lstat_required(path, label)
    if not stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise RuntimeSecretsError(f"{label} must be a non-symlink regular file")
    if stat_mode(metadata) != expected_mode:
        raise RuntimeSecretsError(f"{label} mode must be {expected_mode:04o}")
    if expected_owner is not None and (metadata.st_uid, metadata.st_gid) != expected_owner:
        raise RuntimeSecretsError(f"{label} owner must match the production contract")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise RuntimeSecretsError(f"{label} cannot be opened safely") from exc
    try:
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or (require_single_link and (opened.st_nlink != 1 or metadata.st_nlink != 1))
            or (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino)
            or stat_mode(opened) != expected_mode
            or (expected_owner is not None and (opened.st_uid, opened.st_gid) != expected_owner)
        ):
            raise RuntimeSecretsError(f"{label} changed during validation")
        value = bytearray()
        while len(value) <= maximum_bytes:
            chunk = os.read(descriptor, min(65536, maximum_bytes + 1 - len(value)))
            if not chunk:
                break
            value.extend(chunk)
        if not value:
            raise RuntimeSecretsError(f"{label} violates non-empty policy")
        if len(value) > maximum_bytes:
            raise RuntimeSecretsError(f"{label} violates bounded-size policy")
        if require_single_link and os.fstat(descriptor).st_nlink != 1:
            raise RuntimeSecretsError(f"{label} changed during read")
        return bytes(value)
    except OSError as exc:
        raise RuntimeSecretsError(f"{label} could not be validated") from exc
    finally:
        os.close(descriptor)


def validate_canonical_source_inventory(
    source_dir: Path,
    mode: str,
    *,
    production_owner: tuple[int, int] = (0, 0),
) -> None:
    """校验权威密钥目录权限、属主及 26 件标准文件名集合。"""

    metadata = lstat_required(source_dir, "source directory")
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise RuntimeSecretsError("source directory must be a non-symlink directory")
    if stat_mode(metadata) != 0o700:
        raise RuntimeSecretsError("source directory mode must be 0700")
    if mode == "production" and (metadata.st_uid, metadata.st_gid) != production_owner:
        raise RuntimeSecretsError("production source directory owner must be root:root")
    try:
        names = {path.name for path in source_dir.iterdir()}
    except OSError as exc:
        raise RuntimeSecretsError("source directory inventory cannot be read") from exc
    allowed = set(CANONICAL_SLOTS)
    if names & NOTIFY_SOURCE_SLOTS:
        if not names >= NOTIFY_SOURCE_SLOTS:
            raise RuntimeSecretsError("incomplete notification credential inventory")
        allowed |= NOTIFY_SOURCE_SLOTS
    if mode != "production":
        allowed |= DEV_ONLY_SLOTS
    if not CANONICAL_SLOTS.issubset(names) or not names.issubset(allowed):
        raise RuntimeSecretsError("source directory inventory violates policy")


def require_runtime_root(runtime_root: Path) -> None:
    """校验运行密钥根目录为非符号链接 0700 目录。"""

    metadata = lstat_required(runtime_root, "runtime root")
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise RuntimeSecretsError("runtime root must be a non-symlink directory")
    if stat_mode(metadata) != 0o700:
        raise RuntimeSecretsError("runtime root mode violates policy")


@contextlib.contextmanager
def runtime_lock(runtime_root: Path) -> Iterator[None]:
    """在 runtime_root/prepare.lock 上持有非阻塞排他锁，并将底层 I/O 映射为契约异常。"""

    try:
        descriptor = acquire_exclusive_lock(runtime_root / "prepare.lock")
    except BlockingIOError as exc:
        raise RuntimeSecretsError("runtime lock is already held") from exc
    except LockFileNotRegularError as exc:
        raise RuntimeSecretsError("runtime lock must be a regular file") from exc
    except OSError as exc:
        raise RuntimeSecretsError("runtime lock cannot be opened safely") from exc
    try:
        yield
    except OSError as exc:
        raise RuntimeSecretsError("runtime lock operation failed") from exc
    finally:
        release_exclusive_lock(descriptor)


def validated_generation_path(runtime_root: Path, target: str) -> Path:
    """校验相对 generation 指针不越界且目标为非符号链接目录。"""

    if Path(target).is_absolute():
        raise RuntimeSecretsError("generation target must be relative")
    name = target.removeprefix("generations/")
    if target != f"generations/{name}" or not GENERATION_NAME_PATTERN.fullmatch(name):
        raise RuntimeSecretsError("generation target is not canonical")

    generations_root = runtime_root / "generations"
    generations_metadata = lstat_required(generations_root, "generation root")
    if not stat.S_ISDIR(generations_metadata.st_mode) or stat.S_ISLNK(
        generations_metadata.st_mode
    ):
        raise RuntimeSecretsError("generation root must be a non-symlink directory")
    if stat_mode(generations_metadata) != 0o700:
        raise RuntimeSecretsError("generation root mode violates policy")

    generation = generations_root / name
    if generation.parent != generations_root:
        raise RuntimeSecretsError("generation target escapes the generation root")
    generation_metadata = lstat_required(generation, "current generation")
    if not stat.S_ISDIR(generation_metadata.st_mode) or stat.S_ISLNK(
        generation_metadata.st_mode
    ):
        raise RuntimeSecretsError("current generation must be a non-symlink directory")
    return generation


def relative_current_target(runtime_root: Path) -> str | None:
    """读取并校验 runtime_root/current 相对符号链接目标；未初始化返回 None。"""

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
    validated_generation_path(runtime_root, target)
    return target
