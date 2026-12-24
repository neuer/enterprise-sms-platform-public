"""单文件隔离恢复演练执行器单元测试（高语句与分支覆盖）。"""

from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy" / "scripts"))

import restore_drill as rd  # noqa: E402


def write_0600(path: Path, content: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8") if isinstance(content, str) else content
    path.write_bytes(data)
    path.chmod(0o600)
    return path


def build_valid_bundle(
    base: Path,
    *,
    snap_id: str = "20261130T120000Z-abcdef123456",
    rcg: str = "rcg-001",
    bkg: str = "bkg-001",
) -> tuple[Path, Path]:
    snap_dir = base / snap_id
    snap_dir.mkdir(parents=True, mode=0o700)
    snap_dir.chmod(0o700)
    db_file = write_0600(snap_dir / "sms.dump.enc", b"encrypted-db-payload")
    repo_file = write_0600(snap_dir / "repository.bundle", b"git-bundle-bytes")
    env_file = write_0600(snap_dir / "environment.enc", b"encrypted-env")

    files_meta: dict[str, dict[str, object]] = {}
    for role, fp in (
        ("database", db_file),
        ("repository_archive", repo_file),
        ("environment", env_file),
    ):
        sha, size = rd.sha256_file(fp)
        files_meta[role] = {"name": fp.name, "sha256": sha, "size_bytes": size}

    manifest_path = snap_dir / "manifest.json"
    manifest: dict[str, object] = {
        "backup_passphrase_generation_id": bkg,
        "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "database": "sms",
        "files": files_meta,
        "git_commit": "a" * 40,
        "recovery_crypto_generation_id": rcg,
        "schema_version": 1,
        "secrets_included": False,
        "snapshot_id": snap_id,
    }
    rd.atomic_write_json(manifest_path, manifest)
    m_sha, _ = rd.sha256_file(manifest_path)
    sums = [f"{m_sha}  manifest.json"] + [
        f"{files_meta[r]['sha256']}  {files_meta[r]['name']}" for r in files_meta
    ]
    write_0600(snap_dir / "SHA256SUMS", "\n".join(sorted(sums)) + "\n")
    return db_file, manifest_path


class FakeRestoreRunner(rd.CommandRunner):
    def __init__(
        self,
        *,
        audit_flag: str = "f",
        fail_step: str | None = None,
        fail_drop: bool = False,
        probe_status: str = "not_applicable_empty",
    ) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.audit_flag = audit_flag
        self.fail_step = fail_step
        self.fail_drop = fail_drop
        self.probe_status = probe_status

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
        if "DROP DATABASE" in joined:
            if self.fail_drop:
                raise rd.CommandFailure("drop failed")
            return ""
        if self.fail_step and self.fail_step in joined:
            raise rd.CommandFailure(f"injected failure at {self.fail_step}")
        if "verify-crypto" in cmd:
            raise AssertionError("retired verify-crypto command must not be invoked")
        if any(arg.startswith("DRILL_DB=") for arg in cmd):
            raise AssertionError("DRILL_DB env var must not be used; use db-lifecycle")
        if "drill-crypto-probe" in cmd:
            return json.dumps(
                {
                    "counts": {
                        "audit_context_keys": 4,
                        "encrypted_columns": 15,
                        "encrypted_rows": 0,
                    },
                    "status": self.probe_status,
                }
            )
        if "SELECT version_num FROM public.alembic_version;" in joined:
            return "0032_head\n"
        if "alembic_version" in joined:
            return f"0032_head\n2\n15\n4\n{self.audit_flag}\n"
        return ""

    def pipeline_from_file(
        self,
        input_path: Path,
        producer: Sequence[str],
        consumer: Sequence[str],
        *,
        timeout_seconds: float = 3600.0,
    ) -> None:
        _ = (input_path, producer, consumer, timeout_seconds)
        self.calls.append(("pipeline_from_file",))
        if self.fail_step == "pg_restore":
            raise rd.CommandFailure("restore stream failed")


def test_generation_passphrase_drill_db_and_bundle_validators(tmp_path: Path) -> None:
    uid, gid = os.geteuid(), os.getegid()
    assert rd.validate_generation_id("rcg-2026.01_a") == "rcg-2026.01_a"
    with pytest.raises(ValueError, match="format"):
        rd.validate_generation_id("BAD ID!")

    gen_file = write_0600(tmp_path / "rcg", "rcg-valid-01\n")
    actual_gen = rd.read_root_generation_id_file(gen_file, expected_uid=uid, expected_gid=gid)
    assert actual_gen == "rcg-valid-01"

    for bad_bytes in (b"", b"a\nb\n", b"bad\r\n", b"\xff\xfe", b"x" * 200):
        write_0600(gen_file, bad_bytes)
        with pytest.raises(ValueError):
            rd.read_root_generation_id_file(gen_file, expected_uid=uid, expected_gid=gid)

    gen_file.chmod(0o644)
    with pytest.raises(ValueError, match="0600"):
        rd.read_root_generation_id_file(gen_file, expected_uid=uid, expected_gid=gid)
    with pytest.raises(ValueError, match="missing"):
        rd.read_root_generation_id_file(tmp_path / "missing", expected_uid=uid, expected_gid=gid)

    sym = tmp_path / "sym-gen"
    sym.symlink_to(gen_file)
    with pytest.raises(ValueError, match="regular"):
        rd.read_root_generation_id_file(sym, expected_uid=uid, expected_gid=gid)

    write_0600(gen_file, "rcg-valid-01\n")
    with pytest.raises(ValueError, match="owner"):
        rd.read_root_generation_id_file(gen_file, expected_uid=uid + 1, expected_gid=gid)

    pw = write_0600(tmp_path / "pw", "short")
    with pytest.raises(ValueError, match="16 bytes"):
        rd.validate_passphrase_file(pw, expected_uid=uid, expected_gid=gid)
    write_0600(pw, "long-enough-secret-passphrase")
    rd.validate_passphrase_file(pw, expected_uid=uid, expected_gid=gid)

    assert rd.validate_drill_database("sms_restore_drill_abc123") == "sms_restore_drill_abc123"
    for bad_db in ("sms", "other_db", "sms_restore_drill_BAD"):
        with pytest.raises(ValueError, match="drill database"):
            rd.validate_drill_database(bad_db)

    db_path, manifest_path = build_valid_bundle(tmp_path / "bundles")
    manifest, m_sha, db_sha = rd.validate_snapshot_bundle(
        db_path, manifest_path, expected_uid=uid, expected_gid=gid
    )
    assert manifest["database"] == "sms" and len(m_sha) == 64 and len(db_sha) == 64

    # Extra file in bundle fails closed.
    extra = write_0600(manifest_path.parent / "rogue.txt", "rogue")
    with pytest.raises(ValueError, match="unexpected"):
        rd.validate_snapshot_bundle(db_path, manifest_path, expected_uid=uid, expected_gid=gid)
    extra.unlink()

    # Tampered payload fails closed.
    write_0600(db_path, b"tampered-bytes")
    with pytest.raises(ValueError, match="SHA-256"):
        rd.validate_snapshot_bundle(db_path, manifest_path, expected_uid=uid, expected_gid=gid)


def test_bundle_edge_errors(tmp_path: Path) -> None:
    db_path, manifest_path = build_valid_bundle(tmp_path / "b2")
    with pytest.raises(ValueError, match="same bundle"):
        rd.validate_snapshot_bundle(tmp_path / "other.enc", manifest_path)

    manifest_path.parent.chmod(0o755)
    with pytest.raises(ValueError, match="0700"):
        rd.validate_snapshot_bundle(db_path, manifest_path)
    manifest_path.parent.chmod(0o700)

    # Malformed & duplicate SHA256SUMS lines.
    with pytest.raises(ValueError, match="malformed"):
        rd._parse_sums("not-a-valid-sum\n")
    h64 = "0" * 64
    with pytest.raises(ValueError, match="duplicate"):
        rd._parse_sums(f"{h64}  a.txt\n{h64}  a.txt\n")

    # Manifest schema edge cases: non-dict, database!=sms, bad commit, bad files, wrong db pointer.
    orig = json.loads(manifest_path.read_text("utf-8"))
    mut: Mapping[str, object]
    for mut in (
        {"snapshot_id": "wrong"},
        {"database": "other"},
        {"git_commit": "xyz"},
        {"created_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat()},
        {"files": {}},
        {"files": {**orig["files"], "database": "bad"}},
        {"files": {**orig["files"], "database": {"name": "a/b"}}},
    ):
        patched = {**orig, **mut}
        rd.atomic_write_json(manifest_path, patched)
        m_sha, _ = rd.sha256_file(manifest_path)
        sums_text = (manifest_path.parent / "SHA256SUMS").read_text("utf-8")
        lines = [
            f"{m_sha}  manifest.json" if ln.endswith("  manifest.json") else ln
            for ln in sums_text.splitlines()
        ]
        write_0600(manifest_path.parent / "SHA256SUMS", "\n".join(lines) + "\n")
        with pytest.raises(ValueError):
            rd.validate_snapshot_bundle(db_path, manifest_path)

    # Restore valid manifest, then check wrong snapshot pointer & SHA256SUMS manifest mismatch.
    rd.atomic_write_json(manifest_path, orig)
    with pytest.raises(ValueError, match="manifest.json digest"):
        rd.validate_snapshot_bundle(db_path, manifest_path)
    m_sha, _ = rd.sha256_file(manifest_path)
    lines = [
        f"{m_sha}  manifest.json" if ln.endswith("  manifest.json") else ln
        for ln in (manifest_path.parent / "SHA256SUMS").read_text("utf-8").splitlines()
    ]
    write_0600(manifest_path.parent / "SHA256SUMS", "\n".join(lines) + "\n")
    with pytest.raises(ValueError, match="database payload"):
        rd.validate_snapshot_bundle(manifest_path.parent / "environment.enc", manifest_path)

    # Probe parser & marker mismatch & generation mismatch & deadline exceeded.
    pw2 = write_0600(tmp_path / "pw2", "x" * 20)
    svc = rd.RestoreService(
        rd.RestoreConfig(tmp_path, tmp_path / ".env", db_path, manifest_path, pw2)
    )
    bad_probes = (
        "[]",
        '{"counts": {}}',
        '{"counts": {"encrypted_columns": 15}, "status": "performed"}',
        '{"counts": {"encrypted_columns": 15, "audit_context_keys": 3}, "status": "performed"}',
        '{"counts": {"encrypted_columns": 15, "audit_context_keys": 4}, "status": "bad"}',
    )
    for bad_probe in bad_probes:
        with pytest.raises(ValueError, match="crypto probe"):
            svc._parse_probe_receipt(bad_probe)

    with pytest.raises(rd.CommandTimeout):
        rd._run_pipe(
            [sys.executable, "-c", "import time; time.sleep(2)"],
            [sys.executable, "-c", "import time; time.sleep(2)"],
            timeout_seconds=0.05,
            label="test",
        )


def test_command_runner_real_processes_and_pipelines(tmp_path: Path) -> None:
    runner = rd.CommandRunner()
    out = runner.run([sys.executable, "-c", "print('ok')"], env={"X_TEST": "1"})
    assert out.strip() == "ok"

    with pytest.raises(rd.CommandFailure):
        runner.run([sys.executable, "-c", "raise SystemExit(3)"])
    with pytest.raises(rd.CommandTimeout):
        runner.run([sys.executable, "-c", "import time; time.sleep(2)"], timeout_seconds=0.05)

    target = tmp_path / "pipe.bin"
    upper_script = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read().upper())"
    runner.pipeline_to_file(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'hello-stream')"],
        [sys.executable, "-c", upper_script],
        target,
    )
    assert target.read_bytes() == b"HELLO-STREAM"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    sink = tmp_path / "restored.bin"
    sink_script = (
        f"import pathlib, sys; pathlib.Path({str(sink)!r}).write_bytes(sys.stdin.buffer.read())"
    )
    runner.pipeline_from_file(
        target,
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"],
        [sys.executable, "-c", sink_script],
    )
    assert sink.read_bytes() == b"HELLO-STREAM"

    bad_out = tmp_path / "bad.bin"
    with pytest.raises(rd.CommandFailure):
        runner.pipeline_to_file(
            [sys.executable, "-c", "raise SystemExit(2)"],
            [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
            bad_out,
        )
    assert not bad_out.exists()


def test_restore_service_success_cleanup_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DRILL_ENV", "1")
    db_path, manifest_path = build_valid_bundle(tmp_path / "bundles", rcg="rcg-01", bkg="bkg-01")
    pw = write_0600(tmp_path / "passphrase", "very-strong-backup-passphrase")
    rcg_file = write_0600(tmp_path / "rcg", "rcg-01\n")
    bkg_file = write_0600(tmp_path / "bkg", "bkg-01\n")
    marker = write_0600(tmp_path / "marker", rd.PREPRODUCTION_MARKER_CONTENT)
    report = tmp_path / "reports" / "drill.json"

    cfg = rd.RestoreConfig(
        platform_root=tmp_path,
        environment_file=tmp_path / ".env",
        snapshot_path=db_path,
        manifest_path=manifest_path,
        passphrase_file=pw,
        recovery_crypto_generation_id_file=rcg_file,
        backup_passphrase_generation_id_file=bkg_file,
        preproduction_marker_file=marker,
        report_path=report,
        drill_database="sms_restore_drill_fixed01",
    )
    runner = FakeRestoreRunner(probe_status="performed")
    res = rd.RestoreService(cfg, runner=runner).execute()
    assert res.status == "verified"
    assert res.alembic_version == "0032_head"
    assert res.checks["audit_append_only"] is True
    assert res.checks["runtime_roles_least_privilege"] is True
    sql_queries = [c[-1] for c in runner.calls if "alembic_version" in c[-1]]
    assert len(sql_queries) == 2
    assert sql_queries.pop(0) == "SELECT version_num FROM public.alembic_version;"
    assert "has_table_privilege('sms_metrics', 'audit_log', 'INSERT')" in sql_queries[0]
    assert "rolsuper OR rolcreatedb OR rolcreaterole" in sql_queries[0]
    assert json.loads(report.read_text("utf-8"))["snapshot_id"] == res.snapshot_id
    assert any("DROP DATABASE" in " ".join(c) for c in runner.calls)

    # Audit privilege violation fails closed and still drops temporary drill DB.
    bad_audit_runner = FakeRestoreRunner(audit_flag="t")
    with pytest.raises(rd.RestoreCommandFailure):
        rd.RestoreService(cfg, runner=bad_audit_runner).execute()
    assert any("DROP DATABASE" in " ".join(c) for c in bad_audit_runner.calls)

    # Cleanup failure raises RestoreCleanupFailure.
    with pytest.raises(rd.RestoreCleanupFailure, match="restore failed"):
        rd.RestoreService(
            cfg, runner=FakeRestoreRunner(fail_step="pg_restore", fail_drop=True)
        ).execute()
    with pytest.raises(rd.RestoreCleanupFailure, match="failed to drop"):
        rd.RestoreService(cfg, runner=FakeRestoreRunner(fail_drop=True)).execute()

    # Missing DRILL_ENV via CLI returns exit 1 structured lifecycle_alert; patched runner returns 0.
    monkeypatch.delenv("DRILL_ENV")
    assert rd.main([str(db_path), str(manifest_path), "--allow-current-owner"]) == 1
    missing_env_alert = json.loads(capsys.readouterr().out)
    assert missing_env_alert["status"] == "failed"
    assert missing_env_alert["event"] == "lifecycle_alert"
    assert missing_env_alert["error_type"] == "ValueError"

    monkeypatch.setenv("DRILL_ENV", "1")
    rt_dir = tmp_path / "rt-lock-parent"
    rt_dir.mkdir(mode=0o700)
    rt_dir.chmod(0o700)
    monkeypatch.setenv("SMS_RUNTIME_ROOT", str(rt_dir / "secrets"))
    observed_lock_env: list[tuple[str | None, str | None]] = []

    class LockInspectingRunner(FakeRestoreRunner):
        def run(
            self,
            args: Sequence[str],
            *,
            env: Mapping[str, str] | None = None,
            timeout_seconds: float = 300.0,
        ) -> str:
            observed_lock_env.append(
                (os.environ.get("SMS_LIFECYCLE_LOCKED"), os.environ.get("SMS_LIFECYCLE_LOCK_FD"))
            )
            return super().run(args, env=env, timeout_seconds=timeout_seconds)

    monkeypatch.setattr(rd, "CommandRunner", LockInspectingRunner)
    rc = rd.main(
        [
            str(db_path),
            str(manifest_path),
            "--root",
            str(tmp_path),
            "--passphrase-file",
            str(pw),
            "--recovery-crypto-generation-id-file",
            str(rcg_file),
            "--backup-passphrase-generation-id-file",
            str(bkg_file),
            "--preproduction-marker-file",
            str(marker),
            "--report",
            str(tmp_path / "cli-report.json"),
            "--allow-current-owner",
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["status"] == "verified"
    assert observed_lock_env and all(
        locked == "1" and bool(fd and fd.isdigit()) for locked, fd in observed_lock_env
    )
    assert "SMS_LIFECYCLE_LOCKED" not in os.environ

    # Unexpected OSError in CLI is redacted without leaking sensitive path or phone material.
    def boom_os_error(_self: rd.RestoreService) -> rd.RestoreResult:
        raise PermissionError(13, "Permission denied", "/secret/path/13800138000")

    monkeypatch.setattr(rd.RestoreService, "execute", boom_os_error)
    assert rd.main([str(db_path), str(manifest_path), "--allow-current-owner"]) == 1
    os_alert = json.loads(capsys.readouterr().out)
    assert os_alert == {
        "error": "os_operation_failed",
        "error_type": "PermissionError",
        "event": "lifecycle_alert",
        "operation": "restore-drill",
        "status": "failed",
    }
