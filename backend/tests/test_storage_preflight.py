"""单机生产存储只读预检单元测试（高语句与分支覆盖）。"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy" / "scripts"))

import storage_preflight as preflight  # noqa: E402


@dataclass
class FakeStatVfs:
    f_blocks: int
    f_bavail: int
    f_frsize: int = 4096


def make_vfs(*, total_gib: float = 100.0, used_pct: float = 20.0) -> FakeStatVfs:
    block_size = 4096
    total_blocks = int((total_gib * preflight.GIB) // block_size)
    avail_blocks = int(total_blocks * (1.0 - used_pct / 100.0))
    return FakeStatVfs(f_blocks=total_blocks, f_bavail=avail_blocks, f_frsize=block_size)


def build_valid_layout(storage_root: Path) -> None:
    for spec in preflight.ALL_SPECS:
        target = storage_root if not spec.rel_path else storage_root / spec.rel_path
        target.mkdir(parents=True, exist_ok=True)
        target.chmod(spec.mode)


def test_storage_preflight_passes_valid_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage_root = tmp_path / "sms-platform"
    build_valid_layout(storage_root)
    monkeypatch.setattr(os, "statvfs", lambda _: make_vfs(total_gib=100, used_pct=35))

    result = preflight.run_preflight(
        storage_root, mode="startup", min_free_gib=5.0, allow_current_owner=True
    )
    assert result["status"] == "passed"
    assert result["checked_directories"] == len(preflight.ALL_SPECS)
    assert result["errors"] == []
    assert result["alerts"] == []


@pytest.mark.parametrize(
    ("mode", "used_pct", "expected_status", "expected_alert"),
    [
        ("observe", 72.0, "passed", "warning:usage_ge_70_percent"),
        ("observe", 83.0, "passed", "critical:usage_ge_80_percent"),
        ("observe", 92.0, "passed", "emergency:usage_ge_90_percent"),
        ("startup", 75.0, "passed", "warning:usage_ge_70_percent"),
        ("startup", 84.0, "passed", "critical:usage_ge_80_percent"),
        ("startup", 91.0, "failed", "emergency:usage_ge_90_percent"),
        ("release", 75.0, "passed", "warning:usage_ge_70_percent"),
        ("release", 81.0, "failed", "critical:usage_ge_80_percent"),
        ("release", 93.0, "failed", "emergency:usage_ge_90_percent"),
    ],
)
def test_capacity_thresholds_by_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: preflight.PreflightMode,
    used_pct: float,
    expected_status: str,
    expected_alert: str,
) -> None:
    storage_root = tmp_path / "sms-cap"
    build_valid_layout(storage_root)
    monkeypatch.setattr(os, "statvfs", lambda _: make_vfs(total_gib=200, used_pct=used_pct))

    res = preflight.run_preflight(
        storage_root, mode=mode, min_free_gib=1.0, allow_current_owner=True
    )
    assert res["status"] == expected_status
    alerts = res["alerts"]
    assert isinstance(alerts, list)
    assert any(expected_alert in item for item in alerts)


def test_insufficient_free_space_and_zero_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage_root = tmp_path / "sms-free"
    build_valid_layout(storage_root)
    monkeypatch.setattr(os, "statvfs", lambda _: FakeStatVfs(f_blocks=0, f_bavail=0))

    res = preflight.run_preflight(
        storage_root, mode="observe", min_free_gib=2.0, allow_current_owner=True
    )
    assert res["status"] == "failed"
    assert any("insufficient_free_space" in str(e) for e in res["errors"])  # type: ignore[union-attr]

    with pytest.raises(ValueError, match="min_free_gib"):
        preflight.run_preflight(storage_root, min_free_gib=0)


def test_ancestor_and_leaf_path_violations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "statvfs", lambda _: make_vfs(total_gib=100, used_pct=10))

    rel_res = preflight.run_preflight(Path("relative/root"), allow_current_owner=True)
    assert rel_res["errors"] == ["storage_root_not_absolute"]

    missing_anc = preflight.run_preflight(
        tmp_path / "no_such_parent" / "sms", allow_current_owner=True
    )
    assert any("ancestor_missing" in str(e) for e in missing_anc["errors"])  # type: ignore[union-attr]

    real_dir = tmp_path / "real_parent"
    real_dir.mkdir()
    sym_parent = tmp_path / "sym_parent"
    sym_parent.symlink_to(real_dir)
    sym_anc = preflight.run_preflight(sym_parent / "sms", allow_current_owner=True)
    assert any("ancestor_symlink" in str(e) for e in sym_anc["errors"])  # type: ignore[union-attr]

    file_parent = tmp_path / "file_parent"
    file_parent.write_text("x", encoding="utf-8")
    nondir_anc = preflight.run_preflight(file_parent / "sms", allow_current_owner=True)
    assert any("ancestor_not_directory" in str(e) for e in nondir_anc["errors"])  # type: ignore[union-attr]

    storage_root = tmp_path / "sms-leaf"
    build_valid_layout(storage_root)

    # Missing leaf, symlink leaf, file leaf, bad mode, and owner mismatch.
    (storage_root / "runtime/backups").rmdir()
    res_missing = preflight.run_preflight(storage_root, allow_current_owner=True)
    assert "missing:runtime/backups" in res_missing["errors"]  # type: ignore[operator]

    (storage_root / "runtime/backups").symlink_to(real_dir)
    res_sym = preflight.run_preflight(storage_root, allow_current_owner=True)
    assert "symlink_forbidden:runtime/backups" in res_sym["errors"]  # type: ignore[operator]
    (storage_root / "runtime/backups").unlink()

    (storage_root / "runtime/backups").write_text("bad", encoding="utf-8")
    res_file = preflight.run_preflight(storage_root, allow_current_owner=True)
    assert "not_directory:runtime/backups" in res_file["errors"]  # type: ignore[operator]
    (storage_root / "runtime/backups").unlink()

    (storage_root / "runtime/backups").mkdir(mode=0o755)
    (storage_root / "runtime/backups").chmod(0o755)
    res_mode = preflight.run_preflight(storage_root, allow_current_owner=True)
    assert any("mode_mismatch:runtime/backups" in str(e) for e in res_mode["errors"])  # type: ignore[union-attr]
    (storage_root / "runtime/backups").chmod(0o700)

    if os.geteuid() != 0:
        res_owner = preflight.run_preflight(storage_root, allow_current_owner=False)
        assert any("owner_mismatch" in str(e) for e in res_owner["errors"])  # type: ignore[union-attr]


def test_cli_main_exit_codes_and_error_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    storage_root = tmp_path / "cli-root"
    build_valid_layout(storage_root)
    monkeypatch.setattr(os, "statvfs", lambda _: make_vfs(total_gib=100, used_pct=25))

    rc_ok = preflight.main(
        [
            "--mode",
            "startup",
            "--storage-root",
            str(storage_root),
            "--min-free-gib",
            "5",
            "--allow-current-owner",
        ]
    )
    assert rc_ok == 0
    assert json.loads(capsys.readouterr().out)["status"] == "passed"

    rc_bad = preflight.main(
        ["--mode", "startup", "--storage-root", str(storage_root), "--min-free-gib", "-1"]
    )
    assert rc_bad == 1
    assert json.loads(capsys.readouterr().out)["status"] == "failed"


def test_vmdk_mountinfo_isolation_and_single_disk_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage_root = tmp_path / "sms-vmdk"
    docker_root = tmp_path / "docker-vmdk"
    etc_dir = tmp_path / "etc-sms"
    etc_dir.mkdir()
    build_valid_layout(storage_root)
    monkeypatch.setattr(os, "statvfs", lambda _: make_vfs(total_gib=200, used_pct=20))

    # Missing credential directory when SMS_STORAGE_HOST_MOUNTINFO_CREDENTIAL=1 fails closed.
    monkeypatch.setenv("SMS_STORAGE_HOST_MOUNTINFO_CREDENTIAL", "1")
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    res_no_cred = preflight.run_preflight(
        storage_root, allow_current_owner=True, etc_dir=etc_dir, docker_root=docker_root
    )
    assert res_no_cred["errors"] == ["mountinfo_credential_missing"]

    cred_dir = tmp_path / "creds"
    cred_dir.mkdir()
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))
    res_unreadable = preflight.run_preflight(
        storage_root, allow_current_owner=True, etc_dir=etc_dir, docker_root=docker_root
    )
    assert res_unreadable["errors"] == ["mountinfo_unreadable"]

    # Valid 5-VMDK mountinfo passes cleanly.
    mountinfo_file = cred_dir / "sms-host-mountinfo"
    mountinfo_file.write_text(
        "\n".join(
            [
                "29 1 253:0 / / rw,relatime shared:1 - ext4 /dev/mapper/root rw",
                f"41 29 8:16 / {docker_root} rw,relatime - xfs /dev/sdb1 rw",
                f"42 29 8:32 / {storage_root / 'postgres'} rw,relatime - xfs /dev/sdc1 rw",
                f"43 29 8:48 / {storage_root / 'redis'} rw,relatime - xfs /dev/sdd1 rw",
                f"44 29 8:64 / {storage_root / 'runtime'} rw,relatime - xfs /dev/sde1 rw",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    res_ok = preflight.run_preflight(
        storage_root, allow_current_owner=True, etc_dir=etc_dir, docker_root=docker_root
    )
    assert res_ok["status"] == "passed"

    # Shared backing device or non-xfs data mount fails closed under enterprise-5vmdk.
    mountinfo_file.write_text(
        "\n".join(
            [
                "29 1 253:0 / / rw,relatime shared:1 - ext4 /dev/mapper/root rw",
                f"41 29 8:16 / {docker_root} rw,relatime - ext4 /dev/sdb1 rw",
                f"42 29 8:32 / {storage_root / 'postgres'} rw,relatime - xfs /dev/sdc1 rw",
                f"43 29 8:32 / {storage_root / 'redis'} rw,relatime - xfs /dev/sdc1 rw",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    res_bad = preflight.run_preflight(
        storage_root, allow_current_owner=True, etc_dir=etc_dir, docker_root=docker_root
    )
    assert res_bad["status"] == "failed"
    err_joined = " ".join(str(x) for x in res_bad["errors"])  # type: ignore[union-attr]
    assert "mount_fstype_invalid" in err_joined
    assert "mount_shared_device" in err_joined
    assert "mount_missing" in err_joined

    # single-disk-standard state bypasses 5-VMDK mount separation check cleanly.
    state_file = etc_dir / "production-storage-state.json"
    state_file.write_text('{"topology_profile": "single-disk-standard"}', encoding="utf-8")
    state_file.chmod(0o600)
    res_sd = preflight.run_preflight(
        storage_root, allow_current_owner=True, etc_dir=etc_dir, docker_root=docker_root
    )
    assert res_sd["status"] == "passed"

    # Production Linux preflight (allow_current_owner=False) without credential/env vars must
    # default to /proc/1/mountinfo instead of silently skipping 5-VMDK isolation!
    monkeypatch.delenv("SMS_STORAGE_HOST_MOUNTINFO_CREDENTIAL", raising=False)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.delenv("SMS_STORAGE_MOUNTINFO_PATH", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        preflight,
        "_expected_owner",
        lambda _spec, *, allow_current_owner: (os.geteuid(), os.getegid()),
    )
    missing_proc_mountinfo = tmp_path / "missing-proc1-mountinfo"
    monkeypatch.setattr(preflight, "DEFAULT_HOST_MOUNTINFO", missing_proc_mountinfo)

    # With single-disk-standard still present, missing /proc/1/mountinfo is skipped cleanly.
    res_linux_sd = preflight.run_preflight(
        storage_root, allow_current_owner=False, etc_dir=etc_dir, docker_root=docker_root
    )
    assert res_linux_sd["status"] == "passed"

    # Without single-disk-standard, unreadable /proc/1/mountinfo fails closed!
    state_file.unlink()
    res_linux_unreadable = preflight.run_preflight(
        storage_root, allow_current_owner=False, etc_dir=etc_dir, docker_root=docker_root
    )
    assert res_linux_unreadable["errors"] == ["mountinfo_unreadable"]

    # Non-isolated mountinfo read via default fallback also fails closed!
    bad_proc_mountinfo = tmp_path / "bad-proc1-mountinfo"
    bad_proc_mountinfo.write_text(
        "29 1 253:0 / / rw,relatime shared:1 - ext4 /dev/mapper/root rw\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(preflight, "DEFAULT_HOST_MOUNTINFO", bad_proc_mountinfo)
    res_linux_bad = preflight.run_preflight(
        storage_root, allow_current_owner=False, etc_dir=etc_dir, docker_root=docker_root
    )
    assert res_linux_bad["status"] == "failed"
    assert any("mount_missing" in str(x) for x in res_linux_bad["errors"])  # type: ignore[union-attr]
