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
