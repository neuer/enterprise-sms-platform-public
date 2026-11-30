"""针对 initialize_production_storage 各拆分子模块的全分支隔离单元测试。"""

from __future__ import annotations

import copy
import errno
import importlib
import io
import json
import os
import stat
import struct
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "deploy/scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

NOW = datetime(2026, 8, 25, 9, 0, tzinfo=UTC)
UUIDS: dict[str, str] = {
    "docker": "11111111-1111-4111-8111-111111111111",
    "postgres": "22222222-2222-4222-8222-222222222222",
    "redis": "33333333-3333-4333-8333-333333333333",
    "runtime": "44444444-4444-4444-8444-444444444444",
}
ROOT_UUID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
ROOT_LVM_BY_ID = "/dev/disk/by-id/dm-uuid-LVM-" + "A" * 64
OS_FSTAB = (
    f"{ROOT_LVM_BY_ID} / ext4 defaults 0 1\n"
    "/dev/disk/by-uuid/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa /boot ext4 defaults 0 1\n"
    "/dev/disk/by-uuid/ABCD-1234 /boot/efi vfat defaults 0 1\n"
    "/swap.img none swap sw 0 0\n"
)


def ips_module() -> ModuleType:
    return importlib.import_module("initialize_production_storage")


def build_manifest_dict(*, not_after: datetime | None = None) -> dict[str, object]:
    devices: dict[str, object] = {
        "os": {
            "by_id": "/dev/disk/by-id/scsi-os-serial",
            "expected_serial": "os-serial",
        }
    }
    for role in ("docker", "postgres", "redis", "runtime"):
        devices[role] = {
            "by_id": f"/dev/disk/by-id/scsi-{role}-serial",
            "expected_serial": f"{role}-serial",
            "filesystem_uuid": UUIDS[role],
        }
    return {
        "change_id": "CHG-20260825-001",
        "devices": devices,
        "not_after": (not_after or NOW + timedelta(hours=8)).isoformat(),
        "reviewer": "infra-reviewer",
        "schema_version": 1,
    }


def make_manifest(mod: ModuleType) -> Any:
    raw = json.dumps(build_manifest_dict(), separators=(",", ":"), sort_keys=True).encode()
    return mod.parse_manifest(raw, now=NOW)


def make_observation(
    mod: ModuleType,
    role: str,
    index: int,
    *,
    blank: bool = False,
    mount_base: Path | None = None,
) -> Any:
    spec = mod.SPECS_BY_ROLE[role]
    mount_str = str(spec.mount_path if mount_base is None else mount_base / role)
    return mod.DeviceObservation(
        role=role,
        by_id=Path(f"/dev/disk/by-id/scsi-{role}-serial"),
        resolved_path=Path(f"/dev/sd{chr(ord('a') + index)}"),
        size_bytes=spec.nominal_bytes,
        serial=f"{role}-serial",
        wwn=f"wwn-{role}",
        major_minor=f"8:{index * 16}",
        filesystem="" if role == "os" or blank else "xfs",
        label="" if role == "os" or blank else spec.label,
        filesystem_uuid="" if role == "os" or blank else UUIDS[role],
        mountpoints=() if role == "os" or blank else (mount_str,),
        identity_sha256=f"{index + 1:064x}",
    )


def make_canonical_plan(
    mod: ModuleType,
    *,
    fstab_bytes: bytes = OS_FSTAB.encode("ascii"),
    fstab_ino: int = 42,
    script_digest: str = "a" * 64,
) -> tuple[dict[str, object], str, dict[str, Any]]:
    manifest = make_manifest(mod)
    observations = {
        role: make_observation(mod, role, idx, blank=(role != "os"))
        for idx, role in enumerate(("os", "docker", "postgres", "redis", "runtime"))
    }
    devices: list[dict[str, object]] = []
    for spec in mod.ROLE_SPECS:
        payload = observations[spec.role].plan_payload()
        if spec.role != "os":
            payload["filesystem_uuid"] = UUIDS[spec.role]
        devices.append(payload)
    canonical: dict[str, object] = {
        "change_id": manifest.change_id,
        "devices": devices,
        "filesystem_layout": (
            "ubuntu_gpt_efi_boot_single_pv_single_root_lv_swapfile_"
            "plus_four_whole_device_xfs_data_disks"
        ),
        "fstab": {
            "inode": fstab_ino,
            "mode": "0644",
            "sha256": mod._sha256(fstab_bytes),
        },
        "host_identity": {
            "boot_id": "11111111-1111-1111-8111-111111111111",
            "machine_id_sha256": "b" * 64,
            "product_uuid_sha256": "c" * 64,
        },
        "manifest_sha256": manifest.sha256,
        "not_after": manifest.not_after.isoformat(),
        "plan_schema_version": mod.PLAN_SCHEMA_VERSION,
        "reviewer": manifest.reviewer,
        "root_filesystem_uuid": ROOT_UUID,
        "script_sha256": script_digest,
    }
    digest = mod._sha256(mod._canonical_json(canonical))
    return canonical, digest, observations


# ---------------------------------------------------------------------------
# 1. Contracts: manifest / UUID / lsblk / topology parsing
# ---------------------------------------------------------------------------


def test_ips_lookup_falls_back_to_import_when_absent_from_sys_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = ips_module()
    contracts = importlib.import_module("initialize_production_storage_contracts")
    monkeypatch.delitem(sys.modules, "initialize_production_storage")
    reimported = contracts._ips()
    assert reimported.__name__ == "initialize_production_storage"
    monkeypatch.setitem(sys.modules, "initialize_production_storage", original)


def test_uuid_not_after_and_by_id_validation_error_branches() -> None:
    mod = ips_module()

    with pytest.raises(mod.StorageInitializationError, match="bad_uuid"):
        mod._parse_any_canonical_uuid(123, code="bad_uuid")
    with pytest.raises(mod.StorageInitializationError, match="bad_uuid"):
        mod._parse_any_canonical_uuid("not-a-uuid", code="bad_uuid")

    for bad_expiry in (123, "x" * 65, "not-iso", "2026-08-25T10:00:00"):
        with pytest.raises(mod.StorageInitializationError, match="manifest_expiry_invalid"):
            mod._parse_not_after(bad_expiry, now=NOW, allow_expired_recovery=False)

    for bad_by_id in (
        123,
        "/dev/disk/by-id/bad\x00name",
        "/dev/disk/by-id/bad\nname",
        "/dev/disk/by-id/ab",
        "/dev/disk/by-id/scsi-disk-part1",
    ):
        with pytest.raises(mod.StorageInitializationError, match="manifest_by_id_invalid"):
            mod._safe_by_id(bad_by_id)


def test_parse_manifest_rejects_every_schema_and_uniqueness_violation() -> None:
    mod = ips_module()

    with pytest.raises(mod.StorageInitializationError, match="manifest_too_large"):
        mod.parse_manifest(b"x" * (mod.MAX_MANIFEST_BYTES + 1), now=NOW)
    with pytest.raises(mod.StorageInitializationError, match="manifest_json_invalid"):
        mod.parse_manifest(b"{bad", now=NOW)
    with pytest.raises(mod.StorageInitializationError, match="manifest_schema_invalid"):
        mod.parse_manifest(b"[]", now=NOW)

    bad_ver = build_manifest_dict()
    bad_ver["schema_version"] = 2
    with pytest.raises(mod.StorageInitializationError, match="manifest_schema_invalid"):
        mod.parse_manifest(json.dumps(bad_ver).encode(), now=NOW)

    bad_rev = build_manifest_dict()
    bad_rev["reviewer"] = "x"
    with pytest.raises(mod.StorageInitializationError, match="manifest_reviewer_invalid"):
        mod.parse_manifest(json.dumps(bad_rev).encode(), now=NOW)

    bad_devs = build_manifest_dict()
    bad_devs["devices"] = {}
    with pytest.raises(mod.StorageInitializationError, match="manifest_devices_invalid"):
        mod.parse_manifest(json.dumps(bad_devs).encode(), now=NOW)

    bad_dev_keys = build_manifest_dict()
    cast(dict[str, object], bad_dev_keys["devices"])["os"] = {"by_id": "/dev/disk/by-id/abc"}
    with pytest.raises(mod.StorageInitializationError, match="manifest_device_schema_invalid"):
        mod.parse_manifest(json.dumps(bad_dev_keys).encode(), now=NOW)

    bad_serial = build_manifest_dict()
    cast(dict[str, dict[str, object]], bad_serial["devices"])["os"]["expected_serial"] = " pad "
    with pytest.raises(mod.StorageInitializationError, match="manifest_serial_invalid"):
        mod.parse_manifest(json.dumps(bad_serial).encode(), now=NOW)

    dup_serial = build_manifest_dict()
    cast(dict[str, dict[str, object]], dup_serial["devices"])["docker"]["expected_serial"] = (
        "os-serial"
    )
    with pytest.raises(mod.StorageInitializationError, match="manifest_device_identity_reused"):
        mod.parse_manifest(json.dumps(dup_serial).encode(), now=NOW)

    dup_uuid = build_manifest_dict()
    cast(dict[str, dict[str, object]], dup_uuid["devices"])["postgres"]["filesystem_uuid"] = (
        UUIDS["docker"]
    )
    with pytest.raises(mod.StorageInitializationError, match="manifest_filesystem_uuid_reused"):
        mod.parse_manifest(json.dumps(dup_uuid).encode(), now=NOW)


