#!/usr/bin/python3 -I
"""独立可选的单盘标准存储初始化器（非五盘 VMDK 认证形态专用）。

严禁在已安装生产五盘 VMDK 状态或生产宿主资产的机器上运行；若检测到
production-storage-state.json 或 production-host-assets.json，或 apply 未显式传入
--accept-single-filesystem-risk，立即失败关闭。
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import secrets
import stat
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, Protocol, TextIO

GIB: Final = 1024**3
DEFAULT_STORAGE_ROOT: Final = Path("/var/lib/sms-platform")
DEFAULT_ETC_DIR: Final = Path("/etc/sms-platform")
DEFAULT_MIN_FREE_GIB: Final = 80
STATE_SCHEMA_VERSION: Final = 1
MAX_STATE_BYTES: Final = 64 * 1024

PRODUCTION_STORAGE_STATE_NAME: Final = "production-storage-state.json"
PRODUCTION_HOST_ASSETS_STATE_NAME: Final = "production-host-assets.json"
STANDARD_STORAGE_STATE_NAME: Final = "standard-storage-state.json"
LOCK_FILE_NAME: Final = ".standard-storage-init.lock"

StorageAction = Literal["plan", "apply", "verify", "status"]


class SingleDiskStorageError(RuntimeError):
    """单盘标准存储初始化或核验未满足失败关闭边界。"""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        message = f"{code}: {detail}" if detail else code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class SubdirectorySpec:
    """与 docker-compose.production-storage.yml 对齐的固定目录契约。"""

    relative_path: str
    uid: int
    gid: int
    mode: int
    compose_volume: str | None = None


GROUP_DIRECTORY_SPECS: Final[tuple[SubdirectorySpec, ...]] = (
    SubdirectorySpec(".", 0, 0, 0o750),
    SubdirectorySpec("postgres", 0, 0, 0o750),
    SubdirectorySpec("redis", 0, 0, 0o750),
    SubdirectorySpec("runtime", 0, 0, 0o750),
)

LEAF_SUBDIRECTORY_SPECS: Final[tuple[SubdirectorySpec, ...]] = (
    SubdirectorySpec("postgres/pgdata", 70, 70, 0o700, "pgdata"),
    SubdirectorySpec("redis/broker", 999, 1000, 0o700, "redisdata"),
    SubdirectorySpec("redis/auth", 999, 1000, 0o700, "redisauthdata"),
    SubdirectorySpec("redis/control", 999, 1000, 0o700, "rediscontroldata"),
    SubdirectorySpec("runtime/imports", 10001, 10001, 0o700, "importdata"),
    SubdirectorySpec("runtime/exports", 10001, 10001, 0o700, "exportdata"),
    SubdirectorySpec("runtime/raw-spill", 10001, 10001, 0o700, "rawspill"),
    SubdirectorySpec("runtime/backups", 0, 0, 0o700, None),
)


def _lstat_optional(path: Path, code: str) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SingleDiskStorageError(code, "path cannot be inspected") from exc


def _validate_no_symlink_ancestors(path: Path, label: str) -> Path:
    """校验绝对路径及其现有祖先均非符号链接，并返回最近已存在的祖先目录。"""

    if not path.is_absolute() or ".." in path.parts:
        raise SingleDiskStorageError("invalid_path", f"{label} must be normalized absolute")
    current = Path(path.anchor)
    nearest_existing = current
    for part in path.parts[1:]:
        current = current / part
        metadata = _lstat_optional(current, "symlink_inspection_failed")
        if metadata is not None:
            if len(current.parts) >= 3 and stat.S_ISLNK(metadata.st_mode):
                raise SingleDiskStorageError("symlink_forbidden", f"{label} traverses symlink")
            nearest_existing = current
    return nearest_existing


def _enforce_anti_downgrade_fence(etc_dir: Path) -> None:
    """生产防降级硬围栏：发现五盘生产状态或生产宿主资产立即阻断。"""

    _validate_no_symlink_ancestors(etc_dir, "etc_dir")
    for marker in (PRODUCTION_STORAGE_STATE_NAME, PRODUCTION_HOST_ASSETS_STATE_NAME):
        if _lstat_optional(etc_dir / marker, "fence_check_failed") is not None:
            raise SingleDiskStorageError(
                "production_five_vmdk_host_detected",
                f"refusing single-disk mode while {marker} exists",
            )


class StatVfsLike(Protocol):
    """兼容 os.statvfs_result 与离线测试替身的最小协议。"""

    @property
    def f_bavail(self) -> int: ...

    @property
    def f_frsize(self) -> int: ...


def _free_bytes_for(
    probe_path: Path, statvfs_fn: Callable[[Path], StatVfsLike] | None,
) -> int:
    query: Callable[[Path], StatVfsLike] = (
        statvfs_fn if statvfs_fn is not None else os.statvfs
    )
    try:
        vfs = query(probe_path)
    except OSError as exc:
        raise SingleDiskStorageError("statvfs_failed", "unable to query filesystem space") from exc
    return int(vfs.f_bavail) * int(vfs.f_frsize)


def _fsync_directory(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(directory, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_all(descriptor: int, payload: bytes) -> None:
    offset = 0
    while offset < len(payload):
        written = os.write(descriptor, payload[offset:])
        if written <= 0:
            raise OSError("short write")
        offset += written


@dataclass(slots=True)
class SingleDiskStorageInitializer:
    """单盘标准存储规划、落盘与状态核验器。"""

    storage_root: Path = DEFAULT_STORAGE_ROOT
    etc_dir: Path = DEFAULT_ETC_DIR
    min_free_gib: int = DEFAULT_MIN_FREE_GIB
    allow_current_owner: bool = False
    statvfs_fn: Callable[[Path], StatVfsLike] | None = None
    fchown_fn: Callable[[int, int, int], None] | None = None

    @property
    def state_path(self) -> Path:
        return self.etc_dir / STANDARD_STORAGE_STATE_NAME

    def _check_bounds(self) -> None:
        if self.min_free_gib < 1:
            raise SingleDiskStorageError("invalid_min_free_gib", "min_free_gib must be >= 1")
        _enforce_anti_downgrade_fence(self.etc_dir)

    def _expected_owner(self, spec: SubdirectorySpec) -> tuple[int, int]:
        if self.allow_current_owner:
            return (os.geteuid(), os.getegid())
        return (spec.uid, spec.gid)

    def _control_owner(self) -> tuple[int, int]:
        return (os.geteuid(), os.getegid()) if self.allow_current_owner else (0, 0)

    @contextlib.contextmanager
    def _lock(self) -> Iterator[None]:
        _validate_no_symlink_ancestors(self.etc_dir, "etc_dir")
        if _lstat_optional(self.etc_dir, "etc_inspect_failed") is None:
            try:
                self.etc_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
            except OSError as exc:
                raise SingleDiskStorageError("etc_create_failed") from exc
        etc_meta = _lstat_optional(self.etc_dir, "etc_inspect_failed")
        if etc_meta is None or not stat.S_ISDIR(etc_meta.st_mode) or stat.S_ISLNK(etc_meta.st_mode):
            raise SingleDiskStorageError("etc_not_directory")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.etc_dir / LOCK_FILE_NAME, flags, 0o600)
        except OSError as exc:
            raise SingleDiskStorageError("lock_open_failed") from exc
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise SingleDiskStorageError("lock_not_regular")
            os.fchmod(fd, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SingleDiskStorageError("lock_already_held") from exc
            yield
        except OSError as exc:
            raise SingleDiskStorageError("lock_operation_failed") from exc
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _materialize_dir(self, target: Path, spec: SubdirectorySpec) -> None:
        if _lstat_optional(target, "dir_inspect_failed") is None:
            try:
                target.mkdir(mode=spec.mode, parents=False, exist_ok=True)
            except OSError as exc:
                raise SingleDiskStorageError("directory_create_failed", spec.relative_path) from exc
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(target, flags)
        except OSError as exc:
            raise SingleDiskStorageError("directory_open_failed", spec.relative_path) from exc
        try:
            opened = os.fstat(fd)
            if not stat.S_ISDIR(opened.st_mode):
                raise SingleDiskStorageError("not_a_directory", spec.relative_path)
            target_uid, target_gid = self._expected_owner(spec)
            if not self.allow_current_owner:
                chown = self.fchown_fn if self.fchown_fn is not None else os.fchown
                chown(fd, target_uid, target_gid)
            os.fchmod(fd, spec.mode)
            os.fsync(fd)
        except OSError as exc:
            raise SingleDiskStorageError(
                "directory_chmod_chown_failed", spec.relative_path,
            ) from exc
        finally:
            os.close(fd)
        _fsync_directory(target.parent)

    def _write_state_0600(self, payload: Mapping[str, object]) -> None:
        serialized = (
            json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode("ascii")
        temp_path = self.etc_dir / f".tmp-standard-storage-{secrets.token_hex(8)}"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(temp_path, flags, 0o600)
        except OSError as exc:
            raise SingleDiskStorageError("state_stage_failed") from exc
        try:
            try:
                _write_all(fd, serialized)
                if not self.allow_current_owner:
                    chown = self.fchown_fn if self.fchown_fn is not None else os.fchown
                    chown(fd, 0, 0)
                os.fchmod(fd, 0o600)
                os.fsync(fd)
            except OSError as exc:
                raise SingleDiskStorageError("state_write_failed") from exc
            finally:
                os.close(fd)
            try:
                os.replace(temp_path, self.state_path)
            except OSError as exc:
                raise SingleDiskStorageError("state_commit_failed") from exc
            _fsync_directory(self.etc_dir)
        finally:
            with contextlib.suppress(FileNotFoundError):
                temp_path.unlink()

    def plan(self) -> dict[str, object]:
        """只读评估单盘可用容量与八个目标子目录计划。"""

        self._check_bounds()
        nearest = _validate_no_symlink_ancestors(self.storage_root, "storage_root")
        free_bytes = _free_bytes_for(nearest, self.statvfs_fn)
        required_bytes = self.min_free_gib * GIB
        if free_bytes < required_bytes:
            raise SingleDiskStorageError("insufficient_free_space")
        return {
            "action": "plan",
            "directories": [
                {
                    "compose_volume": spec.compose_volume,
                    "gid": spec.gid,
                    "mode": f"{spec.mode:04o}",
                    "path": str(self.storage_root / spec.relative_path),
                    "uid": spec.uid,
                }
                for spec in LEAF_SUBDIRECTORY_SPECS
            ],
            "free_gib": free_bytes // GIB,
            "min_free_gib": self.min_free_gib,
            "production_five_vmdk_certified": False,
            "status": "ready",
            "storage_isolation": "single_filesystem",
            "storage_root": str(self.storage_root),
            "topology_profile": "single_disk_standard",
        }

    def apply(self, *, accept_single_filesystem_risk: bool = False) -> dict[str, object]:
        """在显式接受单文件系统风险后原子创建八个子目录与 0600 状态回执。"""

        self._check_bounds()
        if not accept_single_filesystem_risk:
            raise SingleDiskStorageError(
                "single_filesystem_risk_not_accepted",
                "--accept-single-filesystem-risk is required",
            )
        if not self.allow_current_owner and (os.geteuid() != 0 or os.getegid() != 0):
            raise SingleDiskStorageError("root_required")

        with self._lock():
            _enforce_anti_downgrade_fence(self.etc_dir)
            nearest = _validate_no_symlink_ancestors(self.storage_root, "storage_root")
            free_bytes = _free_bytes_for(nearest, self.statvfs_fn)
            if free_bytes < self.min_free_gib * GIB:
                raise SingleDiskStorageError("insufficient_free_space")

            try:
                self.storage_root.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            except OSError as exc:
                raise SingleDiskStorageError("storage_parent_create_failed") from exc

            for spec in (*GROUP_DIRECTORY_SPECS, *LEAF_SUBDIRECTORY_SPECS):
                target = (
                    self.storage_root
                    if spec.relative_path == "."
                    else self.storage_root / spec.relative_path
                )
                self._materialize_dir(target, spec)

            state_doc: dict[str, object] = {
                "directories": [
                    {
                        "compose_volume": spec.compose_volume,
                        "gid": spec.gid,
                        "mode": f"{spec.mode:04o}",
                        "path": str(self.storage_root / spec.relative_path),
                        "uid": spec.uid,
                    }
                    for spec in LEAF_SUBDIRECTORY_SPECS
                ],
                "initialized_at": datetime.now(UTC).isoformat(),
                "min_free_gib": self.min_free_gib,
                "owner_mode": "current_owner" if self.allow_current_owner else "production_uids",
                "production_five_vmdk_certified": False,
                "risk_accepted": True,
                "schema_version": STATE_SCHEMA_VERSION,
                "storage_isolation": "single_filesystem",
                "storage_root": str(self.storage_root),
                "topology_profile": "single_disk_standard",
            }
            self._write_state_0600(state_doc)

        return {
            "action": "apply",
            "directory_count": len(LEAF_SUBDIRECTORY_SPECS),
            "production_five_vmdk_certified": False,
            "state_path": str(self.state_path),
            "status": "initialized",
            "storage_isolation": "single_filesystem",
            "topology_profile": "single_disk_standard",
        }

    def verify(self) -> dict[str, object]:
        """核验单盘状态文件、八个子目录权限/属主与剩余空间门槛。"""

        self._check_bounds()
        _validate_no_symlink_ancestors(self.storage_root, "storage_root")
        state_meta = _lstat_optional(self.state_path, "state_inspect_failed")
        if state_meta is None:
            raise SingleDiskStorageError("state_missing")
        if (
            not stat.S_ISREG(state_meta.st_mode)
            or stat.S_ISLNK(state_meta.st_mode)
            or stat.S_IMODE(state_meta.st_mode) != 0o600
            or state_meta.st_size <= 0
            or state_meta.st_size > MAX_STATE_BYTES
            or (state_meta.st_uid, state_meta.st_gid) != self._control_owner()
        ):
            raise SingleDiskStorageError("state_metadata_invalid")
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SingleDiskStorageError("state_json_invalid") from exc
        if (
            not isinstance(state, dict)
            or state.get("schema_version") != STATE_SCHEMA_VERSION
            or state.get("topology_profile") != "single_disk_standard"
            or state.get("storage_isolation") != "single_filesystem"
            or state.get("production_five_vmdk_certified") is not False
            or state.get("storage_root") != str(self.storage_root)
        ):
            raise SingleDiskStorageError("state_contract_invalid")

        root_meta = _lstat_optional(self.storage_root, "root_inspect_failed")
        if root_meta is None or not stat.S_ISDIR(root_meta.st_mode):
            raise SingleDiskStorageError("storage_root_missing")
        root_dev = root_meta.st_dev

        for spec in (*GROUP_DIRECTORY_SPECS, *LEAF_SUBDIRECTORY_SPECS):
            target = (
                self.storage_root
                if spec.relative_path == "."
                else self.storage_root / spec.relative_path
            )
            meta = _lstat_optional(target, "dir_inspect_failed")
            if meta is None or not stat.S_ISDIR(meta.st_mode) or stat.S_ISLNK(meta.st_mode):
                raise SingleDiskStorageError("directory_missing_or_invalid", spec.relative_path)
            if stat.S_IMODE(meta.st_mode) != spec.mode:
                raise SingleDiskStorageError("directory_mode_drift", spec.relative_path)
            if (meta.st_uid, meta.st_gid) != self._expected_owner(spec):
                raise SingleDiskStorageError("directory_owner_drift", spec.relative_path)
            if meta.st_dev != root_dev:
                raise SingleDiskStorageError("unexpected_cross_device", spec.relative_path)

        free_bytes = _free_bytes_for(self.storage_root, self.statvfs_fn)
        if free_bytes < self.min_free_gib * GIB:
            raise SingleDiskStorageError("insufficient_free_space")

        return {
            "action": "verify",
            "directory_count": len(LEAF_SUBDIRECTORY_SPECS),
            "free_gib": free_bytes // GIB,
            "production_five_vmdk_certified": False,
            "status": "verified",
            "storage_isolation": "single_filesystem",
            "topology_profile": "single_disk_standard",
        }

    def status(self) -> dict[str, object]:
        """输出单盘存储当前状态；生产五盘冲突仍立即失败关闭。"""

        self._check_bounds()
        if _lstat_optional(self.state_path, "state_inspect_failed") is None:
            return {"action": "status", "status": "absent"}
        try:
            verified = self.verify()
        except SingleDiskStorageError as exc:
            return {"action": "status", "reason": exc.code, "status": "drifted"}
        return {**verified, "action": "status", "status": "initialized"}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--storage-root", type=Path, default=DEFAULT_STORAGE_ROOT)
    parser.add_argument("--etc-dir", type=Path, default=DEFAULT_ETC_DIR)
    parser.add_argument("--min-free-gib", type=int, default=DEFAULT_MIN_FREE_GIB)
    parser.add_argument("--allow-current-owner", action="store_true")

    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--storage-root", type=Path, default=argparse.SUPPRESS)
    shared.add_argument("--etc-dir", type=Path, default=argparse.SUPPRESS)
    shared.add_argument("--min-free-gib", type=int, default=argparse.SUPPRESS)
    shared.add_argument("--allow-current-owner", action="store_true", default=argparse.SUPPRESS)

    subparsers = parser.add_subparsers(dest="action", required=True)
    subparsers.add_parser("plan", parents=[shared])
    apply_parser = subparsers.add_parser("apply", parents=[shared])
    apply_parser.add_argument("--accept-single-filesystem-risk", action="store_true")
    subparsers.add_parser("verify", parents=[shared])
    subparsers.add_parser("status", parents=[shared])
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO = sys.stdout,
    stderr: TextIO = sys.stderr,
) -> int:
    """CLI 入口：按确定性 JSON 输出执行结果并返回 0/1。"""

    args = _build_parser().parse_args(argv)
    initializer = SingleDiskStorageInitializer(
        storage_root=args.storage_root,
        etc_dir=args.etc_dir,
        min_free_gib=args.min_free_gib,
        allow_current_owner=args.allow_current_owner,
    )
    action: StorageAction = args.action
    try:
        if action == "plan":
            result: Mapping[str, object] = initializer.plan()
        elif action == "apply":
            result = initializer.apply(
                accept_single_filesystem_risk=args.accept_single_filesystem_risk,
            )
        elif action == "verify":
            result = initializer.verify()
        else:
            result = initializer.status()
    except SingleDiskStorageError as exc:
        print(
            json.dumps(
                {"action": action, "safe_code": exc.code, "status": "blocked"},
                sort_keys=True,
            ),
            file=stderr,
        )
        return 1

    print(json.dumps(result, sort_keys=True), file=stdout)
    return 0 if result.get("status") in {"ready", "initialized", "verified"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
