#!/usr/bin/env python3
"""生产 26 件权威 Secret 零泄漏自动化引导器。

仅依赖 Python 3.12 标准库与同目录密钥契约模块，支持 plan/status、init-internal、
import-external 与 verify 子命令。任何 CLI 输出、异常消息与状态回执均严禁包含
secret 明文、字节长度、前缀、哈希或摘要。
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import secrets
import stat
import sys
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, TextIO

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from prepare_runtime_secrets import validate_source  # noqa: E402
from restore_drill import read_root_generation_id_file  # noqa: E402
from secret_primitives import (  # noqa: E402
    ALERT_X25519_SLOTS,
    AUDIT_SLOTS,
    BACKUP_ARCHIVE_SLOT,
    CANONICAL_SLOTS,
    DB_ROLE_SLOTS,
    DIRECTORY_BIND_SLOT,
    EXTERNAL_SLOTS,
    INTERNAL_SLOTS,
    MAX_SECRET_BYTES,
    NOTIFY_SOURCE_SLOTS,
    REDIS_ACL_SLOTS,
    REDIS_PEM_SLOT,
    RING_SLOTS,
    SCRAPE_SLOT,
    LockFileNotRegularError,
    RuntimeSecretsError,
    acquire_exclusive_lock,
    decode_base64_key_32,
    fsync_directory,
    inspect_safe_absolute_path,
    lstat_optional,
    read_pinned_regular_file,
    release_exclusive_lock,
    stat_mode,
    validate_pkcs8_pem_private_key,
    write_all_bytes,
    x25519_public,
)

DEFAULT_AUTHORITY_DIR: Final = Path("/etc/sms-platform/secrets")
DEFAULT_BACKUP_SECRETS_DIR: Final = Path("/etc/sms-platform/backup-secrets")
DEFAULT_ETC_DIR: Final = Path("/etc/sms-platform")

LOCK_FILE_NAME: Final = ".authority-secrets-bootstrap.lock"
RECEIPT_FILE_NAME: Final = "authority-secrets-bootstrap.json"
_RECOVERY_GEN_SLOT: Final = "recovery-crypto-generation-id"
_BACKUP_GEN_SLOT: Final = "generation-id"
RECEIPT_SCHEMA_VERSION: Final = 1
MAX_RECEIPT_BYTES: Final = 64 * 1024
MIN_BACKUP_PASSPHRASE_BYTES: Final = 16

__all__ = [
    "AUDIT_SECRET_NAMES",
    "BACKUP_PASSPHRASE_FILE_NAME",
    "DATABASE_PASSWORD_NAMES",
    "DEFAULT_AUTHORITY_DIR",
    "DEFAULT_BACKUP_SECRETS_DIR",
    "DEFAULT_ETC_DIR",
    "EXTERNAL_SECRET_NAMES",
    "INTERNAL_SECRET_NAMES",
    "KEYRING_SECRET_NAMES",
    "LOCK_FILE_NAME",
    "MAX_RECEIPT_BYTES",
    "MIN_BACKUP_PASSPHRASE_BYTES",
    "RECEIPT_FILE_NAME",
    "RECEIPT_SCHEMA_VERSION",
    "REDIS_PASSWORD_NAMES",
    "AuthoritySecretsBootstrapError",
    "BootstrapAction",
    "BootstrapPaths",
    "LdapBindMode",
    "import_external",
    "init_internal",
    "main",
    "plan",
    "verify",
]

LdapBindMode = Literal["absent", "external", "placeholder_disabled"]
BootstrapAction = Literal["plan", "status", "init-internal", "import-external", "verify"]


class AuthoritySecretsBootstrapError(RuntimeError):
    """权威密钥引导操作未满足零泄漏与失败关闭安全约束。"""


@dataclass(frozen=True, slots=True)
class BootstrapPaths:
    """权威密钥、备份凭据与控制面目录集合。"""

    authority_dir: Path = DEFAULT_AUTHORITY_DIR
    backup_secrets_dir: Path = DEFAULT_BACKUP_SECRETS_DIR
    etc_dir: Path = DEFAULT_ETC_DIR

    @property
    def receipt_path(self) -> Path:
        return self.etc_dir / RECEIPT_FILE_NAME

    @property
    def recovery_generation_path(self) -> Path:
        return self.etc_dir / _RECOVERY_GEN_SLOT

    @property
    def backup_passphrase_path(self) -> Path:
        return self.backup_secrets_dir / BACKUP_ARCHIVE_SLOT

    @property
    def backup_generation_path(self) -> Path:
        return self.backup_secrets_dir / _BACKUP_GEN_SLOT


def _lstat_optional(path: Path, label: str) -> os.stat_result | None:
    try:
        return lstat_optional(path)
    except OSError as exc:
        raise AuthoritySecretsBootstrapError(f"{label} cannot be inspected") from exc


def _resolve_expected_owner(*, allow_current_owner: bool, mutating: bool) -> tuple[int, int]:
    """解析目录与文件的期望属主；生产修改动作默认强制 root:root。"""

    if allow_current_owner:
        return (os.geteuid(), os.getegid())
    if mutating and (os.geteuid() != 0 or os.getegid() != 0):
        raise AuthoritySecretsBootstrapError(
            "root:root execution is required unless --allow-current-owner is set"
        )
    return (0, 0)


def _ensure_dir(
    directory: Path, owner: tuple[int, int], label: str, *, strict_0700: bool, create: bool,
) -> bool:
    """校验无符号链接祖先及目录权限/属主，按需创建目录。"""

    try:
        safety = inspect_safe_absolute_path(directory)
    except OSError as exc:
        raise AuthoritySecretsBootstrapError(f"{label} cannot be inspected") from exc
    if safety == "not_normalized":
        raise AuthoritySecretsBootstrapError(f"{label} must be a normalized absolute path")
    if safety == "symlink_ancestor":
        raise AuthoritySecretsBootstrapError(f"{label} must not traverse symlinks")
    if _lstat_optional(directory, label) is None:
        if not create:
            return False
        try:
            directory.mkdir(mode=0o700 if strict_0700 else 0o755, parents=True, exist_ok=True)
        except OSError as exc:
            raise AuthoritySecretsBootstrapError(f"{label} cannot be created") from exc
    metadata = _lstat_optional(directory, label)
    if metadata is None or not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise AuthoritySecretsBootstrapError(f"{label} must be a non-symlink directory")
    mode = stat_mode(metadata)
    if (strict_0700 and mode != 0o700) or (not strict_0700 and (mode & 0o022) != 0):
        raise AuthoritySecretsBootstrapError(f"{label} mode violates policy")
    if (metadata.st_uid, metadata.st_gid) != owner:
        raise AuthoritySecretsBootstrapError(f"{label} owner violates policy")
    return True


@contextlib.contextmanager
def _bootstrap_lock(paths: BootstrapPaths, owner: tuple[int, int]) -> Iterator[None]:
    """在 etc_dir 上持有非阻塞排他锁；绝不在权威 secrets 目录内放置锁文件。"""

    _ensure_dir(paths.etc_dir, owner, "etc directory", strict_0700=False, create=True)
    try:
        descriptor = acquire_exclusive_lock(paths.etc_dir / LOCK_FILE_NAME, owner=owner)
    except BlockingIOError as exc:
        raise AuthoritySecretsBootstrapError("bootstrap lock is already held") from exc
    except LockFileNotRegularError as exc:
        raise AuthoritySecretsBootstrapError("bootstrap lock must be a regular file") from exc
    except OSError as exc:
        raise AuthoritySecretsBootstrapError("bootstrap lock cannot be opened safely") from exc
    try:
        yield
    except OSError as exc:
        raise AuthoritySecretsBootstrapError("bootstrap lock operation failed") from exc
    finally:
        release_exclusive_lock(descriptor)


def _read_existing_secret(path: Path, name: str, owner: tuple[int, int]) -> bytes | None:
    if _lstat_optional(path, f"secret {name}") is None:
        return None
    try:
        return read_pinned_regular_file(
            path,
            label=f"secret {name}",
            expected_mode=0o600,
            maximum_bytes=MAX_SECRET_BYTES,
            expected_owner=owner,
        )
    except RuntimeSecretsError as exc:
        raise AuthoritySecretsBootstrapError(str(exc)) from exc


def _decode_key_32(raw_value: bytes, label: str) -> bytes:
    try:
        return decode_base64_key_32(raw_value, label)
    except RuntimeSecretsError as exc:
        raise AuthoritySecretsBootstrapError(str(exc)) from exc


def _verify_generation_id_file(path: Path, owner: tuple[int, int], label: str) -> None:
    try:
        _ = read_root_generation_id_file(path, expected_uid=owner[0], expected_gid=owner[1])
    except ValueError as exc:
        raise AuthoritySecretsBootstrapError(f"{label} is invalid") from exc


def _read_existing_backup_passphrase(path: Path, owner: tuple[int, int]) -> bytes | None:
    raw = _read_existing_secret(path, BACKUP_ARCHIVE_SLOT, owner)
    if raw is None:
        return None
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AuthoritySecretsBootstrapError("backup passphrase must be valid UTF-8") from exc
    effective = decoded.rstrip("\r\n").encode("utf-8")
    if len(effective) < MIN_BACKUP_PASSPHRASE_BYTES:
        raise AuthoritySecretsBootstrapError(
            f"backup passphrase must be at least {MIN_BACKUP_PASSPHRASE_BYTES} UTF-8 bytes"
        )
    return raw


def _install_secret(
    target_path: Path, name: str, payload: bytes, owner: tuple[int, int], *, replace: bool = False,
) -> Literal["created", "replaced", "skipped_existing"]:
    """通过同目录 0600 隐藏临时文件实现防覆盖硬链接或显式原子替换。"""

    if not replace and _read_existing_secret(target_path, name, owner) is not None:
        return "skipped_existing"
    existing = _lstat_optional(target_path, f"secret {name}")
    if existing is not None and (
        not stat.S_ISREG(existing.st_mode) or stat.S_ISLNK(existing.st_mode)
    ):
        raise AuthoritySecretsBootstrapError(f"secret {name} must be a regular file")
    if not payload:
        raise AuthoritySecretsBootstrapError(f"generated {name} must not be empty")

    directory = target_path.parent
    temp_path = directory / f".tmp-{name}-{secrets.token_hex(8)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(temp_path, flags, 0o600)
    except OSError as exc:
        raise AuthoritySecretsBootstrapError(f"staged {name} cannot be created") from exc
    try:
        try:
            write_all_bytes(descriptor, payload)
            if os.geteuid() == 0:
                os.fchown(descriptor, owner[0], owner[1])
            os.fchmod(descriptor, 0o600)
            os.fsync(descriptor)
            opened = os.fstat(descriptor)
        except OSError as exc:
            raise AuthoritySecretsBootstrapError(f"staged {name} write failed") from exc
        finally:
            os.close(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or stat_mode(opened) != 0o600
            or (opened.st_uid, opened.st_gid) != owner
        ):
            raise AuthoritySecretsBootstrapError(f"staged {name} metadata violates policy")
        if replace:
            try:
                os.replace(temp_path, target_path)
            except OSError as exc:
                raise AuthoritySecretsBootstrapError(f"secret {name} replace failed") from exc
            fsync_directory(directory)
            return "replaced"
        try:
            os.link(temp_path, target_path)
        except FileExistsError:
            _ = _read_existing_secret(target_path, name, owner)
            return "skipped_existing"
        except OSError as exc:
            raise AuthoritySecretsBootstrapError(f"secret {name} link failed") from exc
        fsync_directory(directory)
        return "created"
    finally:
        with contextlib.suppress(FileNotFoundError):
            temp_path.unlink()


def _wipe_and_unlink_staging_file(path: Path, name: str) -> None:
    """用零字节全量覆写暂存源文件并刷盘后删除。"""

    metadata = _lstat_optional(path, f"staging {name}")
    if metadata is None or not stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise AuthoritySecretsBootstrapError(f"staging {name} changed before cleanup")
    try:
        descriptor = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise AuthoritySecretsBootstrapError(f"staging {name} cannot be opened") from exc
    try:
        opened = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino):
            raise AuthoritySecretsBootstrapError(f"staging {name} inode changed")
        remaining = opened.st_size
        os.lseek(descriptor, 0, os.SEEK_SET)
        zero_chunk = b"\x00" * min(65536, max(1, remaining))
        while remaining > 0:
            step = min(len(zero_chunk), remaining)
            write_all_bytes(descriptor, zero_chunk[:step])
            remaining -= step
        os.fsync(descriptor)
    except OSError as exc:
        raise AuthoritySecretsBootstrapError(f"staging {name} zeroization failed") from exc
    finally:
        os.close(descriptor)
    try:
        path.unlink()
        fsync_directory(path.parent)
    except OSError as exc:
        raise AuthoritySecretsBootstrapError(f"staging {name} unlink failed") from exc


def _new_keyring_json() -> bytes:
    encoded = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    return json.dumps(
        {"active_version": 1, "keys": {"1": encoded}}, sort_keys=True, separators=(",", ":"),
    ).encode("ascii")


def _new_distinct_secret(raw_bytes: int, *, urlsafe: bool, existing: Sequence[bytes]) -> bytes:
    encoder = base64.urlsafe_b64encode if urlsafe else base64.b64encode
    candidate = encoder(secrets.token_bytes(raw_bytes))
    while any(secrets.compare_digest(candidate.strip(), item.strip()) for item in existing):
        candidate = encoder(secrets.token_bytes(raw_bytes))
    return candidate


def _load_receipt_ldap_mode(
    receipt_path: Path, owner: tuple[int, int],
) -> LdapBindMode | None:
    if _lstat_optional(receipt_path, "bootstrap receipt") is None:
        return None
    try:
        raw = read_pinned_regular_file(
            receipt_path,
            label="bootstrap receipt",
            expected_mode=0o600,
            maximum_bytes=MAX_RECEIPT_BYTES,
            expected_owner=owner,
        )
    except (RuntimeSecretsError, OSError) as exc:
        raise AuthoritySecretsBootstrapError("bootstrap receipt violates file policy") from exc
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AuthoritySecretsBootstrapError("bootstrap receipt contains invalid JSON") from exc
    if not isinstance(decoded, dict):
        raise AuthoritySecretsBootstrapError("bootstrap receipt must be a JSON object")
    mode = decoded.get("ldap_bind_mode")
    return mode if mode in ("absent", "external", "placeholder_disabled") else None


def _current_ldap_mode(
    paths: BootstrapPaths, *, ldap_present: bool, owner: tuple[int, int],
) -> LdapBindMode:
    prior = _load_receipt_ldap_mode(paths.receipt_path, owner)
    if not ldap_present:
        return "absent"
    return "placeholder_disabled" if prior == "placeholder_disabled" else "external"


def _write_receipt(receipt_path: Path, *, mode: LdapBindMode, owner: tuple[int, int]) -> None:
    doc = {
        "ldap_bind_mode": mode,
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "updated_at": datetime.now(UTC).isoformat(),
    }
    payload = (json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    _install_secret(receipt_path, RECEIPT_FILE_NAME, payload, owner, replace=True)


def plan(
    paths: BootstrapPaths,
    *,
    allow_current_owner: bool = False,
    action: Literal["plan", "status"] = "plan",
) -> dict[str, object]:
    """只读输出权威密钥与辅助代次文件的完备性计划摘要。"""

    owner = _resolve_expected_owner(allow_current_owner=allow_current_owner, mutating=False)
    auth_exists = _ensure_dir(
        paths.authority_dir, owner, "authority secrets directory", strict_0700=True, create=False,
    )
    bak_exists = _ensure_dir(
        paths.backup_secrets_dir, owner, "backup secrets directory", strict_0700=True, create=False,
    )
    existing: set[str] = set()
    if auth_exists:
        for entry in sorted(paths.authority_dir.iterdir(), key=lambda item: item.name):
            if entry.name not in CANONICAL_SLOTS | NOTIFY_SOURCE_SLOTS:
                raise AuthoritySecretsBootstrapError("authority directory has unexpected entry")
            _ = _read_existing_secret(entry, entry.name, owner)
            existing.add(entry.name)

    present_in = sorted(slot for slot in INTERNAL_SLOTS if slot in existing)
    missing_in = sorted(slot for slot in INTERNAL_SLOTS if slot not in existing)
    present_ex = sorted(slot for slot in EXTERNAL_SLOTS if slot in existing)
    missing_ex = sorted(slot for slot in EXTERNAL_SLOTS if slot not in existing)

    archive_ok = False
    backup_gen_ok = False
    if bak_exists:
        archive_ok = (
            _read_existing_backup_passphrase(paths.backup_passphrase_path, owner)
            is not None
        )
        if _lstat_optional(paths.backup_generation_path, _BACKUP_GEN_SLOT) is not None:
            _verify_generation_id_file(paths.backup_generation_path, owner, "backup generation id")
            backup_gen_ok = True

    recovery_gen_ok = False
    if _lstat_optional(paths.recovery_generation_path, _RECOVERY_GEN_SLOT) is not None:
        _verify_generation_id_file(
            paths.recovery_generation_path, owner, "recovery crypto generation id",
        )
        recovery_gen_ok = True

    complete = (
        not missing_in and not missing_ex and archive_ok and backup_gen_ok and recovery_gen_ok
    )
    return {
        "action": action,
        "backup_archive_ready": archive_ok,
        "backup_generation_id_present": backup_gen_ok,
        "ldap_bind_mode": _current_ldap_mode(
            paths, ldap_present=DIRECTORY_BIND_SLOT in existing, owner=owner,
        ),
        "missing_external": missing_ex,
        "missing_internal": missing_in,
        "present_external": present_ex,
        "present_internal": present_in,
        "recovery_generation_id_present": recovery_gen_ok,
        "status": "ready" if complete else "incomplete",
    }


def init_internal(
    paths: BootstrapPaths, *, local_auth_only: bool = False, allow_current_owner: bool = False,
) -> dict[str, object]:
    """幂等初始化 22 件内部凭据、可选本地认证 LDAP 占位值与备份代次文件。"""

    owner = _resolve_expected_owner(allow_current_owner=allow_current_owner, mutating=True)
    with _bootstrap_lock(paths, owner):
        _ensure_dir(
            paths.authority_dir, owner, "authority secrets directory",
            strict_0700=True, create=True,
        )
        _ensure_dir(
            paths.backup_secrets_dir, owner, "backup secrets directory",
            strict_0700=True, create=True,
        )
        created: list[str] = []
        skipped: list[str] = []

        def record(slot: str, outcome: str) -> None:
            (created if outcome == "created" else skipped).append(slot)

        for slot in RING_SLOTS:
            outcome = _install_secret(paths.authority_dir / slot, slot, _new_keyring_json(), owner)
            record(slot, outcome)

        for group_slots, raw_len, urlsafe, verify_32 in (
            (AUDIT_SLOTS, 32, False, True),
            (DB_ROLE_SLOTS, 36, True, False),
            (REDIS_ACL_SLOTS, 36, True, False),
        ):
            seen: list[bytes] = []
            for slot in group_slots:
                existing_val = _read_existing_secret(paths.authority_dir / slot, slot, owner)
                if existing_val is not None:
                    if verify_32:
                        _ = _decode_key_32(existing_val, f"slot {slot}")
                    seen.append(existing_val)
                    record(slot, "skipped_existing")
                else:
                    fresh = _new_distinct_secret(raw_len, urlsafe=urlsafe, existing=seen)
                    seen.append(fresh)
                    record(slot, _install_secret(paths.authority_dir / slot, slot, fresh, owner))

        priv_slot, pub_slot = ALERT_X25519_SLOTS
        priv_path = paths.authority_dir / priv_slot
        pub_path = paths.authority_dir / pub_slot
        existing_priv = _read_existing_secret(priv_path, priv_slot, owner)
        existing_pub = _read_existing_secret(pub_path, pub_slot, owner)
        if existing_priv is None and existing_pub is not None:
            raise AuthoritySecretsBootstrapError(
                "alert_credential_public_key exists without alert_credential_private_key"
            )
        if existing_priv is not None:
            expected_pub = x25519_public(_decode_key_32(existing_priv, priv_slot))
            record(priv_slot, "skipped_existing")
            if existing_pub is not None:
                if not secrets.compare_digest(
                    expected_pub, _decode_key_32(existing_pub, pub_slot),
                ):
                    raise AuthoritySecretsBootstrapError("existing alert keypair does not match")
                record(pub_slot, "skipped_existing")
            else:
                pub_b64 = base64.b64encode(expected_pub)
                record(pub_slot, _install_secret(pub_path, pub_slot, pub_b64, owner))
        else:
            fresh_priv = secrets.token_bytes(32)
            fresh_pub = x25519_public(fresh_priv)
            record(
                priv_slot,
                _install_secret(priv_path, priv_slot, base64.b64encode(fresh_priv), owner),
            )
            record(
                pub_slot,
                _install_secret(pub_path, pub_slot, base64.b64encode(fresh_pub), owner),
            )

        metrics_val = base64.urlsafe_b64encode(secrets.token_bytes(48))
        record(
            SCRAPE_SLOT,
            _install_secret(
                paths.authority_dir / SCRAPE_SLOT,
                SCRAPE_SLOT,
                metrics_val,
                owner,
            ),
        )

        ldap_target = paths.authority_dir / DIRECTORY_BIND_SLOT
        if _read_existing_secret(ldap_target, DIRECTORY_BIND_SLOT, owner) is not None:
            if local_auth_only:
                record(DIRECTORY_BIND_SLOT, "skipped_existing")
            ldap_mode = _current_ldap_mode(paths, ldap_present=True, owner=owner)
        elif local_auth_only:
            placeholder = _new_distinct_secret(36, urlsafe=True, existing=())
            record(
                DIRECTORY_BIND_SLOT,
                _install_secret(ldap_target, DIRECTORY_BIND_SLOT, placeholder, owner),
            )
            ldap_mode = "placeholder_disabled"
        else:
            ldap_mode = "absent"

        aux_created: list[str] = []
        aux_skipped: list[str] = []
        _ = _read_existing_backup_passphrase(paths.backup_passphrase_path, owner)
        for aux_path, aux_label, aux_payload in (
            (paths.recovery_generation_path, _RECOVERY_GEN_SLOT,
             f"rcg-{uuid.uuid4().hex}\n".encode("ascii")),
            (paths.backup_passphrase_path, BACKUP_ARCHIVE_SLOT,
             base64.b64encode(secrets.token_bytes(48))),
            (paths.backup_generation_path, _BACKUP_GEN_SLOT,
             f"bkg-{uuid.uuid4().hex}\n".encode("ascii")),
        ):
            outcome = _install_secret(aux_path, aux_label, aux_payload, owner)
            (aux_created if outcome == "created" else aux_skipped).append(aux_label)

        _write_receipt(paths.receipt_path, mode=ldap_mode, owner=owner)
        return {
            "action": "init-internal",
            "auxiliary_created": sorted(aux_created),
            "auxiliary_skipped_existing": sorted(aux_skipped),
            "created": sorted(created),
            "ldap_bind_mode": ldap_mode,
            "skipped_existing": sorted(skipped),
            "status": "initialized",
        }


def import_external(
    paths: BootstrapPaths,
    *,
    staging_dir: Path,
    replace_existing: bool = False,
    allow_current_owner: bool = False,
) -> dict[str, object]:
    """从 0700 暂存目录原子导入外部凭据并零字节擦除删除暂存副本。"""

    owner = _resolve_expected_owner(allow_current_owner=allow_current_owner, mutating=True)
    with _bootstrap_lock(paths, owner):
        if not _ensure_dir(
            staging_dir, owner, "external staging directory", strict_0700=True, create=False,
        ):
            raise AuthoritySecretsBootstrapError("external staging directory is unavailable")
        if staging_dir.resolve() == paths.authority_dir.resolve():
            raise AuthoritySecretsBootstrapError("staging directory must be distinct")
        entries = sorted(staging_dir.iterdir(), key=lambda item: item.name)
        if not entries:
            raise AuthoritySecretsBootstrapError("external staging directory is empty")

        staged_items: list[tuple[str, bytes]] = []
        staged_slots: set[str] = set()
        for entry in entries:
            slot = entry.name
            if slot not in EXTERNAL_SLOTS:
                raise AuthoritySecretsBootstrapError(f"staging {slot} is not allowed")
            raw_value = _read_existing_secret(entry, slot, owner)
            if raw_value is None:
                raise AuthoritySecretsBootstrapError(f"staging {slot} disappeared")
            if slot == REDIS_PEM_SLOT:
                try:
                    validate_pkcs8_pem_private_key(raw_value)
                except RuntimeSecretsError as exc:
                    raise AuthoritySecretsBootstrapError(str(exc)) from exc
            staged_items.append((slot, raw_value))
            staged_slots.add(slot)

        _ensure_dir(
            paths.authority_dir, owner, "authority secrets directory",
            strict_0700=True, create=True,
        )
        replacing: list[str] = []
        for slot, _ in staged_items:
            existing = _lstat_optional(paths.authority_dir / slot, f"slot {slot}")
            if existing is not None:
                if not stat.S_ISREG(existing.st_mode) or stat.S_ISLNK(existing.st_mode):
                    raise AuthoritySecretsBootstrapError(f"slot {slot} must be a regular file")
                if not replace_existing:
                    raise AuthoritySecretsBootstrapError(f"slot {slot} already exists")
                replacing.append(slot)

        imported: list[str] = []
        for slot, raw_value in staged_items:
            outcome = _install_secret(
                paths.authority_dir / slot, slot, raw_value, owner, replace=replace_existing,
            )
            if not replace_existing and outcome != "created":
                raise AuthoritySecretsBootstrapError(f"slot {slot} collided during import")
            _wipe_and_unlink_staging_file(staging_dir / slot, slot)
            imported.append(slot)

        ldap_present = (
            _lstat_optional(
                paths.authority_dir / DIRECTORY_BIND_SLOT, DIRECTORY_BIND_SLOT,
            )
            is not None
        )
        ldap_mode: LdapBindMode = (
            "external"
            if DIRECTORY_BIND_SLOT in staged_slots
            else _current_ldap_mode(paths, ldap_present=ldap_present, owner=owner)
        )
        _write_receipt(paths.receipt_path, mode=ldap_mode, owner=owner)
        return {
            "action": "import-external",
            "imported": imported,
            "ldap_bind_mode": ldap_mode,
            "replaced": replacing,
            "staging_wiped": True,
            "status": "imported",
        }


def verify(paths: BootstrapPaths, *, allow_current_owner: bool = False) -> dict[str, object]:
    """调用 prepare_runtime_secrets.validate_source 并验证备份口令与两个代次 ID。"""

    owner = _resolve_expected_owner(allow_current_owner=allow_current_owner, mutating=False)
    try:
        _ = validate_source(
            paths.authority_dir, "production", production_owner=owner,
        )
    except RuntimeSecretsError as exc:
        raise AuthoritySecretsBootstrapError(str(exc)) from exc

    if not _ensure_dir(
        paths.backup_secrets_dir, owner, "backup secrets directory",
        strict_0700=True, create=False,
    ):
        raise AuthoritySecretsBootstrapError("backup secrets directory is missing")
    if _read_existing_backup_passphrase(paths.backup_passphrase_path, owner) is None:
        raise AuthoritySecretsBootstrapError("backup passphrase file is missing")
    _verify_generation_id_file(
        paths.recovery_generation_path, owner, "recovery crypto generation id",
    )
    _verify_generation_id_file(paths.backup_generation_path, owner, "backup generation id")
    return {
        "action": "verify",
        "backup_archive_verified": True,
        "canonical_inventory_verified": True,
        "generation_ids_verified": True,
        "ldap_bind_mode": _current_ldap_mode(paths, ldap_present=True, owner=owner),
        "status": "verified",
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--authority-dir", type=Path, default=DEFAULT_AUTHORITY_DIR)
    parser.add_argument("--backup-secrets-dir", type=Path, default=DEFAULT_BACKUP_SECRETS_DIR)
    parser.add_argument("--etc-dir", type=Path, default=DEFAULT_ETC_DIR)
    parser.add_argument("--allow-current-owner", action="store_true")

    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--authority-dir", type=Path, default=argparse.SUPPRESS)
    shared.add_argument("--backup-secrets-dir", type=Path, default=argparse.SUPPRESS)
    shared.add_argument("--etc-dir", type=Path, default=argparse.SUPPRESS)
    shared.add_argument("--allow-current-owner", action="store_true", default=argparse.SUPPRESS)

    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("plan", parents=[shared])
    subparsers.add_parser("status", parents=[shared])
    init_parser = subparsers.add_parser("init-internal", parents=[shared])
    init_parser.add_argument("--local-auth-only", action="store_true")
    import_parser = subparsers.add_parser("import-external", parents=[shared])
    import_parser.add_argument("--staging-dir", type=Path, required=True)
    import_parser.add_argument("--replace-existing", action="store_true")
    subparsers.add_parser("verify", parents=[shared])
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO = sys.stdout,
    stderr: TextIO = sys.stderr,
) -> int:
    """CLI 入口：输出不含任何敏感材料的确定性 JSON 报告。"""

    args = _build_parser().parse_args(argv)
    paths = BootstrapPaths(args.authority_dir, args.backup_secrets_dir, args.etc_dir)
    command: BootstrapAction = args.command
    try:
        if command in ("plan", "status"):
            report: Mapping[str, object] = plan(
                paths, allow_current_owner=args.allow_current_owner, action=command,
            )
        elif command == "init-internal":
            report = init_internal(
                paths, local_auth_only=args.local_auth_only,
                allow_current_owner=args.allow_current_owner,
            )
        elif command == "import-external":
            report = import_external(
                paths, staging_dir=args.staging_dir, replace_existing=args.replace_existing,
                allow_current_owner=args.allow_current_owner,
            )
        else:
            report = verify(paths, allow_current_owner=args.allow_current_owner)
    except AuthoritySecretsBootstrapError as exc:
        print(
            json.dumps({"action": command, "error": str(exc), "status": "failed"}, sort_keys=True),
            file=stderr,
        )
        return 1

    # report 仅包含固定状态与槽位文件名，绝不含任何密钥内容。
    output_line = json.dumps(report, sort_keys=True)
    print(output_line, file=stdout)
    return 1 if command == "status" and report.get("status") != "ready" else 0


BACKUP_PASSPHRASE_FILE_NAME: Final[str] = f"{BACKUP_ARCHIVE_SLOT}"
KEYRING_SECRET_NAMES: Final[tuple[str, ...]] = tuple(item for item in RING_SLOTS)
AUDIT_SECRET_NAMES: Final[tuple[str, ...]] = tuple(item for item in AUDIT_SLOTS)
DATABASE_PASSWORD_NAMES: Final[tuple[str, ...]] = tuple(item for item in DB_ROLE_SLOTS)
REDIS_PASSWORD_NAMES: Final[tuple[str, ...]] = tuple(item for item in REDIS_ACL_SLOTS)
INTERNAL_SECRET_NAMES: Final[tuple[str, ...]] = tuple(item for item in INTERNAL_SLOTS)
EXTERNAL_SECRET_NAMES: Final[frozenset[str]] = frozenset(item for item in EXTERNAL_SLOTS)


if __name__ == "__main__":
    raise SystemExit(main())