def test_parse_lsblk_and_topology_helpers_cover_valid_and_invalid_inputs() -> None:
    mod = ips_module()

    assert mod._parse_bool("1", code="b") is True
    assert mod._parse_bool("0", code="b") is False
    assert mod._parse_bool(None, code="b") is False
    with pytest.raises(mod.StorageInitializationError, match="b"):
        mod._parse_bool("maybe", code="b")

    assert mod._parse_nonnegative_int("42", code="i") == 42
    assert mod._parse_optional_nonnegative_int(None, code="i") == 0
    for bad_int in (True, -1, "abc"):
        with pytest.raises(mod.StorageInitializationError, match="i"):
            mod._parse_nonnegative_int(bad_int, code="i")

    assert mod._parse_mountpoints(None) == ()
    assert mod._parse_mountpoints("/mnt/a") == ("/mnt/a",)
    assert mod._parse_mountpoints([None, "", "/mnt/b"]) == ("/mnt/b",)
    with pytest.raises(mod.StorageInitializationError, match="lsblk_mountpoints_invalid"):
        mod._parse_mountpoints(["/mnt/bad\n"])

    with pytest.raises(mod.StorageInitializationError, match="lsblk_json_invalid"):
        mod.parse_lsblk(b"{")
    for bad_top in (b"[]", b"{}", b'{"blockdevices": []}'):
        with pytest.raises(mod.StorageInitializationError, match="lsblk_shape_invalid"):
            mod.parse_lsblk(bad_top)

    for bad_node in (
        "not-dict",
        {"path": "/dev/sda"},
        {"path": "sda", "type": "disk", "maj:min": "8:0"},
        {"path": "/dev/sda", "type": "disk", "maj:min": "bad"},
        {"path": "/dev/sda", "type": "disk", "maj:min": "8:0", "children": "bad"},
        {"path": "/dev/sda", "type": "disk", "maj:min": "8:0", "serial": "bad\n"},
    ):
        with pytest.raises(mod.StorageInitializationError, match="lsblk_shape_invalid"):
            mod._parse_block_node(bad_node)

    raw_lsblk = json.dumps(
        {
            "blockdevices": [
                {
                    "path": "/dev/sda",
                    "type": "disk",
                    "maj:min": "8:0",
                    "size": "1024",
                    "ro": False,
                    "rm": 0,
                    "serial": "s1",
                    "wwn": None,
                    "fstype": "xfs",
                    "label": "lbl",
                    "uuid": UUIDS["docker"].upper(),
                    "mountpoints": [None, "/data"],
                    "children": None,
                    "partn": "1",
                    "start": 2048,
                    "log-sec": 512,
                }
            ]
        }
    ).encode()
    nodes = mod.parse_lsblk(raw_lsblk)
    assert len(nodes) == 1 and nodes[0].filesystem_uuid == UUIDS["docker"]

    dup_child = replace(nodes[0], children=(nodes[0],))
    with pytest.raises(mod.StorageInitializationError, match="lsblk_device_identity_reused"):
        mod._flatten_nodes((dup_child,))

    with pytest.raises(mod.StorageInitializationError, match="block_topology_invalid"):
        mod._ancestor_chain("8:0", {"8:0": "8:0"})
    with pytest.raises(mod.StorageInitializationError, match="block_topology_invalid"):
        mod._ancestor_chain("9:9", {"8:0": None})


# ---------------------------------------------------------------------------
# 2. IO primitives: SubprocessRunner, TTY, secure files, atomic ops, fstab
# ---------------------------------------------------------------------------


def test_subprocess_runner_handles_invalid_args_fds_errors_and_oversize_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = ips_module()
    runner = mod.SubprocessRunner()

    assert runner.run((), timeout_seconds=5) == mod.CommandResult(126)
    assert runner.run(("relative/bin",), timeout_seconds=5) == mod.CommandResult(126)
    assert runner.run(("/usr/bin/true",), timeout_seconds=5, pass_fds=(-1,)) == (
        mod.CommandResult(126)
    )
    assert runner.run(("/usr/bin/true",), timeout_seconds=5, pass_fds=(3, 3)) == (
        mod.CommandResult(126)
    )

    def raise_fnf(*args: object, **kwargs: object) -> object:
        raise FileNotFoundError

    monkeypatch.setattr(mod.subprocess, "run", raise_fnf)
    assert runner.run(("/usr/bin/missing",), timeout_seconds=5) == mod.CommandResult(127)

    def raise_timeout(*args: object, **kwargs: object) -> object:
        raise subprocess.TimeoutExpired(cmd="/usr/bin/slow", timeout=5)

    monkeypatch.setattr(mod.subprocess, "run", raise_timeout)
    assert runner.run(("/usr/bin/slow",), timeout_seconds=5) == mod.CommandResult(124)

    def raise_oserror(*args: object, **kwargs: object) -> object:
        raise OSError("boom")

    monkeypatch.setattr(mod.subprocess, "run", raise_oserror)
    assert runner.run(("/usr/bin/fail",), timeout_seconds=5) == mod.CommandResult(126)

    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 0, b"x" * (mod.MAX_COMMAND_OUTPUT_BYTES + 1), b""
        ),
    )
    assert runner.run(("/usr/bin/big",), timeout_seconds=5) == mod.CommandResult(125)


def test_tty_confirmation_reader_rejects_unavailable_non_tty_and_mismatched_answers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    mod = ips_module()
    reader = mod.TtyConfirmationReader()
    plan = SimpleNamespace(
        observations={
            role: SimpleNamespace(serial=f"{role}-serial") for role in mod.DATA_ROLES
        },
        confirmation_token="ERASE-4-DATA-DISKS-host-abcdef0123456789",
    )

    real_open = os.open
    monkeypatch.setattr(
        mod.os, "open", lambda *a, **kw: (_ for _ in ()).throw(OSError("no tty"))
    )
    with pytest.raises(mod.StorageInitializationError, match="controlling_tty_required"):
        reader.confirm(plan)  # type: ignore[arg-type]

    reg_file = tmp_path / "not-a-tty"
    reg_file.write_text("x\n", encoding="utf-8")
    monkeypatch.setattr(mod.os, "open", lambda _p, _f: real_open(reg_file, os.O_RDWR))
    with pytest.raises(mod.StorageInitializationError, match="controlling_tty_required"):
        reader.confirm(plan)  # type: ignore[arg-type]

    for bad_lines in (
        ["wrong-serial"],
        [*(f"{role}-serial" for role in mod.DATA_ROLES), "wrong-final"],
    ):
        read_fd, write_fd = os.pipe()
        os.write(write_fd, ("\n".join(bad_lines) + "\n").encode())
        os.close(write_fd)
        out_file = tmp_path / f"out-{len(bad_lines)}"
        out_fd = real_open(out_file, os.O_RDWR | os.O_CREAT, 0o600)
        duped = iter((read_fd, out_fd))
        monkeypatch.setattr(
            mod.os,
            "open",
            lambda _p, _f, target=out_file: real_open(target, os.O_RDWR),
        )
        monkeypatch.setattr(mod.os, "isatty", lambda _fd: True)
        monkeypatch.setattr(mod.os, "dup", lambda _fd, it=duped: next(it))
        with pytest.raises(
            mod.StorageInitializationError, match="interactive_confirmation_failed"
        ):
            reader.confirm(plan)  # type: ignore[arg-type]


def test_secure_regular_read_and_fsync_existing_cover_all_guards(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    mod = ips_module()
    missing = tmp_path / "missing"
    with pytest.raises(mod.StorageInitializationError, match="secure_file_unavailable"):
        mod._read_regular_secure(
            missing, maximum_bytes=64, expected_uid=0, modes=frozenset({0o600})
        )

    target = tmp_path / "cfg.json"
    target.write_bytes(b"hello")
    target.chmod(0o600)

    def fake_fstat_factory(st_gid: int = 0, st_mode: int = stat.S_IFREG | 0o600) -> Any:
        real = target.lstat()
        return SimpleNamespace(
            st_mode=st_mode,
            st_nlink=1,
            st_uid=real.st_uid,
            st_gid=st_gid,
            st_dev=real.st_dev,
            st_ino=real.st_ino,
        )

    monkeypatch.setattr(mod.os, "fstat", lambda _fd: fake_fstat_factory(st_gid=0))
    payload, _ = mod._read_regular_secure(
        target, maximum_bytes=10, expected_uid=os.getuid(), modes=frozenset({0o600})
    )
    assert payload == b"hello"

    with pytest.raises(mod.StorageInitializationError, match="secure_file_too_large"):
        mod._read_regular_secure(
            target, maximum_bytes=3, expected_uid=os.getuid(), modes=frozenset({0o600})
        )

    monkeypatch.setattr(mod.os, "fstat", lambda _fd: fake_fstat_factory(st_gid=99))
    with pytest.raises(mod.StorageInitializationError, match="secure_file_unsafe"):
        mod._read_regular_secure(
            target, maximum_bytes=10, expected_uid=os.getuid(), modes=frozenset({0o600})
        )

    with pytest.raises(mod.StorageInitializationError, match="secure_file_unavailable"):
        mod._fsync_existing_regular_secure(
            missing,
            expected_payload=b"hello",
            maximum_bytes=10,
            expected_uid=os.getuid(),
            modes=frozenset({0o600}),
            mismatch_code="mismatch",
        )

    with pytest.raises(mod.StorageInitializationError, match="secure_file_unsafe"):
        mod._fsync_existing_regular_secure(
            target,
            expected_payload=b"hello",
            maximum_bytes=10,
            expected_uid=os.getuid(),
            modes=frozenset({0o600}),
            mismatch_code="mismatch",
        )

    monkeypatch.setattr(mod.os, "fstat", lambda _fd: fake_fstat_factory(st_gid=0))
    monkeypatch.setattr(mod.os, "fsync", lambda _fd: None)
    mod._fsync_directory(tmp_path)
    mod._fsync_existing_regular_secure(
        target,
        expected_payload=b"hello",
        maximum_bytes=10,
        expected_uid=os.getuid(),
        modes=frozenset({0o600}),
        mismatch_code="custom_mismatch",
    )

    with pytest.raises(mod.StorageInitializationError, match="secure_file_too_large"):
        mod._fsync_existing_regular_secure(
            target,
            expected_payload=b"hello",
            maximum_bytes=2,
            expected_uid=os.getuid(),
            modes=frozenset({0o600}),
            mismatch_code="custom_mismatch",
        )

    with pytest.raises(mod.StorageInitializationError, match="custom_mismatch"):
        mod._fsync_existing_regular_secure(
            target,
            expected_payload=b"other",
            maximum_bytes=10,
            expected_uid=os.getuid(),
            modes=frozenset({0o600}),
            mismatch_code="custom_mismatch",
        )

    monkeypatch.setattr(
        mod.os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError("io fail"))
    )
    with pytest.raises(mod.StorageInitializationError, match="secure_file_sync_failed"):
        mod._fsync_existing_regular_secure(
            target,
            expected_payload=b"hello",
            maximum_bytes=10,
            expected_uid=os.getuid(),
            modes=frozenset({0o600}),
            mismatch_code="custom_mismatch",
        )


