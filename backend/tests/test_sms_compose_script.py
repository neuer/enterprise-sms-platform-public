"""受控部署入口 deploy/sms-compose 与生命周期锁精悍高覆盖测试。"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WRAPPER = ROOT / "deploy" / "sms-compose"
LOCK_RUNNER = ROOT / "deploy" / "scripts" / "run_with_lifecycle_lock.py"


def _write_exec(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _setup_sandbox_root(tmp_path: Path, *, prod: bool = False) -> tuple[Path, dict[str, str], Path]:
    proj = tmp_path / "platform"
    (proj / "deploy" / "scripts").mkdir(parents=True)
    (proj / "scripts").mkdir(parents=True)
    shutil.copy2(ROOT / "deploy/scripts/api_upstream.py", proj / "deploy/scripts")
    _write_exec(proj / "deploy/scripts/channel_boundary.py",
                "import os,sys\nsys.stdin.read()\n"
                "sys.exit(int(os.environ.get('DENY_CHANNEL_BOUNDARY','0')))\n")
    shutil.copy2(WRAPPER, proj / "deploy" / "sms-compose")
    shutil.copy2(LOCK_RUNNER, proj / "deploy" / "scripts" / "run_with_lifecycle_lock.py")
    shutil.copy2(
        ROOT / "deploy" / "scripts" / "release_manager.py",
        proj / "deploy" / "scripts" / "release_manager.py",
    )
    shutil.copy2(
        ROOT / "deploy" / "scripts" / "storage_preflight.py",
        proj / "deploy" / "scripts" / "storage_preflight.py",
    )
    shutil.copy2(
        ROOT / "deploy" / "scripts" / "initialize_production_storage.py",
        proj / "deploy" / "scripts" / "initialize_production_storage.py",
    )
    shutil.copy2(
        ROOT / "deploy" / "scripts" / "restore_drill.py",
        proj / "deploy" / "scripts" / "restore_drill.py",
    )
    for compose_name in (
        "docker-compose.yml",
        "docker-compose.init-admin.yml",
        "docker-compose.production-storage.yml",
        "docker-compose.production-restart.yml",
        "docker-compose.redis-tls.yml",
    ):
        (proj / "deploy" / compose_name).write_text("services: {}\n", encoding="utf-8")

    # Lightweight stub helpers for runtime secrets & transport/redis preflights so sms-compose
    # exercises real Bash + lock + storage_preflight + release_manager logic deterministically.
    _write_exec(
        proj / "deploy" / "scripts" / "prepare_runtime_secrets.py",
        """#!/usr/bin/env python3
import os, pathlib, sys
args = sys.argv[1:]
cmd = args[0]
rt = pathlib.Path(args[args.index("--runtime-root") + 1])
rt.mkdir(parents=True, mode=0o700, exist_ok=True)
os.chmod(rt, 0o700)
cur = rt / "current"
gen_dir = rt / "generations" / ("generation-" + "a" * 32)
if cmd in ("prepare", "revoke-vendor"):
    print("runtime prepared")
    with open(os.environ["CALL_LOG"], "a", encoding="utf-8") as fh:
        fh.write(f"prepare_runtime_secrets {cmd}\\n")
    gen_dir.mkdir(parents=True, exist_ok=True)
    if cur.is_symlink() or cur.exists():
        cur.unlink()
    cur.symlink_to("generations/generation-" + "a" * 32)
elif cmd == "current-target":
    if not cur.is_symlink():
        raise SystemExit(1)
    print(os.readlink(cur))
elif cmd == "activate":
    target = args[args.index("--target") + 1]
    if cur.is_symlink() or cur.exists():
        cur.unlink()
    cur.symlink_to(target)
elif cmd == "cleanup":
    if cur.is_symlink():
        cur.unlink()
""",
    )
    for stub in (
        "deploy/scripts/render_trusted_proxy_conf.py",
        "deploy/scripts/redis_tls_preflight.py",
        "deploy/scripts/redis_ha_preflight.py",
        "deploy/scripts/redis_tls_rotation_guard.py",
        "deploy/scripts/lifecycle_manager.py",
        "scripts/verify_web_transport.py",
    ):
        _write_exec(
            proj / stub,
            """#!/usr/bin/env python3
