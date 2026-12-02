#!/usr/bin/env python3
"""单机生产持久化目录幂等初始化器：创建目录、设置 UID/GID 与 0700 权限并落盘复核回执。"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import stat
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from storage_preflight import (  # noqa: E402
    ALL_SPECS,
    DEFAULT_STORAGE_ROOT,
    GIB,
    DirSpec,
    _inspect_mount_isolation,
    run_preflight,
)

DEFAULT_ETC_DIR = Path("/etc/sms-platform")
STATE_FILENAME = "production-storage-state.json"
TopologyProfile = Literal["enterprise-5vmdk", "single-disk-standard"]
ALLOWED_TOPOLOGIES: tuple[str, ...] = ("enterprise-5vmdk", "single-disk-standard")


class StorageInitError(RuntimeError):
    """存储目录初始化或复核失败。"""


def _ensure_no_symlink_chain(path: Path) -> None:
    if not path.is_absolute():
        raise StorageInitError(f"path must be absolute: {path}")
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode):
            raise StorageInitError(f"symlink forbidden in storage path: {current}")
        if not stat.S_ISDIR(st.st_mode):
            raise StorageInitError(f"non-directory blocks storage path: {current}")


def _load_layout_config(
    config_path: Path | None,
    storage_root: Path,
    min_free_gib: float,
    topology_profile: TopologyProfile = "enterprise-5vmdk",
) -> tuple[Path, float, tuple[DirSpec, ...], TopologyProfile]:
    if config_path is None:
        return storage_root, min_free_gib, ALL_SPECS, topology_profile
    st = os.lstat(config_path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise StorageInitError("config file must be a regular non-symlink file")
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise StorageInitError("config file must contain a JSON object")
    root_val = raw.get("storage_root", str(storage_root))
    min_val = raw.get("min_free_gib", min_free_gib)
    prof_val = raw.get("topology_profile", topology_profile)
    if (
        not isinstance(root_val, str)
        or not isinstance(min_val, int | float)
        or min_val <= 0
        or prof_val not in ALLOWED_TOPOLOGIES
    ):
        raise StorageInitError("config storage_root, min_free_gib, or topology_profile is invalid")
    resolved_profile: TopologyProfile = (
        "enterprise-5vmdk" if prof_val == "enterprise-5vmdk" else "single-disk-standard"
    )
    custom = raw.get("directories")
    if custom is None:
        return Path(root_val), float(min_val), ALL_SPECS, resolved_profile
    if not isinstance(custom, list) or not custom:
        raise StorageInitError("config directories must be a non-empty list")
    specs: list[DirSpec] = []
    for entry in custom:
        if not isinstance(entry, dict):
            raise StorageInitError("directory spec must be an object")
        rel, uid, gid, m_raw = (
            entry.get("rel_path"),
            entry.get("uid"),
            entry.get("gid"),
            entry.get("mode"),
        )
        if (
            not isinstance(rel, str)
            or not isinstance(uid, int)
            or not isinstance(gid, int)
            or not isinstance(m_raw, str | int)
        ):
            raise StorageInitError("directory spec fields are invalid")
        specs.append(DirSpec(rel, uid, gid, int(m_raw, 8) if isinstance(m_raw, str) else m_raw))
    return Path(root_val), float(min_val), tuple(specs), resolved_profile


def _atomic_write_state(
    state_path: Path, payload: dict[str, object], owner: tuple[int, int]
) -> None:
    _ensure_no_symlink_chain(state_path.parent)
    state_path.parent.mkdir(parents=True, mode=0o750, exist_ok=True)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp = state_path.parent / f".tmp-{state_path.name}-{secrets.token_hex(8)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(fd, raw)
        if os.geteuid() == 0:
            os.fchown(fd, owner[0], owner[1])
        os.fchmod(fd, 0o600)
        os.fsync(fd)
    except Exception:
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
    os.close(fd)
    os.replace(tmp, state_path)


def _verify_vmdk_mount_isolation(
    storage_root: Path,
    *,
    allow_current_owner: bool,
    topology_profile: TopologyProfile,
) -> None:
    """在 enterprise-5vmdk 模式下前置校验五盘独立挂载隔离，防止在根分区建目录或落盘状态。"""
    if topology_profile != "enterprise-5vmdk":
        return
    mount_errors = _inspect_mount_isolation(
        storage_root,
        etc_dir=storage_root / ".force-enterprise-5vmdk-check",
        allow_current_owner=allow_current_owner,
    )
    if mount_errors:
        raise StorageInitError(
            f"enterprise-5vmdk mount isolation check failed: {mount_errors}"
        )


def plan_storage(
    storage_root: Path = DEFAULT_STORAGE_ROOT,
    *,
    min_free_gib: float = 5.0,
    specs: tuple[DirSpec, ...] = ALL_SPECS,
    allow_current_owner: bool = False,
    topology_profile: TopologyProfile = "enterprise-5vmdk",
) -> dict[str, object]:
    _ensure_no_symlink_chain(storage_root)
    _verify_vmdk_mount_isolation(
        storage_root,
        allow_current_owner=allow_current_owner,
        topology_profile=topology_profile,
    )
    probe = storage_root
    while not probe.exists():
        probe = probe.parent
    vfs = os.statvfs(probe)
    free_gib = round((vfs.f_bavail * vfs.f_frsize) / GIB, 3)
    if free_gib < min_free_gib:
        raise StorageInitError(f"insufficient free space: {free_gib} GiB < {min_free_gib} GiB")

    actions: list[dict[str, object]] = []
    for spec in specs:
        target = storage_root if not spec.rel_path else storage_root / spec.rel_path
        _ensure_no_symlink_chain(target)
        uid = os.geteuid() if allow_current_owner else spec.uid
        gid = os.getegid() if allow_current_owner else spec.gid
        if not target.exists():
            op = "create"
        else:
            st = os.lstat(target)
            owner_ok = (
                st.st_uid == uid
                if allow_current_owner
                else (st.st_uid, st.st_gid) == (uid, gid)
            )
            same = stat.S_IMODE(st.st_mode) == spec.mode and owner_ok
            op = "keep" if same else "reconcile"
        actions.append(
            {"action": op, "gid": gid, "mode": oct(spec.mode), "path": str(target), "uid": uid}
        )
    return {
        "actions": actions,
        "free_gib": free_gib,
        "status": "planned",
        "storage_root": str(storage_root),
        "topology_profile": topology_profile,
    }


def apply_storage(
    storage_root: Path = DEFAULT_STORAGE_ROOT,
    *,
    etc_dir: Path = DEFAULT_ETC_DIR,
    min_free_gib: float = 5.0,
    specs: tuple[DirSpec, ...] = ALL_SPECS,
    allow_current_owner: bool = False,
    topology_profile: TopologyProfile = "enterprise-5vmdk",
) -> dict[str, object]:
    if os.geteuid() != 0 and not allow_current_owner:
        raise StorageInitError("root privileges required unless --allow-current-owner is set")
    plan = plan_storage(
        storage_root,
        min_free_gib=min_free_gib,
        specs=specs,
        allow_current_owner=allow_current_owner,
        topology_profile=topology_profile,
    )
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    for spec in specs:
        target = storage_root if not spec.rel_path else storage_root / spec.rel_path
        _ensure_no_symlink_chain(target)
        target.mkdir(parents=True, mode=spec.mode, exist_ok=True)
        fd = os.open(target, dir_flags)
        try:
            if not stat.S_ISDIR(os.fstat(fd).st_mode):
                raise StorageInitError(f"target is not a directory: {target}")
            if not allow_current_owner:
                os.fchown(fd, spec.uid, spec.gid)
            os.fchmod(fd, spec.mode)
            os.fsync(fd)
        finally:
            os.close(fd)

    owner = (os.geteuid(), os.getegid()) if allow_current_owner else (0, 0)
    raw_actions = plan["actions"]
    action_paths = (
        [item["path"] for item in raw_actions if isinstance(item, dict) and "path" in item]
        if isinstance(raw_actions, list)
        else []
    )
    state_payload: dict[str, object] = {
        "directories": action_paths,
        "initialized_at": datetime.now(UTC).isoformat(),
        "min_free_gib": min_free_gib,
        "schema_version": 1,
        "status": "initialized",
        "storage_root": str(storage_root),
        "topology_profile": topology_profile,
    }
    _atomic_write_state(etc_dir / STATE_FILENAME, state_payload, owner)
    verified = verify_storage(
        storage_root,
        etc_dir=etc_dir,
        min_free_gib=min_free_gib,
        allow_current_owner=allow_current_owner,
        expected_topology_profile=topology_profile,
    )
    if verified["status"] != "initialized":
        raise StorageInitError(f"post-apply verification failed: {verified['errors']}")
    return verified


def verify_storage(
    storage_root: Path = DEFAULT_STORAGE_ROOT,
    *,
    etc_dir: Path = DEFAULT_ETC_DIR,
    min_free_gib: float = 5.0,
    allow_current_owner: bool = False,
    expected_topology_profile: TopologyProfile | None = None,
) -> dict[str, object]:
    state_path = etc_dir / STATE_FILENAME
    try:
        st = os.lstat(state_path)
    except FileNotFoundError:
        return {"errors": ["state_missing"], "status": "absent", "storage_root": str(storage_root)}
    if (
        stat.S_ISLNK(st.st_mode)
        or not stat.S_ISREG(st.st_mode)
        or stat.S_IMODE(st.st_mode) != 0o600
    ):
        return {
            "errors": ["state_invalid_mode_or_type"],
            "status": "drifted",
            "storage_root": str(storage_root),
        }
    owner_ok = (
        st.st_uid == os.geteuid()
        if allow_current_owner
        else (st.st_uid, st.st_gid) == (0, 0)
    )
    if not owner_ok:
        return {
            "errors": ["state_invalid_owner"],
            "status": "drifted",
            "storage_root": str(storage_root),
        }
    try:
        state_doc = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {
            "errors": ["state_json_invalid"],
            "status": "drifted",
            "storage_root": str(storage_root),
        }
    stored_profile = (
        state_doc.get("topology_profile", "enterprise-5vmdk")
        if isinstance(state_doc, dict)
        else None
    )
    if stored_profile not in ALLOWED_TOPOLOGIES:
        return {
            "errors": ["state_topology_invalid"],
            "status": "drifted",
            "storage_root": str(storage_root),
        }
    preflight = run_preflight(
        storage_root,
        mode="startup",
        min_free_gib=min_free_gib,
        allow_current_owner=allow_current_owner,
        etc_dir=etc_dir,
    )
    raw_errors = preflight["errors"]
    errors = list(raw_errors) if isinstance(raw_errors, list) else []
    if expected_topology_profile is not None and stored_profile != expected_topology_profile:
        errors.append(f"topology_profile_mismatch:{stored_profile}!={expected_topology_profile}")
    return {
        "checked_directories": preflight["checked_directories"],
        "errors": errors,
        "free_gib": preflight["free_gib"],
        "state_path": str(state_path),
        "status": "initialized" if not errors else "drifted",
        "storage_root": str(storage_root),
        "topology_profile": stored_profile,
    }


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("plan", "apply", "verify", "status"))
    p.add_argument("--storage-root", type=Path, default=DEFAULT_STORAGE_ROOT)
    p.add_argument("--etc-dir", type=Path, default=DEFAULT_ETC_DIR)
    p.add_argument("--config", type=Path, default=None)
    p.add_argument("--min-free-gib", type=float, default=5.0)
    p.add_argument(
        "--topology-profile",
        choices=ALLOWED_TOPOLOGIES,
        default=None,
    )
    p.add_argument("--allow-current-owner", action="store_true")
    args = p.parse_args(argv)
    try:
        explicit_profile: TopologyProfile | None = (
            None
            if args.topology_profile is None
            else (
                "enterprise-5vmdk"
                if args.topology_profile == "enterprise-5vmdk"
                else "single-disk-standard"
            )
        )
        root, min_free, specs, resolved_profile = _load_layout_config(
            args.config,
            args.storage_root,
            args.min_free_gib,
            explicit_profile or "enterprise-5vmdk",
        )
        allow_owner = bool(args.allow_current_owner)
        if args.action == "plan":
            code, res = 0, plan_storage(
                root,
                specs=specs,
                min_free_gib=min_free,
                allow_current_owner=allow_owner,
                topology_profile=resolved_profile,
            )
        elif args.action == "apply":
            code, res = 0, apply_storage(
                root,
                etc_dir=args.etc_dir,
                specs=specs,
                min_free_gib=min_free,
                allow_current_owner=allow_owner,
                topology_profile=resolved_profile,
            )
        else:
            res = verify_storage(
                root,
                etc_dir=args.etc_dir,
                min_free_gib=min_free,
                allow_current_owner=allow_owner,
                expected_topology_profile=explicit_profile,
            )
            code = 0 if res["status"] == "initialized" else 1
    except Exception as exc:
        print(
            json.dumps({"error": str(exc), "status": "failed"}, ensure_ascii=False, sort_keys=True)
        )
        return 1
    print(json.dumps(res, ensure_ascii=False, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
