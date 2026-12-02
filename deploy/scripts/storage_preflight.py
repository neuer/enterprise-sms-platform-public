#!/usr/bin/env python3
"""生产数据目录与磁盘空间只读预检（无修复副作用，失败非零退出）。"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

PreflightMode = Literal["startup", "observe", "release"]
GIB = 1024**3
DEFAULT_STORAGE_ROOT = Path("/var/lib/sms-platform")
DEFAULT_ETC_DIR = Path("/etc/sms-platform")
DEFAULT_DOCKER_ROOT = Path("/var/lib/docker")
DEFAULT_HOST_MOUNTINFO = Path("/proc/1/mountinfo")


@dataclass(frozen=True)
class DirSpec:
    rel_path: str
    uid: int
    gid: int
    mode: int


GROUP_SPECS: tuple[DirSpec, ...] = (
    DirSpec("", 0, 0, 0o750),
    DirSpec("postgres", 0, 0, 0o750),
    DirSpec("redis", 0, 0, 0o750),
    DirSpec("runtime", 0, 0, 0o750),
)

LEAF_SPECS: tuple[DirSpec, ...] = (
    DirSpec("postgres/pgdata", 70, 70, 0o700),
    DirSpec("redis/broker", 999, 1000, 0o700),
    DirSpec("redis/auth", 999, 1000, 0o700),
    DirSpec("redis/control", 999, 1000, 0o700),
    DirSpec("runtime/imports", 10001, 10001, 0o700),
    DirSpec("runtime/exports", 10001, 10001, 0o700),
    DirSpec("runtime/raw-spill", 10001, 10001, 0o700),
    DirSpec("runtime/backups", 0, 0, 0o700),
)

ALL_SPECS: tuple[DirSpec, ...] = (*GROUP_SPECS, *LEAF_SPECS)


class StoragePreflightError(RuntimeError):
    """存储预检发现不满足启动或发布条件的路径或容量风险。"""


def _check_ancestor_symlinks(storage_root: Path) -> list[str]:
    if not storage_root.is_absolute():
        return ["storage_root_not_absolute"]
    errors: list[str] = []
    current = Path(storage_root.anchor)
    for part in storage_root.parts[1:-1]:
        current = current / part
        try:
            st = os.lstat(current)
        except OSError:
            errors.append(f"ancestor_missing:{current}")
            break
        if stat.S_ISLNK(st.st_mode):
            errors.append(f"ancestor_symlink:{current}")
            break
        if not stat.S_ISDIR(st.st_mode):
            errors.append(f"ancestor_not_directory:{current}")
            break
    return errors


def _expected_owner(spec: DirSpec, *, allow_current_owner: bool) -> tuple[int, int]:
    if allow_current_owner:
        return os.geteuid(), os.getegid()
    return spec.uid, spec.gid


def _inspect_directory(
    storage_root: Path,
    spec: DirSpec,
    *,
    allow_current_owner: bool,
) -> list[str]:
    target = storage_root if not spec.rel_path else storage_root / spec.rel_path
    label = spec.rel_path or "."
    try:
        st = os.lstat(target)
    except OSError:
        return [f"missing:{label}"]
    if stat.S_ISLNK(st.st_mode):
        return [f"symlink_forbidden:{label}"]
    if not stat.S_ISDIR(st.st_mode):
        return [f"not_directory:{label}"]
    issues: list[str] = []
    actual_mode = stat.S_IMODE(st.st_mode)
    if actual_mode != spec.mode:
        issues.append(f"mode_mismatch:{label}:{oct(actual_mode)}!={oct(spec.mode)}")
    exp_uid, exp_gid = _expected_owner(spec, allow_current_owner=allow_current_owner)
    owner_ok = (
        st.st_uid == exp_uid
        if allow_current_owner
        else (st.st_uid, st.st_gid) == (exp_uid, exp_gid)
    )
    if not owner_ok:
        issues.append(f"owner_mismatch:{label}:{st.st_uid}:{st.st_gid}!={exp_uid}:{exp_gid}")
    return issues


def _inspect_disk_space(
    target: Path,
    *,
    mode: PreflightMode,
    min_free_gib: float,
    ignore_usage_limit: bool = False,
) -> tuple[float, float, list[str], list[str]]:
    vfs = os.statvfs(target)
    total_bytes = vfs.f_blocks * vfs.f_frsize
    avail_bytes = vfs.f_bavail * vfs.f_frsize
    free_gib = round(avail_bytes / GIB, 3)
    used_ratio = (total_bytes - avail_bytes) / total_bytes if total_bytes > 0 else 1.0
    usage_pct = round(used_ratio * 100.0, 2)

    alerts: list[str] = []
    errors: list[str] = []
    if usage_pct >= 90.0:
        alerts.append("emergency:usage_ge_90_percent")
        if mode in {"startup", "release"} and not ignore_usage_limit:
            errors.append(f"capacity_threshold_exceeded:{usage_pct}>=90.0")
    elif usage_pct >= 80.0:
        alerts.append("critical:usage_ge_80_percent")
        if mode == "release" and not ignore_usage_limit:
            errors.append(f"capacity_threshold_exceeded:{usage_pct}>=80.0")
    elif usage_pct >= 70.0:
        alerts.append("warning:usage_ge_70_percent")

    if free_gib < min_free_gib:
        errors.append(f"insufficient_free_space:{free_gib}<{min_free_gib}")
    return free_gib, usage_pct, alerts, errors


def _unescape_mountinfo(raw: str) -> str:
    return (
        raw.replace(r"\040", " ")
        .replace(r"\011", "\t")
        .replace(r"\012", "\n")
        .replace(r"\134", "\\")
    )


def _should_skip_vmdk_mount_check(etc_dir: Path) -> bool:
    state_path = etc_dir / "production-storage-state.json"
    try:
        st = os.lstat(state_path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False
    try:
        doc = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(doc, dict) and doc.get("topology_profile") == "single-disk-standard"


def _resolve_mountinfo_path(
    explicit: Path | None,
    *,
    allow_current_owner: bool = False,
) -> tuple[Path | None, list[str]]:
    if explicit is not None:
        return explicit, []
    if os.environ.get("SMS_STORAGE_HOST_MOUNTINFO_CREDENTIAL") == "1":
        cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
        if not cred_dir:
            return None, ["mountinfo_credential_missing"]
        return Path(cred_dir) / "sms-host-mountinfo", []
    raw_env = os.environ.get("SMS_STORAGE_MOUNTINFO_PATH", "").strip()
    if raw_env:
        return Path(raw_env), []
    if not allow_current_owner and sys.platform.startswith("linux"):
        return DEFAULT_HOST_MOUNTINFO, []
    return None, []


def _inspect_mount_isolation(
    storage_root: Path,
    *,
    etc_dir: Path = DEFAULT_ETC_DIR,
    docker_root: Path = DEFAULT_DOCKER_ROOT,
    mountinfo_path: Path | None = None,
    allow_current_owner: bool = False,
) -> list[str]:
    target_path, cred_errors = _resolve_mountinfo_path(
        mountinfo_path, allow_current_owner=allow_current_owner
    )
    if cred_errors or target_path is None or _should_skip_vmdk_mount_check(etc_dir):
        return cred_errors
    try:
        text = target_path.read_text(encoding="utf-8")
    except OSError:
        return ["mountinfo_unreadable"]

    mounts: dict[str, tuple[str, str]] = {}
    for line in text.splitlines():
        lhs, sep, rhs = line.partition(" - ")
        if not sep:
            continue
        lhs_fields = lhs.split()
        rhs_fields = rhs.split()
        if len(lhs_fields) < 5 or len(rhs_fields) < 2:
            continue
        mounts[_unescape_mountinfo(lhs_fields[4])] = (lhs_fields[2], rhs_fields[0])

    required = (
        ("/", None),
        (str(docker_root), "xfs"),
        (str(storage_root / "postgres"), "xfs"),
        (str(storage_root / "redis"), "xfs"),
        (str(storage_root / "runtime"), "xfs"),
    )
    issues: list[str] = []
    seen_devs: dict[str, str] = {}
    for mp, req_fs in required:
        info = mounts.get(mp)
        if info is None:
            issues.append(f"mount_missing:{mp}")
            continue
        dev_id, fstype = info
        if dev_id in seen_devs:
            issues.append(f"mount_shared_device:{mp}:{seen_devs[dev_id]}:{dev_id}")
        else:
            seen_devs[dev_id] = mp
        if req_fs is not None and fstype != req_fs:
            issues.append(f"mount_fstype_invalid:{mp}:{fstype}!={req_fs}")
    return issues


def run_preflight(
    storage_root: Path = DEFAULT_STORAGE_ROOT,
    *,
    mode: PreflightMode = "startup",
    min_free_gib: float = 5.0,
    allow_current_owner: bool = False,
    etc_dir: Path = DEFAULT_ETC_DIR,
    docker_root: Path = DEFAULT_DOCKER_ROOT,
    mountinfo_path: Path | None = None,
) -> dict[str, object]:
    """校验数据目录存在性、非符号链接、属主/0700 权限、五盘挂载隔离与最小可用空间。"""

    if min_free_gib <= 0:
        raise ValueError("min_free_gib must be positive")
    errors = _check_ancestor_symlinks(storage_root)
    checked = 0
    if not errors:
        for spec in ALL_SPECS:
            checked += 1
            errors.extend(
                _inspect_directory(storage_root, spec, allow_current_owner=allow_current_owner)
            )
    if not errors:
        errors.extend(
            _inspect_mount_isolation(
                storage_root,
                etc_dir=etc_dir,
                docker_root=docker_root,
                mountinfo_path=mountinfo_path,
                allow_current_owner=allow_current_owner,
            )
        )

    free_gib = 0.0
    usage_pct = 0.0
    alerts: list[str] = []
    ignore_usage = allow_current_owner and os.environ.get("SMS_STORAGE_IGNORE_USAGE_PCT") == "1"
    if not errors:
        domain_free: list[float] = []
        domain_usage: list[float] = []
        for group in ("postgres", "redis", "runtime"):
            fg, up, grp_alerts, grp_errors = _inspect_disk_space(
                storage_root / group,
                mode=mode,
                min_free_gib=min_free_gib,
                ignore_usage_limit=ignore_usage,
            )
            domain_free.append(fg)
            domain_usage.append(up)
            for item in grp_alerts:
                tag = f"{group}:{item}"
                if tag not in alerts:
                    alerts.append(tag)
            errors.extend(f"{group}:{err}" for err in grp_errors)
        free_gib = min(domain_free)
        usage_pct = max(domain_usage)

    return {
        "alerts": alerts,
        "checked_directories": checked,
        "errors": errors,
        "event": "storage_preflight_result",
        "free_gib": free_gib,
        "min_free_gib": min_free_gib,
        "mode": mode,
        "status": "passed" if not errors else "failed",
        "storage_root": str(storage_root),
        "usage_percent": usage_pct,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode",
        choices=("startup", "observe", "release"),
        default="startup",
    )
    parser.add_argument(
        "--storage-root",
        type=Path,
        default=Path(os.environ.get("SMS_STORAGE_ROOT", str(DEFAULT_STORAGE_ROOT))),
    )
    parser.add_argument(
        "--min-free-gib",
        type=float,
        default=float(os.environ.get("SMS_STORAGE_MIN_FREE_GIB", "5")),
    )
    parser.add_argument(
        "--etc-dir",
        type=Path,
        default=Path(os.environ.get("SMS_ETC_DIR", str(DEFAULT_ETC_DIR))),
    )
    parser.add_argument("--allow-current-owner", action="store_true")
    args = parser.parse_args(argv)

    try:
        report = run_preflight(
            args.storage_root,
            mode=args.mode,
            min_free_gib=args.min_free_gib,
            allow_current_owner=args.allow_current_owner,
            etc_dir=args.etc_dir,
        )
    except Exception as exc:
        print(
            json.dumps(
                {
                    "event": "storage_preflight_result",
                    "mode": args.mode,
                    "status": "failed",
                    "errors": [str(exc)],
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 1
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