def test_atomic_write_create_renameat2_and_directory_helpers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    mod = ips_module()
    monkeypatch.setattr(mod.os, "fchown", lambda *a: None)
    monkeypatch.setattr(mod, "_fsync_directory", lambda _p: None)

    out = tmp_path / "intent.json"
    mod._atomic_write(out, b"{}\n", mode=0o600, uid=0, gid=0)
    assert out.read_bytes() == b"{}\n"

    orig_write = os.write
    monkeypatch.setattr(
        mod.os, "write", lambda *a: (_ for _ in ()).throw(OSError("disk full"))
    )
    with pytest.raises(OSError, match="disk full"):
        mod._atomic_write(out, b"{}\n", mode=0o600, uid=0, gid=0)
    monkeypatch.setattr(mod.os, "write", orig_write)

    monkeypatch.setattr(
        mod,
        "_rename_noreplace",
        lambda _s, _t: (_ for _ in ()).throw(FileExistsError("exists")),
    )
    with pytest.raises(mod.StorageInitializationError, match="atomic_target_exists"):
        mod._atomic_create(tmp_path / "state.json", b"{}\n", mode=0o600, uid=0, gid=0)

    monkeypatch.setattr(
        mod, "_rename_noreplace", lambda _s, _t: (_ for _ in ()).throw(OSError("io"))
    )
    with pytest.raises(mod.StorageInitializationError, match="atomic_publish_failed"):
        mod._atomic_create(tmp_path / "state.json", b"{}\n", mode=0o600, uid=0, gid=0)

    monkeypatch.undo()

    class FakeLibc:
        def __init__(self, rc: int) -> None:
            self.renameat2 = lambda *_args: rc

    monkeypatch.setattr(mod.ctypes, "CDLL", lambda *_a, **_kw: SimpleNamespace())
    with pytest.raises(mod.StorageInitializationError, match="rename_noreplace_unavailable"):
        mod._renameat2()

    monkeypatch.setattr(mod.ctypes, "CDLL", lambda *_a, **_kw: FakeLibc(0))
    mod._rename_noreplace(tmp_path / "a", tmp_path / "b")

    monkeypatch.setattr(mod.ctypes, "CDLL", lambda *_a, **_kw: FakeLibc(-1))
    monkeypatch.setattr(mod.ctypes, "get_errno", lambda: errno.EEXIST)
    with pytest.raises(FileExistsError):
        mod._rename_noreplace(tmp_path / "a", tmp_path / "b")

    monkeypatch.setattr(mod.ctypes, "get_errno", lambda: errno.EACCES)
    with pytest.raises(OSError):
        mod._rename_noreplace(tmp_path / "a", tmp_path / "b")

    monkeypatch.setattr(mod, "MAX_CONTROL_FILE_BYTES", 4)
    with pytest.raises(mod.StorageInitializationError, match="control_file_too_large"):
        mod._control_payload({"key": "value"})