import os, pathlib, sys
with open(os.environ["CALL_LOG"], "a", encoding="utf-8") as fh:
    fh.write(pathlib.Path(sys.argv[0]).name + " " + " ".join(sys.argv[1:]) + "\\n")
if os.environ.get("FAIL_GUARD") == pathlib.Path(sys.argv[0]).name:
    raise SystemExit(1)
""",
        )

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    _write_exec(
        fake_bin / "docker",
        """#!/usr/bin/env python3
import os, sys
with open(os.environ["CALL_LOG"], "a", encoding="utf-8") as fh:
    fh.write("docker " + " ".join(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if "ps" in args and "-q" in args:
    if os.environ.get("FAKE_REMAINING") == "1":
        print("cid123")
    raise SystemExit(0)
if "recovery_crypto_probe" in " ".join(args):
    print('{"counts":{"audit_context_keys":4,"encrypted_columns":15,"encrypted_rows":0},"status":"not_applicable_empty"}')
    raise SystemExit(0)
if "SELECT version_num FROM public.alembic_version;" in " ".join(args):
    print("0032_head")
    raise SystemExit(0)
if "alembic_version" in " ".join(args):
    print("0032_head\\n0\\n0\\n0\\nf")
    raise SystemExit(0)
if "pg_restore" in args:
    sys.stdin.buffer.read()
    raise SystemExit(0)
if os.environ.get("FAIL_RECREATE") == "1" and "--force-recreate" in args:
    raise SystemExit(1)
""",
    )

    storage_root = tmp_path / "storage"
    subprocess.run(
        [
            sys.executable,
            str(proj / "deploy" / "scripts" / "initialize_production_storage.py"),
            "apply",
            "--storage-root",
            str(storage_root),
            "--etc-dir",
            str(tmp_path / "etc-sms"),
            "--min-free-gib",
            "0.01",
            "--allow-current-owner",
        ],
        env={**os.environ, "SMS_STORAGE_IGNORE_USAGE_PCT": "1"},
        check=True,
        capture_output=True,
    )

    env_file = proj / ".env"
    if prod:
        env_file.write_text(
            "ENVIRONMENT=production\nDEBUG=0\nAUTH_MOCK=0\nVENDOR_MOCK=0\nCHANNEL_MOCK=0\n"
            "REDIS_HA_MODE=isolated-standalone\nMETRICS_ALLOWED_CIDRS=172.31.250.1/32\n"
            "SMS_EXTERNAL_TLS_MODE=0\nWEB_BIND_IP=127.0.0.1\n",
            encoding="utf-8",
        )
    else:
        env_file.write_text(
            "ENVIRONMENT=development\nDEBUG=1\nAUTH_MOCK=1\nVENDOR_MOCK=1\nCHANNEL_MOCK=1\n"
            "SMS_EXTERNAL_TLS_MODE=0\n",
            encoding="utf-8",
        )
    env_file.chmod(0o600)

    rt_parent = tmp_path / "run-sms"
    rt_parent.mkdir(mode=0o700)
    rt_parent.chmod(0o700)
    call_log = tmp_path / "calls.log"
    call_log.write_text("", encoding="utf-8")

    env = {
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "SMS_PLATFORM_ROOT": str(proj),
        "SMS_RUNTIME_ROOT": str(rt_parent / "secrets"),
        "SMS_SECRETS_MODE": "production" if prod else "development",
        "SMS_STORAGE_ROOT": str(storage_root),
        "SMS_STORAGE_MIN_FREE_GIB": "0.01",
        "SMS_STORAGE_IGNORE_USAGE_PCT": "1",
        "SMS_TRUSTED_PROXY_CONF": str(tmp_path / "trusted-proxies.conf"),
        "CALL_LOG": str(call_log),
    }
    if prod:
        env["SMS_PRODUCTION_SMOKE"] = "1"
        env["SMS_RELEASE_SMOKE"] = "1"
        env["SMS_RELEASE_ROOT"] = str(tmp_path / "releases")
    return proj, env, call_log


def _run(proj: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(proj / "deploy" / "sms-compose"), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _check_first_app_wrapper(proj: Path, env: dict[str, str], call_log: Path) -> None:
    assert _run(proj, env, "enroll-first-app").returncode == 2
    assert _run(proj, env, "catalog-enroll").returncode == 2
    assert _run(proj, env, "catalog-import").returncode == 2
    master, terminal = os.openpty()
    try:
        command = [str(proj / "deploy/sms-compose"), "enroll-first-app"]
        for arguments, expected in ((["--unexpected"], 2), ([], 0)):
            result = subprocess.run(
                command + arguments, stdin=terminal, stdout=terminal, stderr=subprocess.PIPE,
                env={**env, "FAKE_REMAINING": "1"}, check=False, timeout=30,
            )
            assert result.returncode == expected, result.stderr.decode()
        checker = proj / "deploy/scripts/catalog_transfer.py"
        for operation in ("catalog-import", "catalog-enroll"):
            command = [str(proj / "deploy/sms-compose"), operation]
            for arguments, gate, expected in ((["any"], 0, 2), ([], 1, 1), ([], 0, 0)):
                checker.write_text(
                    f"import sys\nassert sys.argv[1:] == ['check']\nsys.exit({gate})\n"
                )
                result = subprocess.run(
                    command + arguments, stdin=terminal, stdout=terminal, stderr=subprocess.PIPE,
                    env={**env, "FAKE_REMAINING": "1"}, check=False, timeout=30,
                )
                assert result.returncode == expected, result.stderr.decode()
    finally:
        os.close(terminal)
        os.close(master)
    runs = [line for line in call_log.read_text().splitlines() if "app.first_app_cli" in line]
    assert len(runs) == 1 and "docker-compose.init-admin.yml" in runs[0]
    assert runs[0].endswith("run --rm --no-deps api python -m app.first_app_cli")
    assert "docker-compose.catalog.yml" not in runs[0]
    imports = [line for line in call_log.read_text().splitlines() if "app.catalog_cli" in line]
    assert len(imports) == 2
    assert all("docker-compose.catalog.yml" in line for line in imports)
    assert all("docker-compose.init-admin.yml" in line for line in imports)
    assert imports[0].endswith("run --rm --no-deps api python -m app.catalog_cli")
    assert imports[1].endswith("run --rm --no-deps api python -m app.catalog_cli enroll")


def test_drill_crypto_probe_preserves_json_on_fresh_runtime(tmp_path: Path) -> None:
    """首次准备运行凭据时也只在 stdout 返回一份恢复探针回执。"""
    proj, env, _ = _setup_sandbox_root(tmp_path)
    result = _run(proj, env, "db-lifecycle", "drill-crypto-probe", "sms_restore_drill_fresh01")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "not_applicable_empty"
    assert "runtime prepared" in result.stderr


def test_development_commands_symlink_wrapper_and_lock_contention(tmp_path: Path) -> None:
    proj, env, call_log = _setup_sandbox_root(tmp_path, prod=False)

    # Symlink to sms-compose resolves target directory properly.
    sym = tmp_path / "sms-compose-link"
    sym.symlink_to(proj / "deploy" / "sms-compose")
    res_sym = subprocess.run(
        [str(sym), "up", "-d"], env=env, capture_output=True, text=True, check=False
    )
    assert res_sym.returncode == 0, res_sym.stderr
    assert "docker compose" in call_log.read_text("utf-8")

    assert _run(proj, env, "run", "--rm", "migrate").returncode == 0
    assert _run(proj, env, "partition-maintenance", "--dry-run").returncode == 0
    assert _run(proj, env, "config").returncode == 0
    assert _run(proj, env, "exec", "-T", "api", "true").returncode == 0
    assert _run(proj, env, "cp", "api:/tmp/a", "/tmp/b").returncode == 0
    assert _run(proj, env, "down", "-v", "--remove-orphans").returncode == 0

    # CLI guard checks: no args, leading option, invalid mode, forged __locked.
    assert _run(proj, env).returncode == 2
    assert _run(proj, env, "--env-file", "x", "up").returncode == 2
    assert _run(proj, {**env, "SMS_SECRETS_MODE": "staging"}, "ps").returncode == 2
    assert _run(proj, env, "__locked", "up").returncode == 2

    # Non-blocking flock rejects concurrent lifecycle operation while lock is held.
    lock_file = Path(f"{env['SMS_RUNTIME_ROOT']}.lifecycle.lock")
    fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        blocked = _run(proj, env, "up", "-d")
        assert blocked.returncode == 1
        assert "lifecycle lock is already held" in blocked.stderr
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_production_safety_boundaries_and_release_lifecycle(tmp_path: Path) -> None:
    proj, env, call_log = _setup_sandbox_root(tmp_path, prod=True)

    # Without SMS_PRODUCTION_SMOKE=1, non-/opt/sms-platform root is rejected immediately.
    no_smoke = {k: v for k, v in env.items() if k != "SMS_PRODUCTION_SMOKE"}
    assert _run(proj, no_smoke, "ps").returncode == 1

    # Production forbids generic exec, cp, down -v, unapproved up args, and diagnostic args.
    assert _run(proj, env, "exec", "api", "sh").returncode == 2
    assert _run(proj, env, "cp", "api:/a", "/b").returncode == 2
    assert _run(proj, env, "down", "-v").returncode == 2
    assert _run(proj, env, "up", "-d", "mock-vendor").returncode == 2
    assert _run(proj, env, "up", "-d", "--scale", "api=2").returncode == 2
    assert _run(proj, env, "logs", "-f").returncode == 2
    assert _run(proj, env, "logs", "--tail=0", "api").returncode == 2
    assert _run(proj, env, "ps", "-a").returncode == 0
    assert _run(proj, env, "logs", "--no-color", "--tail=50", "--since=15m", "api").returncode == 0
    assert _run(proj, env, "config", "--quiet").returncode == 0
    assert _run(proj, env, "db-lifecycle", "pg-dump", "sms").returncode == 2

    # Before release bootstrap, ordinary production `up` is blocked by release start-gate!
    pre_boot = _run(proj, env, "up", "-d")
    assert pre_boot.returncode == 1
    assert "release start gate failed" in pre_boot.stderr

    # Bootstrap a valid 4-image manifest via real `sms-compose release bootstrap` without
    # pre-seeding current.json! Also verify activate + rollback + probe-workers end-to-end.
    manifest_dir = tmp_path / "staged"
    manifest_dir.mkdir()
    manifest_path = manifest_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "release_id": "prod-rel-01",
                "git_sha": "d" * 40,
                "images": {
                    role: f"registry.example.com/sms/{role}@sha256:{'1' * 64}"
                    for role in ("api", "web", "postgres", "redis")
                },
            }
        ),
        encoding="utf-8",
    )
    manifest_v2_dir = tmp_path / "staged-v2"
    manifest_v2_dir.mkdir()
    manifest_v2 = manifest_v2_dir / "manifest.json"
    manifest_v2.write_text(
        json.dumps(
            {
                "release_id": "prod-rel-02",
                "git_sha": "e" * 40,
                "images": {
                    role: f"registry.example.com/sms/{role}@sha256:{'2' * 64}"
                    for role in ("api", "web", "postgres", "redis")
                },
            }
        ),
        encoding="utf-8",
    )

    import http.server
    import threading

    class _ReadyHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200 if self.path == "/readyz" else 404)
            self.end_headers()

        def log_message(self, _fmt: str, *_args: object) -> None:
            return

    ready_srv = http.server.HTTPServer(("127.0.0.1", 0), _ReadyHandler)
    ready_port = ready_srv.server_address[1]
    ready_thread = threading.Thread(target=ready_srv.serve_forever, daemon=True)
    ready_thread.start()
    try:
        (proj / ".env").write_text(
            (proj / ".env").read_text("utf-8") + f"WEB_PORT={ready_port}\n",
            encoding="utf-8",
        )
        boot = _run(
            proj,
            env,
            "release",
            "bootstrap",
            "--manifest",
            str(manifest_path),
            "--confirm-empty-host",
        )
        assert boot.returncode == 0, boot.stderr + boot.stdout
        assert _run(proj, env, "release", "prepare", "--manifest", str(manifest_v2)).returncode == 0
        act = _run(proj, env, "release", "activate", "--release-id", "prod-rel-02")
        assert act.returncode == 0, act.stderr + act.stdout
        rb = _run(proj, env, "release", "rollback", "--release-id", "prod-rel-01")
        assert rb.returncode == 0, rb.stderr + rb.stdout
    finally:
        ready_srv.shutdown()
        ready_srv.server_close()

    assert "app.core.worker_probe" in call_log.read_text("utf-8")
    up_ok = _run(proj, env, "up", "-d", "--remove-orphans")
    assert up_ok.returncode == 0, up_ok.stderr
    _check_first_app_wrapper(proj, env, call_log)
    assert "--no-build" in call_log.read_text("utf-8")

    # Rotate backend succeeds, and rolls back previous generation when recreate fails.
    assert _run(proj, env, "rotate", "backend").returncode == 0
    assert _run(proj, {**env, "FAIL_RECREATE": "1"}, "rotate", "backend").returncode != 0
    assert _run(proj, env, "partition-maintenance").returncode == 0
    assert _run(proj, env, "host-lifecycle", "backup").returncode == 0
    assert _run(proj, env, "security-report").returncode == 2
    assert _run(proj, env, "probe-workers").returncode == 0
    assert _run(proj, env, "probe-web-readyz").returncode == 0

    # Unsafe production .env flags (DEBUG=1, VENDOR_MOCK=1, shell image override) fail closed.
    assert _run(proj, {**env, "SMS_API_IMAGE": "evil:latest"}, "up", "-d").returncode == 1
    assert _run(proj, {**env, "DEBUG": "1"}, "up", "-d").returncode == 1
    (proj / ".env").write_text(
        (proj / ".env").read_text("utf-8").replace("VENDOR_MOCK=0", "VENDOR_MOCK=1"),
        encoding="utf-8",
    )
    assert _run(proj, env, "up", "-d").returncode == 1


def test_standalone_restore_drill_cli_and_external_tls_quoted_env(tmp_path: Path) -> None:
    from tests.test_restore_drill import build_valid_bundle, write_0600

    proj, env, call_log = _setup_sandbox_root(tmp_path / "prod-drill", prod=True)
    # Prepare active runtime generation once (simulating running sms-platform.service).
    subprocess.run(
        [
            sys.executable,
            str(proj / "deploy" / "scripts" / "prepare_runtime_secrets.py"),
            "prepare",
            "--source-dir",
            str(proj / "deploy" / "secrets"),
            "--runtime-root",
            env["SMS_RUNTIME_ROOT"],
        ],
        env=env,
        check=True,
    )
    call_log.write_text("", encoding="utf-8")

    # Create valid AES-256-CBC encrypted snapshot payload using real openssl so standalone CLI runs!
    pw_file = write_0600(tmp_path / "pw", "strong-drill-passphrase-1234")
    rcg_file = write_0600(tmp_path / "rcg", "rcg-001\n")
    bkg_file = write_0600(tmp_path / "bkg", "bkg-001\n")
    marker_file = write_0600(tmp_path / "marker", "preproduction-restore-host-v1\n")
    db_path, manifest_path = build_valid_bundle(tmp_path / "bundle")
    subprocess.run(
        [
            "openssl",
            "enc",
            "-aes-256-cbc",
            "-pbkdf2",
            "-iter",
            "600000",
            "-salt",
            "-pass",
            f"file:{pw_file}",
            "-out",
            str(db_path),
        ],
        input=b"fake-pg-dump-stream",
        check=True,
    )
    db_path.chmod(0o600)
    # Recompute manifest & SHA256SUMS after writing real openssl ciphertext.
    sys.path.insert(0, str(ROOT / "deploy" / "scripts"))
    import restore_drill as rd

    sha, size = rd.sha256_file(db_path)
    manifest = json.loads(manifest_path.read_text("utf-8"))
    manifest["files"]["database"] = {"name": db_path.name, "sha256": sha, "size_bytes": size}
    rd.atomic_write_json(manifest_path, manifest)
    m_sha, _ = rd.sha256_file(manifest_path)
    sums = [f"{m_sha}  manifest.json"] + [
        f"{manifest['files'][r]['sha256']}  {manifest['files'][r]['name']}"
        for r in manifest["files"]
    ]
    write_0600(manifest_path.parent / "SHA256SUMS", "\n".join(sorted(sums)) + "\n")

    # Run standalone restore_drill.py CLI WITHOUT pre-holding SMS_LIFECYCLE_LOCKED!
    drill_proc = subprocess.run(
        [
            sys.executable,
            str(proj / "deploy" / "scripts" / "restore_drill.py"),
            str(db_path),
            str(manifest_path),
            "--root",
            str(proj),
            "--passphrase-file",
            str(pw_file),
            "--recovery-crypto-generation-id-file",
            str(rcg_file),
            "--backup-passphrase-generation-id-file",
            str(bkg_file),
            "--preproduction-marker-file",
            str(marker_file),
            "--drill-database",
            "sms_restore_drill_cli001",
            "--allow-current-owner",
        ],
        env={**env, "DRILL_ENV": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert drill_proc.returncode == 0, drill_proc.stderr + drill_proc.stdout
    assert json.loads(drill_proc.stdout)["status"] == "verified"
    logged = call_log.read_text("utf-8")
    # Existing production `current` runtime generation was reused (not re-prepared)!
    assert "prepare_runtime_secrets prepare" not in logged
    # `drill-migrate` invoked `run --rm --no-deps -e DB_NAME=... migrate`!
    assert "run --rm --no-deps -e DB_NAME=sms_restore_drill_cli001 migrate\n" in logged

    # 空白隔离机首次创建凭据，也必须通过持锁 CLI 的严格回执解析。
    call_log.write_text("", encoding="utf-8")
    fresh = subprocess.run(
        drill_proc.args,
        env={**env, "DRILL_ENV": "1", "SMS_RUNTIME_ROOT": str(tmp_path / "fresh-secrets")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert fresh.returncode == 0, fresh.stderr
    assert json.loads(fresh.stdout)["status"] == "verified"
    assert call_log.read_text().count("prepare_runtime_secrets prepare\n") == 1

    # Quoted .env values with SMS_EXTERNAL_TLS_MODE="1" use container-internal web readyz probe!
    call_log.write_text("", encoding="utf-8")
    (proj / ".env").write_text(
        'ENVIRONMENT="production"\nDEBUG="0"\nAUTH_MOCK=\'0\'\nVENDOR_MOCK="0"\nCHANNEL_MOCK="0"\n'
        "REDIS_HA_MODE=isolated-standalone\nMETRICS_ALLOWED_CIDRS=172.31.250.1/32\n"
        'SMS_EXTERNAL_TLS_MODE="1"\nSMS_TRUSTED_PROXY_CIDRS="172.31.250.1/32"\n'
        'WEB_BIND_IP="127.0.0.1"\n',
        encoding="utf-8",
    )
    (proj / ".env").chmod(0o600)
    m_dir = tmp_path / "staged-tls"
    m_dir.mkdir()
    m_tls = m_dir / "manifest.json"
    m_tls.write_text(
        json.dumps(
            {
                "release_id": "tls-rel-01",
                "git_sha": "f" * 40,
                "images": {
                    role: f"registry.example.com/sms/{role}@sha256:{'3' * 64}"
                    for role in ("api", "web", "postgres", "redis")
                },
            }
        ),
        encoding="utf-8",
    )
    boot_tls = _run(
        proj, env, "release", "bootstrap", "--manifest", str(m_tls), "--confirm-empty-host"
    )
    assert boot_tls.returncode == 0, boot_tls.stderr + boot_tls.stdout
    tls_logged = call_log.read_text("utf-8")
    assert "exec -T web wget -q -T 3 -O /dev/null http://127.0.0.1:8080/readyz" in tls_logged
    assert "--mode 1 --cidrs 172.31.250.1/32 --validate-only" in tls_logged


def test_real_production_mode_ignores_external_readyz_url_override(tmp_path: Path) -> None:
    proj, env, call_log = _setup_sandbox_root(tmp_path / "real-prod", prod=True)
    # Smoke mode explicitly honors SMS_RELEASE_READYZ_URL when set.
    _write_exec(
        proj / "deploy" / "scripts" / "release_manager.py",
        """#!/usr/bin/env python3
import os, sys
env_val = os.environ.get("SMS_RELEASE_READYZ_URL", "")
with open(os.environ["CALL_LOG"], "a", encoding="utf-8") as fh:
    fh.write("release_manager " + " ".join(sys.argv[1:]) + f" ENV={env_val}\\n")
""",
    )
    smoke_custom = _run(
        proj,
        {**env, "SMS_RELEASE_READYZ_URL": "http://127.0.0.1:29999/smoke-readyz"},
        "release",
        "status",
    )
    assert smoke_custom.returncode == 0
    assert (
        "--readyz-url http://127.0.0.1:29999/smoke-readyz status "
        "ENV=http://127.0.0.1:29999/smoke-readyz"
    ) in call_log.read_text("utf-8")

    # Simulate real production mode (PRODUCTION_SMOKE=0, no SMS_RELEASE_SMOKE) on a sandbox copy
    # whose /opt/sms-platform root check points at `proj`.
    call_log.write_text("", encoding="utf-8")
    wrapper_copy = proj / "deploy" / "sms-compose"
    wrapper_text = wrapper_copy.read_text("utf-8").replace("/opt/sms-platform", str(proj))
    wrapper_text = wrapper_text.replace("/usr/bin/python3", sys.executable)
    wrapper_copy.write_text(wrapper_text, encoding="utf-8")
    (proj / ".env").write_text(
        "ENVIRONMENT=production\nDEBUG=0\nAUTH_MOCK=0\nVENDOR_MOCK=0\nCHANNEL_MOCK=0\n"
        "REDIS_HA_MODE=isolated-standalone\nMETRICS_ALLOWED_CIDRS=172.31.250.1/32\n"
        "SMS_EXTERNAL_TLS_MODE=0\nWEB_BIND_IP=127.0.0.1\nWEB_PORT=18080\n",
        encoding="utf-8",
    )
    (proj / ".env").chmod(0o600)
    real_prod_env = {
        k: v
        for k, v in env.items()
        if k not in {"SMS_PRODUCTION_SMOKE", "SMS_RELEASE_SMOKE", "SMS_RELEASE_ROOT"}
    }
    real_prod_env["SMS_RELEASE_READYZ_URL"] = "http://127.0.0.1:9999/spoofed-readyz"
    res_real = _run(proj, real_prod_env, "release", "status")
    assert res_real.returncode == 0, res_real.stderr
    real_logged = call_log.read_text("utf-8")
    assert "--readyz-url http://127.0.0.1:18080/readyz status ENV=\n" in real_logged
    assert "spoofed-readyz" not in real_logged


def test_backup_status_stdout_is_one_result_after_production_preflight(tmp_path: Path) -> None:
    """真实包装器在持锁路径运行预检，发布端只解析备份状态这一份 JSON。"""
    proj, env, _ = _setup_sandbox_root(tmp_path, prod=True)
    for key in ("SMS_PRODUCTION_SMOKE", "SMS_RELEASE_SMOKE", "SMS_RELEASE_ROOT"):
        del env[key]
    wrapper = proj / "deploy/sms-compose"
    wrapper.write_text(
        wrapper.read_text()
        .replace("/opt/sms-platform", str(proj))
        .replace("/etc/sms-platform", str(tmp_path / "etc"))
        .replace("/usr/bin/python3", sys.executable)
    )
    scripts = proj / "deploy/scripts"
    _write_exec(
        scripts / "host_python_preflight.py",
        """import json, os, sys
assert sys.argv[1:] == ["lifecycle"]
if os.environ.get("FAIL_PREFLIGHT"):
    raise SystemExit(7)
print(json.dumps({"event":"host_python_preflight","status":"passed"}))
""",
    )
    _write_exec(
        scripts / "lifecycle_manager.py",
        """import json, os, sys
assert os.environ["SMS_LIFECYCLE_LOCKED"] == "1"
assert sys.argv[-1] == "backup-status"
print(json.dumps({"status":"healthy","latest_backup":{"integrity_verified":True}}))
""",
    )
    result = _run(proj, env, "host-lifecycle", "backup-status")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "status": "healthy",
        "latest_backup": {"integrity_verified": True},
    }
    assert "host_python_preflight" in result.stderr

    failed = _run(proj, {**env, "FAIL_PREFLIGHT": "1"}, "host-lifecycle", "backup-status")
    assert failed.returncode == 7
    assert not failed.stdout

def test_channel_mount_violation_aborts_before_preparation(tmp_path: Path) -> None:
    proj, env, log = _setup_sandbox_root(tmp_path)
    result = _run(proj, dict(env, DENY_CHANNEL_BOUNDARY="1"), "up", "-d")
    assert result.returncode
    calls = log.read_text()
    assert "--profile channel-maintenance config --format json" in calls
    assert "revoke-vendor" not in calls and " up -d" not in calls
