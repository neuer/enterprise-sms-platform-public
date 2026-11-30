"""生产旧系统切回围栏的共享常量、异常、运行器与安全文件原语。"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, cast


def _cm_attr(name: str, default: Any) -> Any:
    """读取主入口模块上的同名符号，兼容外部对 continuity_manager 的 monkeypatch。"""

    return getattr(sys.modules.get("continuity_manager"), name, default)


STATE_ROOT = Path("/var/lib/sms-platform/continuity")
PRODUCTION_ENVIRONMENT_FILE = Path("/etc/sms-platform/platform.env")
STATE_FILE = "state.json"
MAX_JSON_BYTES = 32 * 1024
SHA256 = re.compile(r"^[0-9a-f]{64}$")
OPAQUE_ID = re.compile(r"^[0-9a-f]{32}$")
UTC_SECONDS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
APPROVAL_MAX_AGE = timedelta(hours=2)
FUTURE_SKEW = timedelta(minutes=5)
CONSUMER_SERVICES = (
    "web",
    "api",
    "worker-realtime",
    "worker-report",
    "worker-bulk",
    "worker-callback",
    "outbox-dispatcher",
    "beat",
)
COMPOSE_FILES = (
    "docker-compose.yml",
    "docker-compose.production-storage.yml",
    "docker-compose.production-restart.yml",
    "docker-compose.redis-tls.yml",
)
ENGAGE_FIELDS = frozenset(
    {
        "schema_version",
        "kind",
        "evidence_id",
        "approved_at",
        "outage_start",
        "business_rto_seconds",
        "old_system_fallback_allowed",
    }
)
RELEASE_FIELDS = frozenset(
    {
        "schema_version",
        "kind",
        "fence_id",
        "engage_evidence_sha256",
        "outage_start",
        "approved_at",
        "change_record_sha256",
        "approver_one_subject_sha256",
        "approver_two_subject_sha256",
        "approver_one_controlled",
        "approver_two_controlled",
        "old_route_disabled",
        "new_route_exclusive",
        "inflight_reconciled",
        "uncertain_no_auto_resend",
    }
)
STATE_FIELDS = frozenset(
    {
        "schema_version",
        "fence_id",
        "status",
        "outage_start",
        "engage_evidence_sha256",
        "consumer_stop_verified",
        "engaged_at",
        "release_evidence_sha256",
        "released_at",
        "failure_code",
        "updated_at",
    }
)


class ContinuityError(RuntimeError):
    """围栏输入、持久状态或消费者读回违反失败关闭契约。"""


class Runner(Protocol):
    def run(self, command: Sequence[str]) -> bytes: ...


class SubprocessRunner:
    """以固定 argv 执行 Compose；不把命令输出拼入错误。"""

    def run(self, command: Sequence[str]) -> bytes:
        subprocess_mod = _cm_attr("subprocess", subprocess)
        try:
            completed = subprocess_mod.run(
                list(command),
                check=False,
                capture_output=True,
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ContinuityError("continuity compose command unavailable") from exc
        if completed.returncode != 0:
            raise ContinuityError("continuity compose command failed")
        return cast(bytes, completed.stdout)


def _validate_production_environment_file(
    path: Path,
    *,
    expected_uid: int = 0,
    expected_gid: int = 0,
) -> Path:
    """验证生产环境文件及其不可由 operator 替换的父目录。"""

    try:
        parent_info = path.parent.lstat()
        file_info = path.lstat()
    except OSError as exc:
        raise ContinuityError("production environment file is invalid") from exc
    if (
        not path.is_absolute()
        or ".." in path.parts
        or stat.S_ISLNK(parent_info.st_mode)
        or not stat.S_ISDIR(parent_info.st_mode)
        or parent_info.st_uid != expected_uid
        or parent_info.st_gid != expected_gid
        or stat.S_IMODE(parent_info.st_mode) & 0o022
        or stat.S_ISLNK(file_info.st_mode)
        or not stat.S_ISREG(file_info.st_mode)
        or file_info.st_uid != expected_uid
        or file_info.st_gid != expected_gid
        or stat.S_IMODE(file_info.st_mode) != 0o600
        or file_info.st_nlink != 1
    ):
        raise ContinuityError("production environment file is invalid")
    return path


def utc_now() -> datetime:
    return datetime.now(UTC)


def _format_utc(value: datetime) -> str:
    return value.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(value: object, context: str) -> datetime:
    if type(value) is not str or UTC_SECONDS.fullmatch(value) is None:
        raise ContinuityError(f"invalid {context}")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError as exc:
        raise ContinuityError(f"invalid {context}") from exc
    return parsed


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ContinuityError("continuity JSON contains duplicate fields")
        result[key] = value
    return result


def _parse_exact_json(
    raw: bytes, fields: frozenset[str], context: str
) -> dict[str, Any]:
    try:
        value = json.loads(raw, object_pairs_hook=_reject_duplicate_keys)
    except ContinuityError:
        raise
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ContinuityError(f"invalid {context} JSON") from exc
    if type(value) is not dict or set(value) != fields:
        raise ContinuityError(f"invalid {context} fields")
    return cast(dict[str, Any], value)


def _read_safe_file(
    path: Path,
    *,
    expected_uid: int,
    expected_gid: int,
) -> bytes:
    os_mod = _cm_attr("os", os)
    max_json_bytes = int(_cm_attr("MAX_JSON_BYTES", MAX_JSON_BYTES))
    try:
        before = path.lstat()
    except OSError as exc:
        raise ContinuityError("continuity evidence is unavailable") from exc
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
        raise ContinuityError("continuity evidence must be a regular non-symlink file")
    if before.st_uid != expected_uid or before.st_gid != expected_gid:
        raise ContinuityError("continuity evidence ownership is invalid")
    if stat.S_IMODE(before.st_mode) != 0o600:
        raise ContinuityError("continuity evidence permissions must be 0600")
    descriptor = os_mod.open(path, os_mod.O_RDONLY | getattr(os_mod, "O_NOFOLLOW", 0))
    try:
        opened = os_mod.fstat(descriptor)
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise ContinuityError("continuity evidence changed while opening")
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = os_mod.read(descriptor, 8192)
            if not chunk:
                break
            size += len(chunk)
            if size > max_json_bytes:
                raise ContinuityError("continuity evidence is too large")
            chunks.append(chunk)
        after = os_mod.fstat(descriptor)
        if (
            after.st_size != opened.st_size
            or after.st_mtime_ns != opened.st_mtime_ns
            or after.st_ctime_ns != opened.st_ctime_ns
        ):
            raise ContinuityError("continuity evidence changed while reading")
        return b"".join(chunks)
    finally:
        os_mod.close(descriptor)


def _validate_private_directory(
    path: Path, *, expected_uid: int, expected_gid: int
) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise ContinuityError("continuity state directory is unavailable") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ContinuityError("continuity state directory is unsafe")
    if info.st_uid != expected_uid or info.st_gid != expected_gid:
        raise ContinuityError("continuity state directory ownership is invalid")
    if stat.S_IMODE(info.st_mode) != 0o700:
        raise ContinuityError("continuity state directory permissions must be 0700")


def _atomic_write(
    path: Path,
    raw: bytes,
    *,
    expected_uid: int,
    expected_gid: int,
) -> None:
    os_mod = _cm_attr("os", os)
    _validate_private_directory(
        path.parent, expected_uid=expected_uid, expected_gid=expected_gid
    )
    try:
        existing = path.lstat()
    except FileNotFoundError:
        existing = None
    except OSError as exc:
        raise ContinuityError("continuity destination metadata is unavailable") from exc
    if existing is not None and (
        stat.S_ISLNK(existing.st_mode)
        or not stat.S_ISREG(existing.st_mode)
        or existing.st_uid != expected_uid
        or existing.st_gid != expected_gid
        or stat.S_IMODE(existing.st_mode) != 0o600
    ):
        raise ContinuityError("continuity destination is unsafe")
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        os_mod.fchmod(descriptor, 0o600)
        os_mod.fchown(descriptor, expected_uid, expected_gid)
        view = memoryview(raw)
        while view:
            written = os_mod.write(descriptor, view)
            if written <= 0:
                raise ContinuityError("continuity state write made no progress")
            view = view[written:]
        os_mod.fsync(descriptor)
        os_mod.close(descriptor)
        descriptor = -1
        os_mod.replace(temporary, path)
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != expected_uid
            or info.st_gid != expected_gid
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise ContinuityError("continuity persisted file metadata is unsafe")
        directory_fd = os_mod.open(
            path.parent,
            os_mod.O_RDONLY
            | getattr(os_mod, "O_DIRECTORY", 0)
            | getattr(os_mod, "O_NOFOLLOW", 0),
        )
        try:
            os_mod.fsync(directory_fd)
        finally:
            os_mod.close(directory_fd)
    finally:
        if descriptor >= 0:
            os_mod.close(descriptor)
        with suppress(FileNotFoundError):
            temporary.unlink()


def _json_bytes(value: Mapping[str, Any]) -> bytes:
    return (
        json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        + "\n"
    ).encode("ascii")