def test_fixed_directory_path_chain_and_fstab_safety_branches(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    mod = ips_module()
    uid, gid = os.getuid(), os.getgid()
    monkeypatch.setattr(mod, "_fsync_directory", lambda _p: None)

    created = tmp_path / "sub"
    mod._create_fixed_directory(created, uid=uid, gid=gid, mode=0o700)
    assert mod._directory_is_empty(created) is True
    (created / "item").write_text("x", encoding="utf-8")
    assert mod._directory_is_empty(created) is False

    with pytest.raises(mod.StorageInitializationError, match="directory_contract_mismatch"):
        mod._create_fixed_directory(created, uid=uid, gid=gid, mode=0o750)

    with pytest.raises(mod.StorageInitializationError, match="directory_parent_unsafe"):
        mod._create_fixed_directory(tmp_path / "missing-p/child", uid=uid, gid=gid, mode=0o700)

    link_parent = tmp_path / "link-parent"
    link_parent.symlink_to(created, target_is_directory=True)
    real_lstat = Path.lstat

    def root_safe_lstat(self: Path) -> Any:
        st = real_lstat(self)
        if self == tmp_path or self in tmp_path.parents or self == Path("/"):
            return SimpleNamespace(
                st_mode=stat.S_IFDIR | 0o755,
                st_uid=0,
                st_gid=0,
                st_dev=st.st_dev,
                st_ino=st.st_ino,
            )
        return st

    monkeypatch.setattr(Path, "lstat", root_safe_lstat)
    with pytest.raises(mod.StorageInitializationError, match="path_unavailable"):
        mod._assert_path_chain(tmp_path / "absent/leaf", allow_missing=False)
    assert mod._assert_path_chain(tmp_path / "absent/leaf", allow_missing=True) is False
    with pytest.raises(mod.StorageInitializationError, match="path_chain_symlink"):
        mod._assert_path_chain(link_parent, allow_missing=False)
    regular_leaf = tmp_path / "regular-leaf"
    regular_leaf.write_text("x", encoding="utf-8")
    with pytest.raises(mod.StorageInitializationError, match="path_chain_not_directory"):
        mod._assert_path_chain(regular_leaf, allow_missing=False)
    if uid != 0:
        with pytest.raises(
            mod.StorageInitializationError, match="path_chain_permissions_unsafe"
        ):
            mod._assert_path_chain(created, allow_missing=False)

    with pytest.raises(mod.StorageInitializationError, match="fstab_target_not_canonical"):
        mod._directory_identity_without_symlinks(Path("relative/path"))
    with pytest.raises(mod.StorageInitializationError, match="fstab_target_unavailable"):
        mod._directory_identity_without_symlinks(tmp_path / "no-such-dir")

    for bad_fstab, code in (
        (b"\xff", "fstab_encoding_invalid"),
        (b"only-two /fields\n", "fstab_malformed"),
        (b"/other.swap none swap sw 0 0\n", "fstab_swap_contract_invalid"),
        (b"tmpfs /a/../b tmpfs defaults 0 0\n", "fstab_target_not_canonical"),
    ):
        with pytest.raises(mod.StorageInitializationError, match=code):
            mod._assert_fstab_target_paths_safe(bad_fstab)

    manifest = make_manifest(mod)
    for bad_render, code in (
        (b"\xff", "fstab_encoding_invalid"),
        (b"a\x00b", "fstab_encoding_invalid"),
        (
            OS_FSTAB.encode() + b"# END sms-platform production storage\n",
            "fstab_managed_block_exists",
        ),
        (
            OS_FSTAB.encode() + b"/swap.img none swap sw 0 0\n",
            "fstab_swap_contract_invalid",
        ),
        (
            OS_FSTAB.encode() + b"//bad/src /mnt/x xfs defaults 0 2\n",
            "fstab_source_not_canonical",
        ),
        (
            OS_FSTAB.encode() + b"UUID=1234 /boot ext4 defaults 0 2\n",
            "fstab_target_reused",
        ),
        (
            OS_FSTAB.encode() + f"UUID={UUIDS['docker']} /mnt/x xfs defaults 0 2\n".encode(),
            "fstab_uuid_conflict",
        ),
    ):
        with pytest.raises(mod.StorageInitializationError, match=code):
            mod.render_fstab(bad_render, manifest, "f" * 64)

    no_newline = OS_FSTAB.rstrip("\n").encode()
    rendered = mod.render_fstab(no_newline, manifest, "f" * 64)
    assert b"\n# BEGIN sms-platform production storage" in rendered


# ---------------------------------------------------------------------------
# 3. Preflight: host identity, VM host, tools, time, services, root & fstab
# ---------------------------------------------------------------------------


def test_preflight_host_vm_tools_time_services_and_fstab_sources(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    mod = ips_module()
    script_copy = tmp_path / "init_script.py"
    script_copy.write_bytes(b"#!/usr/bin/python3 -I\n")
    script_copy.chmod(0o755)

    files: dict[Path, bytes] = {
        script_copy: b"#!/usr/bin/python3 -I\n",
        **{
            script_copy.parent / name: f"# {name}\n".encode("ascii")
            for name in mod.SUBMODULE_FILENAMES
        },
        mod.MACHINE_ID_PATH: b"machine-123\n",
        mod.BOOT_ID_PATH: b"11111111-1111-1111-8111-111111111111\n",
        mod.PRODUCT_UUID_PATH: b"22222222-2222-4222-8222-222222222222\n",
        mod.OS_RELEASE_PATH: (
            b'# comment\nID=ubuntu\nVERSION_ID="24.04"\nVERSION_CODENAME=\'noble\'\n'
        ),
        mod.PID1_COMM_PATH: b"systemd\n",
        mod.SYS_VENDOR_PATH: b"VMware, Inc.\n",
    }

    def fake_read_secure(path: Path, **_kw: object) -> tuple[bytes, Any]:
        mode = 0o755 if path == script_copy else 0o644
        return files[path], SimpleNamespace(st_mode=stat.S_IFREG | mode, st_ino=10)

    cmd_outputs: dict[tuple[str, ...], Any] = {
        (mod.SYSTEMD_DETECT_VIRT_BINARY, "--quiet", "--container"): mod.CommandResult(1),
        (mod.SYSTEMD_DETECT_VIRT_BINARY, "--vm"): mod.CommandResult(0, b"vmware\n"),
        (mod.FINDMNT_BINARY, "--noheadings", "--output", "FSTYPE", "--target", "/proc"): (
            mod.CommandResult(0, b"proc\n")
        ),
        (mod.FINDMNT_BINARY, "--noheadings", "--output", "FSTYPE", "--target", "/sys"): (
            mod.CommandResult(0, b"sysfs\n")
        ),
        (mod.FINDMNT_BINARY, "--noheadings", "--output", "FSTYPE", "--target", "/dev"): (
            mod.CommandResult(0, b"devtmpfs\n")
        ),
        (mod.FINDMNT_BINARY, "--noheadings", "--output", "FSTYPE", "--target", "/"): (
            mod.CommandResult(0, b"ext4\n")
        ),
        (mod.FINDMNT_BINARY, "--noheadings", "--output", "UUID", "--target", "/"): (
            mod.CommandResult(0, (ROOT_UUID + "\n").encode())
        ),
        (mod.TIMEDATECTL_BINARY, "show", "--property=Timezone", "--value"): (
            mod.CommandResult(0, b"Asia/Shanghai\n")
        ),
        (mod.TIMEDATECTL_BINARY, "show", "--property=NTPSynchronized", "--value"): (
            mod.CommandResult(0, b"yes\n")
        ),
    }
    for unit in ("docker.service", "docker.socket", "containerd.service", "sms-platform.service"):
        cmd_outputs[(mod.SYSTEMCTL_BINARY, "show", "--property=LoadState", "--value", unit)] = (
            mod.CommandResult(0, b"masked\n")
        )
        cmd_outputs[(mod.SYSTEMCTL_BINARY, "is-active", unit)] = mod.CommandResult(3)

    class MapRunner:
        def run(self, argv: tuple[str, ...], *, timeout_seconds: int, pass_fds: Any = ()) -> Any:
            del timeout_seconds, pass_fds
            return cmd_outputs[tuple(argv)]

    monkeypatch.setattr(mod, "_read_regular_secure", fake_read_secure)
    monkeypatch.setattr(mod.os, "uname", lambda: SimpleNamespace(machine="x86_64", nodename="vm1"))
    monkeypatch.setattr(mod.os, "readlink", lambda _p: "mnt:[100]")
    monkeypatch.setattr(mod, "_assert_same_directory_object", lambda *_a, **_kw: None)

    init = mod.ProductionStorageInitializer(
        runner=MapRunner(), effective_uid=0, now=NOW, script_path=script_copy
    )
    assert len(init._script_sha256()) == 64
    assert init._host_identity()["boot_id"] == "11111111-1111-1111-8111-111111111111"
    init._require_real_vm_host()
    init._require_time_contract()
    init._require_services_stopped()
    assert init._root_filesystem_uuid() == ROOT_UUID

    with pytest.raises(mod.StorageInitializationError, match="root_required"):
        mod.ProductionStorageInitializer(effective_uid=1000)._require_real_vm_host()

    files[mod.BOOT_ID_PATH] = b"not-a-uuid\n"
    with pytest.raises(mod.StorageInitializationError, match="host_identity_invalid"):
        init._host_identity()

    files[mod.OS_RELEASE_PATH] = b"ID=debian\nVERSION_ID=12\nVERSION_CODENAME=bookworm\n"
    with pytest.raises(mod.StorageInitializationError, match="production_os_runtime_required"):
        init._require_real_vm_host()
    files[mod.OS_RELEASE_PATH] = b"ID=ubuntu\nVERSION_ID=24.04\nVERSION_CODENAME=noble\n"

    monkeypatch.setattr(
        mod.os, "readlink", lambda p: "mnt:[1]" if p == mod.PID1_MOUNT_NS else "mnt:[2]"
    )
    with pytest.raises(mod.StorageInitializationError, match="private_mount_namespace_forbidden"):
        init._require_real_vm_host()
    monkeypatch.setattr(mod.os, "readlink", lambda _p: "mnt:[100]")

    files[mod.PID1_COMM_PATH] = b"init\n"
    with pytest.raises(mod.StorageInitializationError, match="systemd_pid1_required"):
        init._require_real_vm_host()
    files[mod.PID1_COMM_PATH] = b"systemd\n"

    files[mod.SYS_VENDOR_PATH] = b"QEMU\n"
    with pytest.raises(mod.StorageInitializationError, match="vmware_host_required"):
        init._require_real_vm_host()
    files[mod.SYS_VENDOR_PATH] = b"VMware, Inc.\n"

    cmd_outputs[(mod.TIMEDATECTL_BINARY, "show", "--property=Timezone", "--value")] = (
        mod.CommandResult(0, b"UTC\n")
    )
    with pytest.raises(mod.StorageInitializationError, match="time_contract_invalid"):
        init._require_time_contract()

    cmd_outputs[(mod.SYSTEMCTL_BINARY, "is-active", "docker.service")] = mod.CommandResult(0)
    with pytest.raises(mod.StorageInitializationError, match="service_active"):
        init._require_services_stopped()

    cmd_outputs[
        (mod.SYSTEMCTL_BINARY, "show", "--property=LoadState", "--value", "docker.service")
    ] = mod.CommandResult(0, b"loaded\n")
    with pytest.raises(mod.StorageInitializationError, match="service_not_masked"):
        init._require_services_stopped()

    monkeypatch.setattr(
        Path,
        "stat",
        lambda _self, **_kw: SimpleNamespace(
            st_mode=stat.S_IFREG | 0o755, st_uid=0, st_rdev=os.makedev(8, 16)
        ),
    )
    monkeypatch.setattr(mod, "_renameat2", lambda: object())
    init._require_tools()

    monkeypatch.setattr(
        Path,
        "stat",
        lambda _self, **_kw: SimpleNamespace(st_mode=stat.S_IFREG | 0o777, st_uid=0),
    )
    with pytest.raises(mod.StorageInitializationError, match="required_tool_unsafe"):
        init._require_tools()


def test_fstab_source_resolution_findmnt_and_plan_fstab_matching(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    mod = ips_module()
    outputs: dict[tuple[str, ...], Any] = {
        (mod.BLKID_BINARY, "-U", UUIDS["docker"]): mod.CommandResult(0, b"/dev/sdb\n"),
        (mod.FINDMNT_BINARY, "--verify", "--tab-file", str(tmp_path / "fstab")): (
            mod.CommandResult(0, b"")
        ),
        (
            mod.FINDMNT_BINARY,
            "--json",
            "--bytes",
            "--output",
            "SOURCE,TARGET,FSTYPE,OPTIONS,FSROOT,MAJ:MIN,SIZE",
            "--target",
            "/data",
        ): mod.CommandResult(
            0, json.dumps({"filesystems": [{"target": "/data", "maj:min": "8:16"}]}).encode()
        ),
    }

    class StubRunner:
        def run(self, argv: tuple[str, ...], *, timeout_seconds: int, pass_fds: Any = ()) -> Any:
            del timeout_seconds, pass_fds
            return outputs[tuple(argv)]

    monkeypatch.setattr(
        Path,
        "stat",
        lambda _self, **_kw: SimpleNamespace(
            st_mode=stat.S_IFBLK | 0o660, st_rdev=os.makedev(8, 16)
        ),
    )
    fstab_file = tmp_path / "fstab"
    init = mod.ProductionStorageInitializer(
        runner=StubRunner(), fstab_path=fstab_file, effective_uid=0
    )

    assert init._fstab_source_major_minor("/swap.img", "swap") is None
    assert init._fstab_source_major_minor("tmpfs", "tmpfs") is None
    assert init._fstab_source_major_minor("/dev/sdb", "xfs") == "8:16"
    assert init._fstab_source_major_minor(f"UUID={UUIDS['docker']}", "xfs") == "8:16"
    assert init._fstab_source_major_minor("PARTUUID=part-1", "xfs") == "8:16"

    with pytest.raises(mod.StorageInitializationError, match="fstab_source_invalid"):
        init._fstab_source_major_minor("UUID=bad space", "xfs")
    with pytest.raises(mod.StorageInitializationError, match="fstab_source_invalid"):
        init._fstab_source_major_minor("PARTLABEL=bad space", "xfs")
    with pytest.raises(mod.StorageInitializationError, match="fstab_source_unsupported"):
        init._fstab_source_major_minor("nfs:/export", "nfs")

    assert init._findmnt_record(Path("/data")) == {"target": "/data", "maj:min": "8:16"}
    for bad_findmnt in (b"{bad", b"{}", b'{"filesystems": []}', b'{"filesystems": [1]}'):
        outputs[
            (
                mod.FINDMNT_BINARY,
                "--json",
                "--bytes",
                "--output",
                "SOURCE,TARGET,FSTYPE,OPTIONS,FSROOT,MAJ:MIN,SIZE",
                "--target",
                "/data",
            )
        ] = mod.CommandResult(0, bad_findmnt)
        with pytest.raises(mod.StorageInitializationError, match="mount_readback_invalid"):
            init._findmnt_record(Path("/data"))

    payload = OS_FSTAB.encode("ascii")
    monkeypatch.setattr(
        mod,
        "_read_regular_secure",
        lambda *_a, **_kw: (payload, SimpleNamespace(st_ino=42, st_mode=stat.S_IFREG | 0o644)),
    )
    monkeypatch.setattr(mod, "_assert_fstab_target_paths_safe", lambda _b: None)
    plan_ok = {"fstab": {"inode": 42, "mode": "0644", "sha256": mod._sha256(payload)}}
    init._assert_fstab_matches_plan(plan_ok)

    with pytest.raises(mod.StorageInitializationError, match="stored_plan_invalid"):
        init._assert_fstab_matches_plan({"fstab": {}})
    with pytest.raises(mod.StorageInitializationError, match="fstab_changed_since_plan"):
        init._assert_fstab_matches_plan(
            {"fstab": {"inode": 99, "mode": "0644", "sha256": mod._sha256(payload)}}
        )


# ---------------------------------------------------------------------------
# 4. State: block probes, locks, control/intent/state persistence & validation
# ---------------------------------------------------------------------------


def test_block_device_probes_and_zero_sample_checks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    mod = ips_module()
    size = 16 * mod.SAMPLE_BYTES

    outputs: dict[tuple[str, ...], Any] = {
        (mod.WIPEFS_BINARY, "--no-act", "--json", "/dev/sdb"): mod.CommandResult(
            0, b'{"signatures": []}'
        ),
        (mod.BLKID_BINARY, "-p", "-o", "export", "/dev/sdb"): mod.CommandResult(2, b"", b""),
        (mod.FINDMNT_BINARY, "--noheadings", "--output", "MAJ:MIN", "--target", "/"): (
            mod.CommandResult(0, b"252:0\n")
        ),
    }

    class ProbeRunner:
        def run(self, argv: tuple[str, ...], *, timeout_seconds: int, pass_fds: Any = ()) -> Any:
            del timeout_seconds, pass_fds
            return outputs[tuple(argv)]

    init = mod.ProductionStorageInitializer(runner=ProbeRunner(), effective_uid=0)
    assert init._root_major_minor() == "252:0"
    init._assert_blank_signatures(Path("/dev/sdb"))

    outputs[(mod.BLKID_BINARY, "-p", "-o", "export", "/dev/sdb")] = mod.CommandResult(
        2, b"unexpected", b""
    )
    with pytest.raises(mod.StorageInitializationError, match="blkid_blank_probe_invalid"):
        init._assert_blank_signatures(Path("/dev/sdb"))

    outputs[(mod.WIPEFS_BINARY, "--no-act", "--json", "/dev/sdb")] = mod.CommandResult(
        0, b'{"signatures": [{"type": "xfs"}]}'
    )
    with pytest.raises(mod.StorageInitializationError, match="device_signature_present"):
        init._assert_blank_signatures(Path("/dev/sdb"))

    real_open = os.open
    real_close = os.close
    blk_stat = SimpleNamespace(st_mode=stat.S_IFBLK | 0o660, st_rdev=os.makedev(8, 16), st_size=0)
    monkeypatch.setattr(mod.os, "open", lambda *_a, **_kw: 55)
    monkeypatch.setattr(mod.os, "close", lambda _fd: None)
    monkeypatch.setattr(mod.os, "fstat", lambda _fd: blk_stat)
    monkeypatch.setattr(mod.fcntl, "ioctl", lambda _fd, _op, _buf: struct.pack("=Q", size))
    monkeypatch.setattr(mod.os, "pread", lambda _fd, n, _off: b"\0" * n)

    assert init._block_device_size(Path("/dev/sdb")) == size
    init._assert_zero_samples(Path("/dev/sdb"), size)

    monkeypatch.setattr(mod.os, "pread", lambda _fd, n, _off: b"\x01" + b"\0" * (n - 1))
    with pytest.raises(mod.StorageInitializationError, match="device_sample_not_zero"):
        init._assert_zero_samples(Path("/dev/sdb"), size)

    monkeypatch.setattr(mod.os, "pread", lambda _fd, _n, _off: b"\0" * 8)
    with pytest.raises(mod.StorageInitializationError, match="device_sample_short_read"):
        init._assert_zero_samples(Path("/dev/sdb"), size)

    holders_dir = tmp_path / "holders"
    holders_dir.mkdir()
    monkeypatch.setattr(
        mod.os, "open", lambda _p, flags: real_open(holders_dir, flags)
    )
    monkeypatch.setattr(mod.os, "close", real_close)
    init._assert_no_holders("8:16")
    (holders_dir / "dm-0").write_text("", encoding="utf-8")
    with pytest.raises(mod.StorageInitializationError, match="device_has_holders"):
        init._assert_no_holders("8:16")


def test_exclusive_lock_and_intent_state_persistence_contracts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    mod = ips_module()
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    uid = os.getuid()

    monkeypatch.setattr(mod, "_assert_path_chain", lambda *_a, **_kw: True)
    monkeypatch.setattr(mod, "_fsync_directory", lambda _p: None)
    monkeypatch.setattr(mod.os, "fchown", lambda *_a: None)
    monkeypatch.setattr(
        mod, "_rename_noreplace", lambda src, dst: os.rename(src, dst)
    )

    real_fstat = os.fstat
    monkeypatch.setattr(
        mod.os,
        "fstat",
        lambda fd: SimpleNamespace(
            st_mode=stat.S_IFREG | 0o600,
            st_nlink=1,
            st_uid=0,
            st_gid=0,
            st_dev=real_fstat(fd).st_dev,
            st_ino=real_fstat(fd).st_ino,
        ),
    )

    init = mod.ProductionStorageInitializer(
        manifest_path=control / "manifest.json",
        state_path=control / "state.json",
        intent_path=control / "intent.json",
        lock_path=control / "lock",
        fstab_path=tmp_path / "fstab",
        effective_uid=0,
        expected_uid=uid,
    )

    with init._exclusive_lock():
        assert init._active_lock_fd is not None
        with (
            pytest.raises(mod.StorageInitializationError, match="storage_lock_busy"),
            init._exclusive_lock(),
        ):
            pass
    assert init._active_lock_fd is None

    canonical, digest, observations = make_canonical_plan(mod)
    live_plan = mod.LivePlan(
        canonical=canonical,
        sha256=digest,
        observations=observations,
        confirmation_token="unused",
    )
    intent = init._new_intent(live_plan)
    init._write_intent(intent)
    loaded = init._load_intent()
    assert loaded["plan_sha256"] == digest

    with_fstab = {
        **intent,
        "formatted": list(mod.DATA_ROLES),
        "fstab": {
            "backup_path": str(tmp_path / "fstab.sms-platform.1234.bak"),
            "expected_sha256": "1" * 64,
            "original_inode": 42,
            "original_sha256": "2" * 64,
        },
        "phase": "fstab_prepared",
    }
    init._write_intent(with_fstab)
    assert init._load_intent()["phase"] == "fstab_prepared"

    for mutator in (
        lambda d: d.update(phase="unknown"),
        lambda d: d.update(current_role="os"),
        lambda d: d.update(formatted=["postgres"]),
        lambda d: d.update(mounted=["redis"]),
        lambda d: d.update(fstab={"bad": 1}),
        lambda d: cast(dict[str, object], d["fstab"]).update(backup_path="/other/bad.bak"),
    ):
        broken = copy.deepcopy(with_fstab)
        mutator(broken)
        init._write_intent(broken)
        with pytest.raises(mod.StorageInitializationError, match="intent_invalid"):
            init._load_intent()

    init._clear_intent()
    assert not init.intent_path.exists()

    state = {
        "plan": canonical,
        "plan_sha256": digest,
        "state_schema_version": mod.STATE_SCHEMA_VERSION,
        "status": "initialized",
    }
    init._write_state(state)
    validated_plan = init._validate_state(init._read_control(init.state_path))
    assert validated_plan["change_id"] == "CHG-20260825-001"
    reconstructed = init._manifest_from_plan(validated_plan)
    assert reconstructed.devices["docker"].filesystem_uuid == UUIDS["docker"]

    with pytest.raises(mod.StorageInitializationError, match="state_already_exists"):
        init._write_state(state)
    with pytest.raises(mod.StorageInitializationError, match="state_invalid"):
        init._validate_state({"bad": 1})
    with pytest.raises(mod.StorageInitializationError, match="state_invalid"):
        init._validate_state({**state, "status": "other"})


# ---------------------------------------------------------------------------
# 5. Execution: device pinning, blkid probe, fstab swap, mounts, dirs, layout
# ---------------------------------------------------------------------------


def test_revalidated_device_pin_and_filesystem_probe_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = ips_module()
    obs = make_observation(mod, "docker", 1, blank=True)
    node = mod.BlockNode(
        path=obs.resolved_path,
        device_type="disk",
        size_bytes=obs.size_bytes,
        serial=obs.serial,
        wwn=obs.wwn,
        read_only=False,
        removable=False,
        major_minor=obs.major_minor,
        filesystem="",
        label="",
        filesystem_uuid="",
        mountpoints=(),
        children=(),
    )
    obs = replace(obs, identity_sha256=mod._safe_identity_digest(by_id=obs.by_id, node=node))

    blkid_out = (
        f"TYPE=xfs\nUUID={UUIDS['docker'].upper()}\nLABEL=sms_docker\n".encode("ascii")
    )

    class ExecRunner:
        def run(self, argv: tuple[str, ...], *, timeout_seconds: int, pass_fds: Any = ()) -> Any:
            del timeout_seconds, pass_fds
            if argv[0] == mod.BLKID_BINARY and "-p" in argv:
                return mod.CommandResult(0, blkid_out)
            return mod.CommandResult(0)

    class PinInit(mod.ProductionStorageInitializer):
        def _resolve_by_id(self, _p: Path) -> tuple[Path, Any]:
            return obs.resolved_path, SimpleNamespace(st_rdev=os.makedev(8, 16))

        def _lsblk(self) -> tuple[Any, ...]:
            return (node,)

        def _assert_no_holders(self, _mm: str) -> None:
            return None

        def _assert_blank_signatures(self, _p: Path, *, pass_fds: Any = ()) -> None:
            del pass_fds

        def _assert_zero_samples_descriptor(self, _fd: int, _sz: int) -> None:
            return None

    init = PinInit(runner=ExecRunner(), effective_uid=0)
    init._active_manifest = make_manifest(mod)

    with (
        pytest.raises(mod.StorageInitializationError, match="destructive_lock_required"),
        init._open_revalidated_blank_device(obs),
    ):
        pass

    init._active_lock_fd = 90
    blk_stat = SimpleNamespace(st_mode=stat.S_IFBLK | 0o660, st_rdev=os.makedev(8, 16))
    monkeypatch.setattr(mod.os, "open", lambda *_a, **_kw: 77)
    monkeypatch.setattr(mod.os, "close", lambda _fd: None)
    monkeypatch.setattr(mod.os, "fstat", lambda _fd: blk_stat)
    monkeypatch.setattr(
        mod.fcntl, "ioctl", lambda _fd, _op, _buf: struct.pack("=Q", obs.size_bytes)
    )

    with init._open_revalidated_blank_device(obs) as pinned_fd:
        assert pinned_fd == 77

    init._verify_expected_filesystem("docker", obs.by_id)
    blkid_out = b"TYPE=ext4\nUUID=0000\nLABEL=wrong\n"
    with pytest.raises(mod.StorageInitializationError, match="planned_filesystem_mismatch"):
        init._verify_expected_filesystem("docker", obs.by_id)


def test_replace_fstab_mount_directory_and_final_layout_verification(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    mod = ips_module()
    tmp_specs = tuple(
        mod.RoleSpec(
            spec.role,
            spec.nominal_gib,
            Path("/") if spec.role == "os" else tmp_path / "mounts" / spec.role,
            0,
            0,
            spec.mount_mode,
            spec.label,
            tuple(
                mod.DirectorySpec(
                    tmp_path / "mounts" / spec.role / d.path.name, 0, 0, d.mode
                )
                for d in spec.directories
            ),
        )
        for spec in mod.ROLE_SPECS
    )
    specs_by_role = {s.role: s for s in tmp_specs}
    data_specs = tmp_specs[1:]
    sms_root = tmp_path / "mounts"
    sms_root.mkdir(mode=0o750)
    sms_root.chmod(0o750)

    real_lstat = Path.lstat

    def root_owned_lstat(self: Path) -> Any:
        st = real_lstat(self)
        return SimpleNamespace(
            st_mode=st.st_mode,
            st_nlink=st.st_nlink,
            st_uid=0,
            st_gid=0,
            st_dev=st.st_dev,
            st_ino=st.st_ino,
        )

    monkeypatch.setattr(Path, "lstat", root_owned_lstat)
    monkeypatch.setattr(mod, "ROLE_SPECS", tmp_specs)
    monkeypatch.setattr(mod, "SPECS_BY_ROLE", specs_by_role)
    monkeypatch.setattr(mod, "DATA_SPECS", data_specs)
    monkeypatch.setattr(mod, "SMS_STORAGE_ROOT", sms_root)
    monkeypatch.setattr(mod, "_fsync_directory", lambda _p: None)
    monkeypatch.setattr(mod, "_assert_fstab_target_paths_safe", lambda _b: None)
    monkeypatch.setattr(mod.os, "fchown", lambda *_a: None)
    monkeypatch.setattr(mod.os, "chown", lambda *_a, **_kw: None)
    monkeypatch.setattr(mod, "_rename_noreplace", lambda s, t: os.rename(s, t))

    fstab_path = tmp_path / "fstab"
    fstab_path.write_bytes(OS_FSTAB.encode("ascii"))
    fstab_path.chmod(0o644)
    orig_ino = fstab_path.lstat().st_ino

    real_fstat = os.fstat
    monkeypatch.setattr(
        mod.os,
        "fstat",
        lambda fd: SimpleNamespace(
            st_mode=stat.S_IFREG | (real_fstat(fd).st_mode & 0o777),
            st_nlink=1,
            st_uid=0,
            st_gid=0,
            st_dev=real_fstat(fd).st_dev,
            st_ino=real_fstat(fd).st_ino,
        ),
    )

    mounted_set: set[str] = set()

    class FullLayoutInit(mod.ProductionStorageInitializer):
        def _verify_fstab_file(self, _p: Path, *, code: str) -> None:
            del code

        def _assert_storage_parent_contract(self, *, allow_missing: bool) -> bool:
            del allow_missing
            return True

        def _root_filesystem_uuid(self) -> str:
            return ROOT_UUID

        def _findmnt_record(self, target: Path) -> dict[str, object]:
            for idx, spec in enumerate(data_specs, start=1):
                if target == spec.mount_path and spec.role in mounted_set:
                    return {
                        "target": str(target),
                        "fstype": "xfs",
                        "fsroot": "/",
                        "maj:min": f"8:{idx * 16}",
                        "options": "rw,relatime,nodev,nosuid",
                        "size": str(spec.nominal_bytes),
                    }
            raise mod.StorageInitializationError("mount_readback_failed")

        def _run(self, argv: Any, *, code: str, **_kw: object) -> Any:
            if argv[0] == mod.MOUNT_BINARY:
                for spec in data_specs:
                    if argv[2] == str(spec.mount_path):
                        mounted_set.add(spec.role)
                return mod.CommandResult(0)
            if argv[0] == mod.XFS_INFO_BINARY:
                return mod.CommandResult(0, b"data = bsize=4096, ftype=1\n")
            if argv[0] == mod.BLKID_BINARY:
                for spec in data_specs:
                    if f"scsi-{spec.role}-serial" in argv[-1]:
                        return mod.CommandResult(
                            0,
                            f"TYPE=xfs\nUUID={UUIDS[spec.role]}\nLABEL={spec.label}\n".encode(),
                        )
            raise AssertionError((argv, code))

        def _observe_devices(self, *_a: object, **_kw: object) -> dict[str, Any]:
            return {
                role: make_observation(mod, role, idx, mount_base=sms_root)
                for idx, role in enumerate(
                    ("os", "docker", "postgres", "redis", "runtime")
                )
            }

    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    init = FullLayoutInit(
        manifest_path=control / "manifest.json",
        state_path=control / "state.json",
        intent_path=control / "intent.json",
        lock_path=control / "lock",
        fstab_path=fstab_path,
        effective_uid=0,
    )
    init._active_manifest = make_manifest(mod)

    canonical, digest, obs = make_canonical_plan(
        mod, fstab_bytes=OS_FSTAB.encode("ascii"), fstab_ino=orig_ino
    )
    obs = init._observe_devices()
    expected_fstab = mod.render_fstab(OS_FSTAB.encode("ascii"), init._active_manifest, digest)
    backup_path = tmp_path / f"fstab.sms-platform.{digest[:16]}.bak"
    init._secure_backup(backup_path, OS_FSTAB.encode("ascii"))
    init._replace_fstab(
        original=OS_FSTAB.encode("ascii"),
        expected=expected_fstab,
        original_inode=orig_ino,
    )
    assert fstab_path.read_bytes() == expected_fstab

    init._ensure_mountpoints(obs)
    for role in mod.DATA_ROLES:
        init._mount_role(role, obs[role])
        init._mount_role(role, obs[role])
    init._set_mount_permissions_and_directories(obs)
    init._set_mount_permissions_and_directories(obs)

    verified = init._verify_final_layout(canonical)
    assert set(verified) == {"os", "docker", "postgres", "redis", "runtime"}


# ---------------------------------------------------------------------------
# 6. Public orchestration & CLI: plan / apply / resume / status / main()
# ---------------------------------------------------------------------------


def test_plan_apply_resume_status_and_cli_orchestration_flows(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    mod = ips_module()
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    canonical, digest, observations = make_canonical_plan(mod)
    manifest = make_manifest(mod)
    live_plan = mod.LivePlan(
        canonical=canonical,
        sha256=digest,
        observations=observations,
        confirmation_token="ERASE-4-DATA-DISKS-vm-0123456789abcdef",
    )

    monkeypatch.setattr(mod, "_assert_path_chain", lambda *_a, **_kw: True)
    monkeypatch.setattr(mod, "_fsync_directory", lambda _p: None)
    monkeypatch.setattr(mod.os, "fchown", lambda *_a: None)
    monkeypatch.setattr(mod.os, "chown", lambda *_a, **_kw: None)
    monkeypatch.setattr(mod, "_rename_noreplace", lambda s, t: os.rename(s, t))
    real_lstat = Path.lstat
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda self: SimpleNamespace(
            st_mode=real_lstat(self).st_mode,
            st_nlink=real_lstat(self).st_nlink,
            st_uid=0,
            st_gid=0,
            st_dev=real_lstat(self).st_dev,
            st_ino=real_lstat(self).st_ino,
        ),
    )
    real_fstat = os.fstat
    monkeypatch.setattr(
        mod.os,
        "fstat",
        lambda fd: SimpleNamespace(
            st_mode=stat.S_IFREG | 0o600,
            st_nlink=1,
            st_uid=0,
            st_gid=0,
            st_dev=real_fstat(fd).st_dev,
            st_ino=real_fstat(fd).st_ino,
        ),
    )

    confirmed_phrases: list[str] = []

    class AcceptConfirm:
        def confirm(self, plan_obj: Any) -> None:
            confirmed_phrases.append(plan_obj.confirmation_token)

    class OrchestratedInit(mod.ProductionStorageInitializer):
        fail_verify: bool = False

        def _require_tools(self) -> None:
            return None

        def _require_real_vm_host(self) -> None:
            return None

        def _require_services_stopped(self) -> None:
            return None

        def _require_root_filesystem_contract(self) -> None:
            return None

        def _read_manifest(self, *, allow_expired_recovery: bool = False) -> Any:
            del allow_expired_recovery
            return manifest

        def _build_plan(self, _m: Any) -> Any:
            return live_plan

        def _script_sha256(self) -> str:
            return "a" * 64

        def _host_identity(self) -> dict[str, str]:
            return {
                "boot_id": "99999999-9999-4999-8999-999999999999",
                "machine_id_sha256": "b" * 64,
                "product_uuid_sha256": "c" * 64,
            }

        def _observe_devices(self, *_a: object, **_kw: object) -> dict[str, Any]:
            return observations

        def _verify_final_layout(self, _plan: Any, **_kw: object) -> dict[str, Any]:
            if self.fail_verify:
                raise mod.StorageInitializationError("layout_drift")
            return observations

        def _continue(self, intent: dict[str, object]) -> dict[str, object]:
            state = {
                "plan": intent["plan"],
                "plan_sha256": intent["plan_sha256"],
                "state_schema_version": mod.STATE_SCHEMA_VERSION,
                "status": "initialized",
            }
            if not self.state_path.exists():
                self._write_state(state)
            self._clear_intent()
            return {
                "action": "apply",
                "change_id": canonical["change_id"],
                "plan_sha256": intent["plan_sha256"],
                "status": "initialized",
            }

    init = OrchestratedInit(
        confirmation_reader=AcceptConfirm(),
        manifest_path=control / "manifest.json",
        state_path=control / "state.json",
        intent_path=control / "intent.json",
        lock_path=control / "lock",
        fstab_path=tmp_path / "fstab",
        effective_uid=0,
    )

    assert init.status() == {"action": "status", "status": "absent"}
    assert init.plan()["status"] == "ready"

    with pytest.raises(mod.StorageInitializationError, match="plan_sha256_invalid"):
        init.apply("bad")
    with pytest.raises(mod.StorageInitializationError, match="plan_sha256_mismatch"):
        init.apply("0" * 64)
    with pytest.raises(mod.StorageInitializationError, match="plan_sha256_invalid"):
        init.resume("bad")
    with pytest.raises(mod.StorageInitializationError, match="intent_missing"):
        init.resume(digest)

    apply_res = init.apply(digest)
    assert apply_res["status"] == "initialized"
    assert init.status()["status"] == "initialized"

    init.fail_verify = True
    assert init.status() == {"action": "status", "status": "drifted"}
    with pytest.raises(mod.StorageInitializationError, match="existing_state_not_verified"):
        init.apply(digest)
    init.fail_verify = False

    # Finalization-required branch (both state and intent present)
    intent_obj = init._new_intent(live_plan)
    init._write_intent(intent_obj)
    assert init.status()["status"] == "finalization_required"
    with pytest.raises(mod.StorageInitializationError, match="unfinished_intent_exists"):
        init.plan()
    with pytest.raises(mod.StorageInitializationError, match="finalization_state_not_verified"):
        init.resume("0" * 64)
    fin_res = init.resume(digest)
    assert fin_res == {
        "action": "resume",
        "change_id": "CHG-20260825-001",
        "plan_sha256": digest,
        "status": "initialized",
    }

    # Normal resume branch (only intent present)
    init.state_path.unlink()
    with pytest.raises(mod.StorageInitializationError, match="storage_already_initialized"):
        init.state_path.write_bytes(b"{}\n")
        init.plan()
    init.state_path.unlink()

    init._write_intent(intent_obj)
    assert init.status()["status"] == "in_progress"
    with pytest.raises(mod.StorageInitializationError, match="resume_required"):
        init.apply(digest)
    with pytest.raises(mod.StorageInitializationError, match="plan_sha256_mismatch"):
        init.resume("0" * 64)
    resumed = init.resume(digest)
    assert resumed["action"] == "resume" and resumed["status"] == "initialized"

    # Unsafe partial status when intent is corrupt
    init.state_path.unlink()
    init.intent_path.write_bytes(b"{bad\n")
    assert init.status() == {"action": "status", "status": "unsafe_partial"}
    init.intent_path.unlink()

    # CLI main() dispatch & exit codes
    monkeypatch.setattr(
        mod,
        "ProductionStorageInitializer",
        lambda manifest_path: init,
    )
    out, err = io.StringIO(), io.StringIO()
    assert mod.main(["status"], stdout=out, stderr=err) == 1
    assert json.loads(out.getvalue()) == {"action": "status", "status": "absent"}

    out = io.StringIO()
    assert mod.main(["plan"], stdout=out, stderr=err) == 0
    assert json.loads(out.getvalue())["status"] == "ready"

    out = io.StringIO()
    assert mod.main(["apply", "--plan-sha256", digest], stdout=out, stderr=err) == 0
    assert json.loads(out.getvalue())["status"] == "initialized"

    out = io.StringIO()
    assert mod.main(["resume", "--plan-sha256", digest], stdout=out, stderr=err) == 0
    assert json.loads(out.getvalue())["status"] == "already_initialized"
    assert len(confirmed_phrases) >= 3


def test_root_contract_mountpoint_candidates_resolve_by_id_and_build_plan(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    mod = ips_module()
    manifest = make_manifest(mod)
    observations = {
        role: make_observation(mod, role, idx, blank=(role != "os"))
        for idx, role in enumerate(("os", "docker", "postgres", "redis", "runtime"))
    }

    # 1. _require_root_filesystem_contract & _root_filesystem_capacity
    fstype_out = [b"ext4\n"]

    class RootRunner:
        def run(self, argv: tuple[str, ...], *, timeout_seconds: int, pass_fds: Any = ()) -> Any:
            del argv, timeout_seconds, pass_fds
            return mod.CommandResult(0, fstype_out[0])

    fake_root = SimpleNamespace(
        lstat=lambda: SimpleNamespace(
            st_mode=stat.S_IFDIR | 0o755, st_uid=0, st_gid=0, st_dev=7
        )
    )
    monkeypatch.setattr(mod, "HOST_ROOT_PATH", fake_root)
    monkeypatch.setattr(
        mod.os,
        "statvfs",
        lambda _p: SimpleNamespace(f_frsize=4096, f_blocks=30 * 1024**2),
    )

    class RootInit(mod.ProductionStorageInitializer):
        def _require_swap_file_contract(self, *, root_device: int) -> None:
            assert root_device == 7

    root_init = RootInit(runner=RootRunner(), effective_uid=0)
    root_init._require_root_filesystem_contract()

    fstype_out[0] = b"xfs\n"
    with pytest.raises(mod.StorageInitializationError, match="root_filesystem_must_be_ext4"):
        root_init._require_root_filesystem_contract()

    fstype_out[0] = b"ext4\n"
    monkeypatch.setattr(
        mod.os, "statvfs", lambda _p: SimpleNamespace(f_frsize=4096, f_blocks=100)
    )
    with pytest.raises(mod.StorageInitializationError, match="root_filesystem_contract_mismatch"):
        root_init._require_root_filesystem_contract()

    # 2. _inspect_mountpoint_candidates
    cand_dir = tmp_path / "cand-docker"
    cand_dir.mkdir(mode=0o710)
    cand_dir.chmod(0o710)
    fake_spec = mod.RoleSpec("docker", 250, cand_dir, 0, 0, 0o710, "sms_docker")
    monkeypatch.setattr(mod, "DATA_SPECS", (fake_spec,))
    monkeypatch.setattr(
        mod, "SMS_STORAGE_ROOT", SimpleNamespace(lstat=lambda: SimpleNamespace(
            st_uid=0, st_gid=0, st_mode=stat.S_IFDIR | 0o750
        ))
    )
    monkeypatch.setattr(mod, "_assert_path_chain", lambda p, *, allow_missing: True)
    real_lstat = Path.lstat
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda self: SimpleNamespace(
            st_uid=0, st_gid=0, st_mode=real_lstat(self).st_mode
        )
        if self == cand_dir
        else real_lstat(self),
    )
    root_init._inspect_mountpoint_candidates()
    (cand_dir / "nonempty").write_text("x", encoding="utf-8")
    with pytest.raises(mod.StorageInitializationError, match="mountpoint_not_empty_or_unsafe"):
        root_init._inspect_mountpoint_candidates()

    # 3. _resolve_by_id
    by_id_path = Path("/dev/disk/by-id/scsi-docker-serial")
    by_id_stats: dict[Path, Any] = {
        by_id_path: SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_uid=0, st_gid=0),
        Path("/dev/sdb"): SimpleNamespace(
            st_mode=stat.S_IFBLK | 0o660, st_rdev=os.makedev(8, 16)
        ),
    }
    monkeypatch.setattr(Path, "lstat", lambda self: by_id_stats[self])
    monkeypatch.setattr(mod.os, "readlink", lambda _p: "../../sdb")
    resolved, _ = root_init._resolve_by_id(by_id_path)
    assert resolved == Path("/dev/sdb")

    monkeypatch.setattr(mod.os, "readlink", lambda _p: "/tmp/sdb")
    with pytest.raises(mod.StorageInitializationError, match="by_id_target_invalid"):
        root_init._resolve_by_id(by_id_path)

    monkeypatch.setattr(mod.os, "readlink", lambda _p: "../../sdb")
    by_id_stats[Path("/dev/sdb")] = SimpleNamespace(st_mode=stat.S_IFREG | 0o600)
    with pytest.raises(mod.StorageInitializationError, match="by_id_not_block_device"):
        root_init._resolve_by_id(by_id_path)

    by_id_stats[by_id_path] = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=0, st_gid=0)
    with pytest.raises(mod.StorageInitializationError, match="by_id_symlink_unsafe"):
        root_init._resolve_by_id(by_id_path)

    monkeypatch.undo()

    # 4. _build_plan
    class PlanInit(mod.ProductionStorageInitializer):
        def _require_control_path_contract(self) -> None:
            return None

        def _require_tools(self) -> None:
            return None

        def _require_real_vm_host(self) -> None:
            return None

        def _require_time_contract(self) -> None:
            return None

        def _require_services_stopped(self) -> None:
            return None

        def _require_root_filesystem_contract(self) -> None:
            return None

        def _observe_devices(self, *_a: object, **_kw: object) -> dict[str, Any]:
            return observations

        def _inspect_mountpoint_candidates(self) -> None:
            return None

        def _inspect_fstab(self) -> tuple[bytes, Any, str]:
            return (
                OS_FSTAB.encode("ascii"),
                SimpleNamespace(st_ino=42, st_mode=stat.S_IFREG | 0o644),
                ROOT_UUID,
            )

        def _assert_fstab_sources_disjoint_from_data(self, *_a: object) -> None:
            return None

        def _host_identity(self) -> dict[str, str]:
            return {
                "boot_id": "11111111-1111-1111-8111-111111111111",
                "machine_id_sha256": "b" * 64,
                "product_uuid_sha256": "c" * 64,
            }

        def _script_sha256(self) -> str:
            return "a" * 64

    monkeypatch.setattr(
        mod.os, "uname", lambda: SimpleNamespace(nodename="prod-sms-01", machine="x86_64")
    )
    built = PlanInit(effective_uid=0)._build_plan(manifest)
    assert built.public_payload()["status"] == "ready"
    assert built.confirmation_token.startswith("ERASE-4-DATA-DISKS-prod-sms-01-")


def test_phase_observations_and_prepare_fstab_intent_branches(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    mod = ips_module()
    canonical, digest, blank_obs = make_canonical_plan(mod)
    formatted_obs = {
        role: make_observation(mod, role, idx, blank=False)
        for idx, role in enumerate(("os", "docker", "postgres", "redis", "runtime"))
    }
    obs_state: dict[str, Any] = dict(blank_obs)
    saved_intents: list[dict[str, object]] = []

    fstab_file = tmp_path / "fstab"
    fstab_file.write_bytes(OS_FSTAB.encode("ascii"))
    monkeypatch.setattr(
        mod,
        "_read_regular_secure",
        lambda *_a, **_kw: (
            OS_FSTAB.encode("ascii"),
            SimpleNamespace(st_ino=42, st_mode=stat.S_IFREG | 0o644),
        ),
    )

    class PhaseInit(mod.ProductionStorageInitializer):
        def _require_services_stopped(self) -> None:
            return None

        def _assert_fstab_matches_plan(self, _p: Any) -> None:
            return None

        def _inspect_mountpoint_candidates(self) -> None:
            return None

        def _observe_devices(self, *_a: object, **_kw: object) -> dict[str, Any]:
            return dict(obs_state)

        def _verify_xfs_ftype(self, _p: Path, *, pass_fds: Any = ()) -> None:
            del pass_fds

        def _verify_expected_filesystem(
            self, _r: str, _p: Path, *, pass_fds: Any = ()
        ) -> None:
            del pass_fds

        def _assert_blank_signatures(self, _p: Path, *, pass_fds: Any = ()) -> None:
            del pass_fds

        def _assert_zero_samples(self, _p: Path, _sz: int) -> None:
            return None

        def _write_intent(self, updated: Any) -> None:
            saved_intents.append(dict(updated))

    init = PhaseInit(fstab_path=fstab_file, effective_uid=0)
    live_plan = mod.LivePlan(
        canonical=canonical,
        sha256=digest,
        observations=blank_obs,
        confirmation_token="unused",
    )
    intent = init._new_intent(live_plan)

    # Current role blank
    intent["current_role"] = "docker"
    _, complete = init._phase_observations(intent, current_role_may_be_complete=True)
    assert complete is False

    # Current role formatted & allowed vs disallowed
    obs_state["docker"] = formatted_obs["docker"]
    _, complete = init._phase_observations(intent, current_role_may_be_complete=True)
    assert complete is True
    with pytest.raises(mod.StorageInitializationError, match="unexpected_planned_filesystem"):
        init._phase_observations(intent, current_role_may_be_complete=False)

    # Current role unsafe partial
    obs_state["docker"] = replace(formatted_obs["docker"], label="partial")
    with pytest.raises(mod.StorageInitializationError, match="unsafe_partial_filesystem"):
        init._phase_observations(intent, current_role_may_be_complete=True)

    # Formatted list non-empty + _prepare_fstab_intent
    obs_state["docker"] = formatted_obs["docker"]
    intent["current_role"] = None
    intent["formatted"] = ["docker"]
    init._phase_observations(intent, current_role_may_be_complete=False)
    updated, orig, expected = init._prepare_fstab_intent(intent)
    assert updated["phase"] == "fstab_prepared"
    assert orig == OS_FSTAB.encode("ascii")
    assert expected.startswith(orig)
    assert len(saved_intents) == 1


def test_isolated_python_entrypoint_and_multifile_script_digest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """验证 -I 隔离模式启动及多文件完整摘要防篡改。"""

    completed = subprocess.run(
        [sys.executable, "-I", str(SCRIPTS / "initialize_production_storage.py"), "--help"],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0
    assert "production storage" in completed.stdout.lower() or "--manifest" in completed.stdout

    mod = ips_module()
    files: dict[Path, bytes] = {
        mod.INSTALLED_ENTRYPOINT: b"#!/usr/bin/python3 -I\n",
        **{
            mod.INSTALLED_MODULE_DIR / name: f"# {name}\n".encode("ascii")
            for name in mod.SUBMODULE_FILENAMES
        },
    }
    bad_mode_target: Path | None = None

    def fake_read_secure(path: Path, **_kw: object) -> tuple[bytes, Any]:
        mode = 0o755 if path == mod.INSTALLED_ENTRYPOINT else 0o644
        if path == bad_mode_target:
            mode = 0o664
        return files[path], SimpleNamespace(st_mode=stat.S_IFREG | mode, st_ino=11)

    monkeypatch.setattr(mod, "_read_regular_secure", fake_read_secure)
    init = mod.ProductionStorageInitializer(
        effective_uid=0,
        script_path=mod.INSTALLED_ENTRYPOINT,
    )
    baseline = init._script_sha256()
    sub_target = mod.INSTALLED_MODULE_DIR / mod.SUBMODULE_FILENAMES[0]
    files[sub_target] = b"# modified\n"
    assert init._script_sha256() != baseline

    bad_mode_target = sub_target
    with pytest.raises(mod.StorageInitializationError, match="script_file_unsafe"):
        init._script_sha256()
