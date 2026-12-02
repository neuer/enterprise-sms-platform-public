"""单机生产持久化目录幂等初始化器单元测试（高语句与分支覆盖）。"""

from __future__ import annotations

import json
import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy" / "scripts"))

import initialize_production_storage as storage_init  # noqa: E402
import storage_preflight as preflight  # noqa: E402


@dataclass
class FakeStatVfs:
    f_blocks: int
    f_bavail: int
    f_frsize: int = 4096


def make_vfs(free_gib: float = 100.0) -> FakeStatVfs:
    bs = 4096
    avail = int((free_gib * preflight.GIB) // bs)
    return FakeStatVfs(f_blocks=max(avail * 2, 1000), f_bavail=avail, f_frsize=bs)


def test_plan_apply_verify_idempotency_and_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    storage_root = tmp_path / "var-lib-sms"
    etc_dir = tmp_path / "etc-sms"
    monkeypatch.setattr(os, "statvfs", lambda _: make_vfs(80))

    base = [
        "--storage-root",
        str(storage_root),
        "--etc-dir",
        str(etc_dir),
        "--min-free-gib",
        "10",
        "--allow-current-owner",
    ]

    assert storage_init.main(["status", *base]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "absent"

    assert storage_init.main(["plan", *base]) == 0
    planned = json.loads(capsys.readouterr().out)
    assert planned["status"] == "planned"
    assert all(item["action"] == "create" for item in planned["actions"])

    assert storage_init.main(["apply", *base]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["status"] == "initialized"

    state_file = etc_dir / storage_init.STATE_FILENAME
    assert stat.S_IMODE(state_file.lstat().st_mode) == 0o600
    for spec in preflight.LEAF_SPECS:
        assert stat.S_IMODE((storage_root / spec.rel_path).lstat().st_mode) == 0o700

    # Second plan sees "keep"; drift triggers "reconcile" and apply heals it idempotently.
    assert storage_init.main(["plan", *base]) == 0
    keep_plan = json.loads(capsys.readouterr().out)
    assert all(item["action"] == "keep" for item in keep_plan["actions"])

    (storage_root / "redis/broker").chmod(0o755)
    assert storage_init.main(["verify", *base]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "drifted"

    assert storage_init.main(["plan", *base]) == 0
    rec_plan = json.loads(capsys.readouterr().out)
    assert any(item["action"] == "reconcile" for item in rec_plan["actions"])

    assert storage_init.main(["apply", *base]) == 0
    capsys.readouterr()
    assert stat.S_IMODE((storage_root / "redis/broker").lstat().st_mode) == 0o700

    # Single-disk topology profile persists and verifies cleanly, and detects profile mismatch.
    sd_etc = tmp_path / "etc-single-disk"
    assert (
        storage_init.main(
            [
                "apply",
                "--storage-root",
                str(storage_root),
                "--etc-dir",
                str(sd_etc),
                "--min-free-gib",
                "10",
                "--topology-profile",
                "single-disk-standard",
                "--allow-current-owner",
            ]
        )
        == 0
    )
    sd_res = json.loads(capsys.readouterr().out)
    assert sd_res["topology_profile"] == "single-disk-standard"
    assert (
        storage_init.main(
            [
                "verify",
                "--storage-root",
                str(storage_root),
                "--etc-dir",
                str(sd_etc),
                "--topology-profile",
                "enterprise-5vmdk",
                "--allow-current-owner",
            ]
        )
        == 1
    )
    mismatch = json.loads(capsys.readouterr().out)
    assert mismatch["status"] == "drifted"
    assert any("topology_profile_mismatch" in str(e) for e in mismatch["errors"])

    # Corrupt state JSON & invalid topology_profile report drifted cleanly.
    sd_state = sd_etc / storage_init.STATE_FILENAME
    sd_state.write_text("{corrupt", encoding="utf-8")
    sd_state.chmod(0o600)
    assert storage_init.verify_storage(
        storage_root, etc_dir=sd_etc, allow_current_owner=True
    )["errors"] == ["state_json_invalid"]
    sd_state.write_text('{"topology_profile": "invalid"}', encoding="utf-8")
    sd_state.chmod(0o600)
    assert storage_init.verify_storage(
        storage_root, etc_dir=sd_etc, allow_current_owner=True
    )["errors"] == ["state_topology_invalid"]


def test_custom_config_and_validation_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(os, "statvfs", lambda _: make_vfs(50))
    storage_root = tmp_path / "custom-root"
    etc_dir = tmp_path / "custom-etc"
    cfg_path = tmp_path / "layout.json"
    cfg_path.write_text(
        json.dumps(
            {
                "storage_root": str(storage_root),
                "min_free_gib": 5,
                "directories": [
                    {"rel_path": "", "uid": 0, "gid": 0, "mode": "0750"},
                    {"rel_path": "postgres", "uid": 0, "gid": 0, "mode": "0750"},
                    {"rel_path": "redis", "uid": 0, "gid": 0, "mode": "0750"},
                    {"rel_path": "runtime", "uid": 0, "gid": 0, "mode": "0750"},
                    *[
                        {
                            "rel_path": s.rel_path,
                            "uid": s.uid,
                            "gid": s.gid,
                            "mode": oct(s.mode),
                        }
                        for s in preflight.LEAF_SPECS
                    ],
                ],
            }
        ),
        encoding="utf-8",
    )
    assert (
        storage_init.main(
            ["apply", "--config", str(cfg_path), "--etc-dir", str(etc_dir), "--allow-current-owner"]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "initialized"

    # Config without explicit directories falls back to ALL_SPECS.
    cfg_minimal = tmp_path / "minimal.json"
    cfg_minimal.write_text(
        json.dumps({"storage_root": str(storage_root), "min_free_gib": 2}), encoding="utf-8"
    )
    assert (
        storage_init.main(["plan", "--config", str(cfg_minimal), "--allow-current-owner"]) == 0
    )
    capsys.readouterr()

    # Invalid config variants fail closed with exit 1.
    sym_cfg = tmp_path / "sym.json"
    sym_cfg.symlink_to(cfg_minimal)
    assert storage_init.main(["plan", "--config", str(sym_cfg)]) == 1
    capsys.readouterr()

    for bad_payload in (
        "[]",
        '{"min_free_gib": 0}',
        '{"directories": []}',
        '{"directories": ["bad"]}',
        '{"directories": [{"rel_path": 1}]}',
    ):
        bad_cfg = tmp_path / "bad.json"
        bad_cfg.write_text(bad_payload, encoding="utf-8")
        assert storage_init.main(["plan", "--config", str(bad_cfg)]) == 1
        capsys.readouterr()


def test_symlink_nonroot_space_and_root_chown_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "statvfs", lambda _: make_vfs(50))

    with pytest.raises(storage_init.StorageInitError, match="absolute"):
        storage_init.plan_storage(Path("relative/path"), allow_current_owner=True)

    real_dir = tmp_path / "real"
    real_dir.mkdir()
    sym = tmp_path / "sym"
    sym.symlink_to(real_dir)
    with pytest.raises(storage_init.StorageInitError, match="symlink forbidden"):
        storage_init.plan_storage(sym / "sms", allow_current_owner=True)

    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="utf-8")
    with pytest.raises(storage_init.StorageInitError, match="non-directory"):
        storage_init.plan_storage(blocker / "sms", allow_current_owner=True)

    if os.geteuid() != 0:
        with pytest.raises(storage_init.StorageInitError, match="root privileges"):
            storage_init.apply_storage(tmp_path / "noroot", etc_dir=tmp_path / "noetc")

    monkeypatch.setattr(os, "statvfs", lambda _: make_vfs(1))
    with pytest.raises(storage_init.StorageInitError, match="insufficient free space"):
        storage_init.plan_storage(tmp_path / "low", min_free_gib=10, allow_current_owner=True)

    # Simulated root execution exercises fchown for both directories and state receipt.
    monkeypatch.setattr(os, "statvfs", lambda _: make_vfs(100))
    root_sim = tmp_path / "root-sim"
    etc_sim = tmp_path / "etc-sim"
    mountinfo_ok = tmp_path / "mountinfo-5vmdk"
    mountinfo_ok.write_text(
        "\n".join(
            [
                "21 1 253:0 / / rw - ext4 /dev/mapper/root rw",
                "22 21 8:16 / /var/lib/docker rw - xfs /dev/sdb rw",
                f"23 21 8:32 / {root_sim / 'postgres'} rw - xfs /dev/sdc rw",
                f"24 21 8:48 / {root_sim / 'redis'} rw - xfs /dev/sdd rw",
                f"25 21 8:64 / {root_sim / 'runtime'} rw - xfs /dev/sde rw",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SMS_STORAGE_MOUNTINFO_PATH", str(mountinfo_ok))
    chown_seen: list[tuple[int, int]] = []
    real_lstat = os.lstat

    def root_owned_lstat(target: str | os.PathLike[str]) -> os.stat_result:
        st_res = real_lstat(target)
        if Path(target) == etc_sim / storage_init.STATE_FILENAME:
            fields = list(st_res)
            fields[stat.ST_UID] = 0
            fields[stat.ST_GID] = 0
            return os.stat_result(fields)
        return st_res

    monkeypatch.setattr(os, "lstat", root_owned_lstat)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "getegid", lambda: 0)
    monkeypatch.setattr(os, "fchown", lambda _fd, u, g: chown_seen.append((u, g)))
    monkeypatch.setattr(
        storage_init,
        "run_preflight",
        lambda *_a, **_k: {"checked_directories": 12, "errors": [], "free_gib": 100.0},
    )
    res = storage_init.apply_storage(
        root_sim, etc_dir=etc_sim, allow_current_owner=False
    )
    assert res["status"] == "initialized"
    assert (70, 70) in chown_seen
    assert (999, 1000) in chown_seen
    assert (10001, 10001) in chown_seen

    # Bad state mode triggers drifted status.
    (etc_sim / storage_init.STATE_FILENAME).chmod(0o644)
    drifted = storage_init.verify_storage(
        root_sim, etc_dir=etc_sim, allow_current_owner=False
    )
    assert drifted["status"] == "drifted"


def test_enterprise_5vmdk_mount_isolation_precheck_and_state_owner_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "statvfs", lambda _: make_vfs(80))
    bad_mountinfo = tmp_path / "mountinfo-single-root"
    bad_mountinfo.write_text(
        "21 1 253:0 / / rw - ext4 /dev/mapper/ubuntu--vg-ubuntu--lv rw\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SMS_STORAGE_MOUNTINFO_PATH", str(bad_mountinfo))

    unmounted_root = tmp_path / "unmounted-5vmdk"
    unmounted_etc = tmp_path / "unmounted-etc"

    # Both plan_storage and apply_storage reject missing 5-VMDK mounts BEFORE creating
    # any directory or writing production-storage-state.json!
    with pytest.raises(storage_init.StorageInitError, match="mount isolation"):
        storage_init.plan_storage(
            unmounted_root, allow_current_owner=True, topology_profile="enterprise-5vmdk"
        )
    assert not unmounted_root.exists()

    with pytest.raises(storage_init.StorageInitError, match="mount isolation"):
        storage_init.apply_storage(
            unmounted_root,
            etc_dir=unmounted_etc,
            allow_current_owner=True,
            topology_profile="enterprise-5vmdk",
        )
    assert not unmounted_root.exists()
    assert not (unmounted_etc / storage_init.STATE_FILENAME).exists()

    # Even if an old single-disk-standard state file exists in etc_dir, switching to
    # enterprise-5vmdk still enforces mount isolation upfront!
    unmounted_etc.mkdir(parents=True)
    prior_state = unmounted_etc / storage_init.STATE_FILENAME
    prior_state.write_text('{"topology_profile": "single-disk-standard"}\n', encoding="utf-8")
    prior_state.chmod(0o600)
    with pytest.raises(storage_init.StorageInitError, match="mount isolation"):
        storage_init.apply_storage(
            unmounted_root,
            etc_dir=unmounted_etc,
            allow_current_owner=True,
            topology_profile="enterprise-5vmdk",
        )
    assert not unmounted_root.exists()
    assert json.loads(prior_state.read_text("utf-8"))["topology_profile"] == "single-disk-standard"

    # Explicit single-disk-standard profile succeeds cleanly under the single-root mountinfo.
    sd_root = tmp_path / "single-disk-root"
    sd_etc = tmp_path / "single-disk-etc"
    planned_sd = storage_init.plan_storage(
        sd_root, allow_current_owner=True, topology_profile="single-disk-standard"
    )
    assert planned_sd["status"] == "planned"
    applied_sd = storage_init.apply_storage(
        sd_root,
        etc_dir=sd_etc,
        allow_current_owner=True,
        topology_profile="single-disk-standard",
    )
    assert applied_sd["status"] == "initialized"

    # verify_storage checks state_path owner in both allow_current_owner=False and True modes.
    real_lstat = os.lstat

    def nonroot_state_lstat(target: str | os.PathLike[str]) -> os.stat_result:
        st_res = real_lstat(target)
        if Path(target) == sd_etc / storage_init.STATE_FILENAME:
            fields = list(st_res)
            fields[stat.ST_UID] = 1000
            fields[stat.ST_GID] = 1000
            return os.stat_result(fields)
        return st_res

    monkeypatch.setattr(os, "lstat", nonroot_state_lstat)
    owner_drift_prod = storage_init.verify_storage(
        sd_root, etc_dir=sd_etc, allow_current_owner=False
    )
    assert owner_drift_prod["status"] == "drifted"
    assert owner_drift_prod["errors"] == ["state_invalid_owner"]

    monkeypatch.setattr(os, "geteuid", lambda: 2000)
    owner_drift_cur = storage_init.verify_storage(
        sd_root, etc_dir=sd_etc, allow_current_owner=True
    )
    assert owner_drift_cur["status"] == "drifted"
    assert owner_drift_cur["errors"] == ["state_invalid_owner"]
