"""单机备份与恢复演练生命周期管理器单元测试（高语句与分支覆盖）。"""

from __future__ import annotations

import json
import stat
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy" / "scripts"))

import lifecycle_manager as lm  # noqa: E402
import restore_drill as rd  # noqa: E402


def write_0600(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


class FakeLifecycleRunner(rd.CommandRunner):
    def __init__(self, *, fail_backup: bool = False) -> None:
        self.fail_backup = fail_backup
        self.calls: list[tuple[str, ...]] = []

    def run(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float = 300.0,
    ) -> str:
        _ = (env, timeout_seconds)
        cmd = tuple(args)
        self.calls.append(cmd)
        joined = " ".join(cmd)
        if "rev-parse HEAD" in joined:
            return "b" * 40 + "\n"
        if "bundle create" in joined:
            Path(cmd[cmd.index("create") + 1]).write_bytes(b"fake-git-bundle")
            return ""
        if "drill-crypto-probe" in cmd:
            return json.dumps(
                {
                    "counts": {"audit_context_keys": 4, "encrypted_columns": 15},
                    "status": "performed",
                }
            )
        if "SELECT version_num FROM public.alembic_version;" in joined:
            return "0032_head\n"
        if "alembic_version" in joined:
            return "0032_head\n1\n5\n2\nf\n"
        return ""

    def pipeline_to_file(
        self,
        producer: Sequence[str],
        consumer: Sequence[str],
        output_path: Path,
        *,
        timeout_seconds: float = 3600.0,
    ) -> None:
        _ = (consumer, timeout_seconds)
        if "pg_dump" in producer or producer[-3:] == ("db-lifecycle", "pg-dump", "sms"):
            assert producer[-3:] == ("db-lifecycle", "pg-dump", "sms")
        if self.fail_backup:
            raise rd.CommandFailure("simulated pg_dump failure")
        output_path.write_bytes(b"encrypted-payload-" + output_path.name.encode("ascii"))
        output_path.chmod(0o600)

    def pipeline_from_file(
        self,
        input_path: Path,
        producer: Sequence[str],
        consumer: Sequence[str],
        *,
        timeout_seconds: float = 3600.0,
    ) -> None:
        _ = (input_path, producer, consumer, timeout_seconds)


def make_fixture(tmp_path: Path) -> tuple[Path, Path, lm.LifecycleConfig]:
    env_file = write_0600(tmp_path / "platform.env", "ENVIRONMENT=production\n")
    pw_file = write_0600(tmp_path / "passphrase", "strong-passphrase-123456")
    rcg_file = write_0600(tmp_path / "rcg", "rcg-prod-01\n")
    bkg_file = write_0600(tmp_path / "bkg", "bkg-prod-01\n")
    marker_file = write_0600(tmp_path / "marker", rd.PREPRODUCTION_MARKER_CONTENT)
    out_root = tmp_path / "backups"
    cfg_path = write_0600(
        tmp_path / "lifecycle.json",
        json.dumps(
            {
                "schema_version": 1,
                "environment_file": str(env_file),
                "output_root": str(out_root),
                "recovery_crypto_generation_id_file": str(rcg_file),
                "backup_passphrase_generation_id_file": str(bkg_file),
                "preproduction_marker_file": str(marker_file),
                "database": "sms",
                "retention_days": 35,
                "minimum_snapshots": 1,
                "max_backup_seconds": 600,
                "max_backup_age_hours": 24,
                "max_restore_age_hours": 192,
                "max_restore_seconds": 600,
            }
        ),
    )
    cfg = lm.LifecycleConfig.from_file(cfg_path, platform_root=tmp_path)
    return cfg_path, pw_file, cfg


def test_backup_drill_status_and_retention_pruning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, pw_file, cfg = make_fixture(tmp_path)
    mgr = lm.LifecycleManager(
        cfg, passphrase_file=pw_file, runner=FakeLifecycleRunner(), allow_current_owner=True
    )

    # Initial status is degraded (exit 2) before any backup exists.
    code0, st0 = mgr.status(require_restore=False)
    assert code0 == 2 and "missing_backup" in st0["issues"]  # type: ignore[operator]

    # Backup creates 0700 snapshot dir, current symlink, and ledger_committed state.
    b_res = mgr.backup()
    snap_id = str(b_res["snapshot_id"])
    assert b_res["commit_phase"] == "ledger_committed"
    assert mgr.current_link.is_symlink()
    assert stat.S_IMODE((mgr.snapshots_dir / snap_id).stat().st_mode) == 0o700

    # backup-status is healthy (0), while full status requires restore drill (2).
    code_bs, st_bs = mgr.status(require_restore=False)
    assert code_bs == 0 and st_bs["status"] == "healthy"
    code_s, st_s = mgr.status(require_restore=True)
    assert code_s == 2 and "missing_restore_drill" in st_s["issues"]  # type: ignore[operator]

    # Drill verifies backup and marks full status healthy (0).
    monkeypatch.setenv("DRILL_ENV", "1")
    d_res = mgr.drill()
    assert d_res["status"] == "verified"
    code_full, st_full = mgr.status(require_restore=True)
    assert code_full == 0 and st_full["status"] == "healthy"

    # Expired verified snapshot beyond minimum_snapshots is pruned on next backup.
    old_id = "20200101T000000Z-111111111111"
    (mgr.snapshots_dir / old_id).mkdir(mode=0o700)
    state = json.loads(mgr.state_path.read_text("utf-8"))
    state["snapshots"][old_id] = {
        "created_at": (datetime.now(UTC) - timedelta(days=90)).isoformat().replace("+00:00", "Z"),
        "integrity_verified": True,
        "snapshot_id": old_id,
    }
    rd.atomic_write_json(mgr.state_path, state)
    # Advance clock name collision avoided via distinct timestamp or clean second backup if needed:
    (mgr.snapshots_dir / snap_id).rename(mgr.snapshots_dir / "20261130T000000Z-bbbbbbbbbbbb")
    state["snapshots"]["20261130T000000Z-bbbbbbbbbbbb"] = state["snapshots"].pop(snap_id)
    rd.atomic_write_json(mgr.state_path, state)
    b2 = mgr.backup()
    assert old_id in b2["pruned_snapshots"]  # type: ignore[operator]
    assert not (mgr.snapshots_dir / old_id).exists()


def test_failure_cleanup_staleness_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path, pw_file, cfg = make_fixture(tmp_path)

    # Invalid config variants fail closed.
    sym_cfg = tmp_path / "sym-lifecycle.json"
    sym_cfg.symlink_to(cfg_path)
    with pytest.raises(lm.LifecycleError, match="regular"):
        lm.LifecycleConfig.from_file(sym_cfg, platform_root=tmp_path)

    for bad_json in (
        '{"schema_version": 2}',
        '{"schema_version": 1, "database": "BAD-DB"}',
        '{"schema_version": 1, "environment_file": "/a", "output_root": "/b", "retention_days": 0}',
    ):
        bad_file = write_0600(tmp_path / "bad-cfg.json", bad_json)
        with pytest.raises(lm.LifecycleError):
            lm.LifecycleConfig.from_file(bad_file, platform_root=tmp_path)

    # Failed backup cleans up partial snapshot directory and drill without backup fails.
    failing_mgr = lm.LifecycleManager(
        cfg,
        passphrase_file=pw_file,
        runner=FakeLifecycleRunner(fail_backup=True),
        allow_current_owner=True,
    )
    with pytest.raises(rd.CommandFailure):
        failing_mgr.backup()
    assert list(failing_mgr.snapshots_dir.iterdir()) == []
    with pytest.raises(lm.LifecycleError, match="no verified backup"):
        failing_mgr.drill()

    # Stale RPO & stale restore drill detection, plus CLI main() coverage.
    monkeypatch.setenv("DRILL_ENV", "1")
    monkeypatch.setattr(lm, "CommandRunner", FakeLifecycleRunner)
    base_cli = [
        "--root",
        str(tmp_path),
        "--config",
        str(cfg_path),
        "--passphrase-file",
        str(pw_file),
        "--allow-current-owner",
    ]
    assert lm.main(["backup", *base_cli]) == 0
    assert lm.main(["restore-drill", *base_cli]) == 0
    assert lm.main(["backup-status", *base_cli]) == 0
    assert lm.main(["status", *base_cli]) == 0
    capsys.readouterr()

    # Corrupt timestamp to exceed RPO and restore drill age, and tamper bundle.
    state = json.loads((cfg.output_root / "lifecycle-state.json").read_text("utf-8"))
    old_iso = (datetime.now(UTC) - timedelta(days=20)).isoformat().replace("+00:00", "Z")
    state["latest_backup"]["created_at"] = old_iso
    state["latest_backup"]["snapshot_id"] = "bad_id"
    state["latest_restore"]["completed_at"] = old_iso
    rd.atomic_write_json(cfg.output_root / "lifecycle-state.json", state)

    assert lm.main(["status", *base_cli]) == 2
    degraded = json.loads(capsys.readouterr().out)
    assert set(degraded["issues"]) >= {
        "invalid_snapshot_id",
        "backup_integrity_failed",
        "backup_rpo_exceeded",
        "restore_drill_stale",
    }

    assert lm.main(["backup", "--config", str(tmp_path / "missing.json")]) == 1
    failed_alert = json.loads(capsys.readouterr().out)
    assert failed_alert == {
        "error": "os_operation_failed",
        "error_type": "FileNotFoundError",
        "event": "lifecycle_alert",
        "operation": "backup",
        "status": "failed",
    }
    assert "missing.json" not in json.dumps(failed_alert)
