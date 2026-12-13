"""单机四镜像原子发布管理器单元测试（高语句与分支覆盖）。"""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy" / "scripts"))

import release_manager as rm  # noqa: E402


def write_manifest(
    path: Path,
    *,
    release_id: str = "rel-20261130-01",
    git_sha: str = "a" * 40,
    tag_char: str = "1",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = tag_char * 64
    payload = {
        "release_id": release_id,
        "git_sha": git_sha,
        "app_version": "1.6.0",
        "schema_revision": "0032_head",
        "images": {
            "api": f"registry.example.com/sms/api@sha256:{digest}",
            "web": {"ref": f"registry.example.com/sms/web@sha256:{digest}"},
            "postgres": f"registry.example.com/sms/postgres@sha256:{digest}",
            "redis": f"registry.example.com/sms/redis@sha256:{digest}",
        },
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    path.chmod(0o600)
    return path


def test_manifest_validation_and_state_transitions(tmp_path: Path) -> None:
    m_path = write_manifest(tmp_path / "m1" / "manifest.json")
    parsed = rm.validate_manifest(m_path)
    assert parsed["release_id"] == "rel-20261130-01"
    assert "outbox-dispatcher" in parsed["managed_services"]  # type: ignore[operator]

    with pytest.raises(rm.ReleaseError, match="missing"):
        rm.validate_manifest(tmp_path / "nope.json")

    sym = tmp_path / "sym-manifest.json"
    sym.symlink_to(m_path)
    with pytest.raises(rm.ReleaseError, match="regular"):
        rm.validate_manifest(sym)

    for bad_doc in (
        "[]",
        '{"release_id": "../bad", "git_sha": "' + "a" * 40 + '"}',
        '{"release_id": "rel-1", "git_sha": "short"}',
        '{"release_id": "rel-1", "git_sha": "' + "a" * 40 + '", "images": {}}',
        json.dumps(
            {
                "release_id": "rel-1",
                "git_sha": "a" * 40,
                "images": {
                    "api": "unpinned:latest",
                    "web": "x@sha256:" + "1" * 64,
                    "postgres": "x@sha256:" + "1" * 64,
                    "redis": "x@sha256:" + "1" * 64,
                },
            }
        ),
    ):
        bad_p = tmp_path / "bad.json"
        bad_p.write_text(bad_doc, encoding="utf-8")
        with pytest.raises(rm.ReleaseError):
            rm.validate_manifest(bad_p)

    assert (
        rm.transition_release_state(rm.ReleaseState.PREPARED, rm.ReleaseState.ACTIVATING)
        == rm.ReleaseState.ACTIVATING
    )
    with pytest.raises(rm.ReleaseError, match="illegal"):
        rm.transition_release_state(rm.ReleaseState.SUCCEEDED, rm.ReleaseState.PREPARED)


def test_bootstrap_prepare_activate_auto_rollback_and_manual_rollback(tmp_path: Path) -> None:
    env_file = tmp_path / "platform.env"
    env_file.write_text("ENVIRONMENT=production\nSMS_API_IMAGE=old\n", encoding="utf-8")
    rel_root = tmp_path / "releases"
    calls: list[tuple[str, ...]] = []
    ready_sequence: list[bool] = [True]

    def fake_compose(cmd: Sequence[str]) -> None:
        calls.append(tuple(cmd))

    def fake_probe(_url: str) -> bool:
        return ready_sequence.pop(0) if ready_sequence else True

    mgr = rm.ReleaseManager(
        platform_root=tmp_path,
        environment_file=env_file,
        release_root=rel_root,
        readyz_attempts=2,
        readyz_interval_s=0.0,
        compose_runner=fake_compose,
        probe_fn=fake_probe,
        sleeper=lambda _: None,
    )

    # Empty start_gate and status fail closed before bootstrap.
    assert mgr.start_gate()[0] == 1
    assert mgr.status()[0] == 1
    assert mgr.status("missing-rel")[0] == 1

    m1 = write_manifest(tmp_path / "s1" / "manifest.json", release_id="rel-v1", tag_char="1")
    with pytest.raises(rm.ReleaseError, match="confirm-empty-host"):
        mgr.bootstrap(m1, confirm_empty_host=False)

    boot = mgr.bootstrap(m1, confirm_empty_host=True)
    assert boot["state"] == "succeeded"
    assert mgr.start_gate()[0] == 0
    assert mgr.status()[0] == 0
    assert mgr.status("rel-v1")[0] == 0
    assert f"SMS_API_IMAGE=registry.example.com/sms/api@sha256:{'1' * 64}" in env_file.read_text()

    # Bootstrap on already initialized host is rejected.
    with pytest.raises(rm.ReleaseError, match="already exists"):
        mgr.bootstrap(m1, confirm_empty_host=True)

    # Prepare v2 (idempotent on identical manifest, rejects conflicting overwrite) & activate v2.
    m2 = write_manifest(
        tmp_path / "s2" / "manifest.json", release_id="rel-v2", git_sha="b" * 40, tag_char="2"
    )
    assert mgr.prepare(m2)["state"] == "prepared"
    assert mgr.prepare(m2)["state"] == "prepared"
    act2 = mgr.activate("rel-v2")
    assert act2["state"] == "succeeded"
    with pytest.raises(rm.ReleaseError, match="already exists"):
        mgr.prepare(m2)

    # Prepare v3 whose readyz probe fails -> automatic rollback to rel-v2!
    m3 = write_manifest(
        tmp_path / "s3" / "manifest.json", release_id="rel-v3", git_sha="c" * 40, tag_char="3"
    )
    mgr.prepare(m3)
    # Rollback to a release that is only `prepared` (never migrated/succeeded) must be refused!
    with pytest.raises(rm.ReleaseError, match="never succeeded"):
        mgr.rollback("rel-v3")

    ready_sequence[:] = [False, False, True]
    with pytest.raises(rm.ReleaseError, match="rolled back to rel-v2"):
        mgr.activate("rel-v3")
    _, cur_after_rb = mgr.status()
    assert cur_after_rb["current"]["release_id"] == "rel-v2"  # type: ignore[index]
    assert mgr.status("rel-v3")[0] == 1
    assert f"SMS_API_IMAGE=registry.example.com/sms/api@sha256:{'2' * 64}" in env_file.read_text()

    # Rollback to a `rolled_back` release that has never succeeded must also be refused!
    with pytest.raises(rm.ReleaseError, match="never succeeded"):
        mgr.rollback("rel-v3")

    # Prepare v4 whose activation and auto-rollback both fail (`failed` state) -> rollback refused!
    m4 = write_manifest(
        tmp_path / "s4" / "manifest.json", release_id="rel-v4", git_sha="d" * 40, tag_char="4"
    )
    mgr.prepare(m4)
    ready_sequence[:] = [False, False, False, False]
    with pytest.raises(rm.ReleaseError, match="rollback failed"):
        mgr.activate("rel-v4")
    assert mgr.status("rel-v4")[1]["target"]["state"] == "failed"  # type: ignore[index]
    with pytest.raises(rm.ReleaseError, match="never succeeded"):
        mgr.rollback("rel-v4")

    # Explicit manual rollback from rel-v2 back to rel-v1 (recorded in previous.json).
    ready_sequence[:] = [True]
    assert any(cmd[-1] == "probe-workers" for cmd in calls)
    rb_res = mgr.rollback()
    assert rb_res["release_id"] == "rel-v1"
    status_code, global_status = mgr.status()
    rel_code, rel_status = mgr.status("rel-v1")
    assert status_code == 0 and rel_code == 0
    assert global_status["current"]["release_id"] == "rel-v1"  # type: ignore[index]
    assert rel_status["target"] == global_status["current"]

    # Manual rollback failure restores prior environment_file bytes AND recreates current stack!
    calls.clear()
    ready_sequence[:] = [False, False, True]
    with pytest.raises(rm.ReleaseError, match="readyz"):
        mgr.rollback("rel-v2")
    assert f"SMS_API_IMAGE=registry.example.com/sms/api@sha256:{'1' * 64}" in env_file.read_text()
    up_calls = [cmd for cmd in calls if cmd[-3:] == ("up", "-d", "--remove-orphans")]
    assert len(up_calls) == 2

    # Manual rollback double-fault (target probe fails AND restoring current stack fails).
    ready_sequence[:] = [False, False, False, False]
    with pytest.raises(rm.ReleaseError, match="restoring rel-v1 failed"):
        mgr.rollback("rel-v2")

    # Re-activating previously SUCCEEDED (rel-v2) and ROLLED_BACK (rel-v3) releases succeeds!
    ready_sequence[:] = [True, True]
    assert mgr.activate("rel-v2")["state"] == "succeeded"
    assert mgr.activate("rel-v3")["state"] == "succeeded"


def test_sanitized_child_env_strips_private_wrapper_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SMS_INTERNAL_PLATFORM_ENV_FILE", "/tmp/private.env")
    monkeypatch.setenv("SMS_AUTH_POLICY_DIR", "/tmp/auth-policy")
    monkeypatch.setenv("SMS_SECURITY_REPORT_CONTROL_DIR", "/tmp/sec-ctrl")
    monkeypatch.setenv("SMS_RELEASE_READYZ_URL", "http://127.0.0.1:9999/evil")
    monkeypatch.setenv("SMS_LIFECYCLE_LOCKED", "1")
    cleaned = rm._sanitized_child_env()
    assert "SMS_INTERNAL_PLATFORM_ENV_FILE" not in cleaned
    assert "SMS_AUTH_POLICY_DIR" not in cleaned
    assert "SMS_SECURITY_REPORT_CONTROL_DIR" not in cleaned
    assert "SMS_RELEASE_READYZ_URL" not in cleaned
    assert cleaned["SMS_LIFECYCLE_LOCKED"] == "1"


def test_compose_probe_web_readyz_enforces_bounded_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess as sp

    seen_timeouts: list[float | None] = []

    def fake_subprocess_run(
        cmd: list[str], **kwargs: object
    ) -> sp.CompletedProcess[str]:
        timeout_arg = kwargs.get("timeout")
        seen_timeouts.append(float(timeout_arg) if isinstance(timeout_arg, int | float) else None)
        if cmd[-1] == "probe-web-readyz":
            raise sp.TimeoutExpired(cmd=cmd, timeout=rm.COMPOSE_PROBE_TIMEOUT_S)
        return sp.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(sp, "run", fake_subprocess_run)
    rm._default_compose_runner(["/opt/sms-platform/deploy/sms-compose", "up", "-d"])
    assert seen_timeouts == [None]

    with pytest.raises(rm.ReleaseError, match="timed out"):
        rm._default_compose_runner(["/opt/sms-platform/deploy/sms-compose", "probe-web-readyz"])
    assert seen_timeouts[-1] == rm.COMPOSE_PROBE_TIMEOUT_S

    mgr = rm.ReleaseManager(
        platform_root=tmp_path,
        environment_file=tmp_path / ".env",
        release_root=tmp_path / "releases",
        readyz_url=rm.COMPOSE_WEB_READYZ_URL,
        readyz_attempts=1,
        sleeper=lambda _: None,
    )
    assert mgr._probe_readyz_once() is False


def test_first_release_failure_double_fault_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("ENVIRONMENT=production\n", encoding="utf-8")

    # Failure with no previous release restores env and marks FAILED, then allows empty-host retry!
    fail_empty = True

    def flaky_empty_compose(_cmd: Sequence[str]) -> None:
        if fail_empty:
            raise rm.ReleaseError("migrate boom")

    mgr_empty = rm.ReleaseManager(
        platform_root=tmp_path,
        environment_file=env_file,
        release_root=tmp_path / "rel-empty",
        readyz_attempts=1,
        compose_runner=flaky_empty_compose,
        probe_fn=lambda _: not fail_empty,
    )
    m0 = write_manifest(tmp_path / "m0" / "manifest.json", release_id="rel-fail0")
    with pytest.raises(rm.ReleaseError, match="no previous release"):
        mgr_empty.bootstrap(m0, confirm_empty_host=True)
    assert mgr_empty.status("rel-fail0")[1]["target"]["state"] == "failed"  # type: ignore[index]
    with pytest.raises(rm.ReleaseError, match="cannot rollback"):
        mgr_empty.rollback()

    # Empty host retry via bootstrap recovers the same release_id cleanly.
    fail_empty = False
    retried = mgr_empty.bootstrap(m0, confirm_empty_host=True)
    assert retried["state"] == "succeeded"

    # Compose-internal readyz URL invokes `sms-compose probe-web-readyz` with default probe.
    probe_compose_calls: list[tuple[str, ...]] = []
    mgr_ext_tls = rm.ReleaseManager(
        platform_root=tmp_path,
        environment_file=env_file,
        release_root=tmp_path / "rel-ext-tls",
        readyz_url=rm.COMPOSE_WEB_READYZ_URL,
        readyz_attempts=2,
        readyz_interval_s=0.0,
        compose_runner=lambda c: probe_compose_calls.append(tuple(c)),
        sleeper=lambda _: None,
    )
    m_tls = write_manifest(tmp_path / "mtls" / "manifest.json", release_id="rel-tls-1")
    assert mgr_ext_tls.bootstrap(m_tls, confirm_empty_host=True)["state"] == "succeeded"
    assert any(cmd[-1] == "probe-web-readyz" for cmd in probe_compose_calls)

    # CLI main() end-to-end across prepare / bootstrap / status / start-gate / rollback.
    monkeypatch.setattr(rm, "_default_compose_runner", lambda _cmd: None)
    monkeypatch.setattr(rm, "_default_probe", lambda _url, timeout_s=3.0: True)
    monkeypatch.setenv("SMS_PRODUCTION_SMOKE", "1")
    cli_rel = tmp_path / "cli-releases"
    base = [
        "--root",
        str(tmp_path),
        "--environment-file",
        str(env_file),
        "--release-root",
        str(cli_rel),
        "--mode",
        "production",
    ]
    c1 = write_manifest(tmp_path / "c1" / "manifest.json", release_id="cli-v1", tag_char="4")
    c2 = write_manifest(tmp_path / "c2" / "manifest.json", release_id="cli-v2", tag_char="5")

    assert rm.main([*base, "bootstrap", "--manifest", str(c1), "--confirm-empty-host"]) == 0
    assert rm.main([*base, "start-gate"]) == 0
    assert rm.main([*base, "prepare", "--manifest", str(c2)]) == 0
    assert rm.main([*base, "activate", "--release-id", "cli-v2"]) == 0
    assert rm.main([*base, "status"]) == 0
    assert rm.main([*base, "rollback", "--release-id", "cli-v1"]) == 0
    capsys.readouterr()

    assert rm.main([*base, "activate", "--release-id", "nonexistent"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "failed"
