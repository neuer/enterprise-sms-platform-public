"""26 件权威 Secret 零泄漏自动化引导器单元测试。"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import io
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import cast

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy" / "scripts"))

import bootstrap_authority_secrets as bootstrap  # noqa: E402
import prepare_runtime_secrets as runtime_secrets  # noqa: E402

PKCS8_PEM_BEGIN = b"-----" + b"BEGIN " + b"PRIVATE " + b"KEY-----\n"
PKCS8_PEM_END = b"-----" + b"END " + b"PRIVATE " + b"KEY-----\n"
SAMPLE_PKCS8_KEY = (
    PKCS8_PEM_BEGIN
    + b"MC4CAQAwBQYDK2VwBCIEIF5mYWtlLXRlc3Qta2V5LWZvci11bml0LXRlc3Rpbmc=\n"
    + PKCS8_PEM_END
)


def make_paths(tmp_path: Path) -> bootstrap.BootstrapPaths:
    etc_dir = tmp_path / "etc-sms"
    return bootstrap.BootstrapPaths(
        authority_dir=etc_dir / "secrets",
        backup_secrets_dir=etc_dir / "backup-secrets",
        etc_dir=etc_dir,
    )


def make_staging(tmp_path: Path, entries: dict[str, bytes], *, name: str = "staging") -> Path:
    staging = tmp_path / name
    staging.mkdir(mode=0o700, exist_ok=True)
    staging.chmod(0o700)
    for key, payload in entries.items():
        target = staging / key
        target.write_bytes(payload)
        target.chmod(0o600)
    return staging


def run_cli(argv: list[str]) -> tuple[int, dict[str, object]]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    code = bootstrap.main(argv, stdout=stdout, stderr=stderr)
    raw = stdout.getvalue().strip() or stderr.getvalue().strip()
    return code, json.loads(raw)


def test_canonical_inventory_partition_is_exact() -> None:
    internal = frozenset(bootstrap.INTERNAL_SECRET_NAMES)
    external = bootstrap.EXTERNAL_SECRET_NAMES
    assert len(bootstrap.INTERNAL_SECRET_NAMES) == 22
    assert len(internal) == 22
    assert len(external) == 4
    assert internal.isdisjoint(external)
    assert internal | external == runtime_secrets.CANONICAL_SECRET_NAMES
    assert bootstrap.DATABASE_PASSWORD_NAMES == runtime_secrets.DATABASE_PASSWORD_NAMES
    assert bootstrap.REDIS_PASSWORD_NAMES == runtime_secrets.REDIS_PASSWORD_NAMES


def test_plan_and_status_lifecycle_and_cli_arg_positions(tmp_path: Path) -> None:
    paths = make_paths(tmp_path)
    base_flags = [
        "--authority-dir", str(paths.authority_dir),
        "--backup-secrets-dir", str(paths.backup_secrets_dir),
        "--etc-dir", str(paths.etc_dir),
        "--allow-current-owner",
    ]
    code_plan, plan_report = run_cli([*base_flags, "plan"])
    assert code_plan == 0
    assert plan_report["status"] == "incomplete"
    assert len(cast(list[str], plan_report["missing_internal"])) == 22
    assert len(cast(list[str], plan_report["missing_external"])) == 4
    assert plan_report["ldap_bind_mode"] == "absent"

    code_status, status_report = run_cli(["status", *base_flags])
    assert code_status == 1
    assert status_report["status"] == "incomplete"


def test_init_internal_generates_valid_distinct_material_and_is_idempotent(
    tmp_path: Path,
) -> None:
    paths = make_paths(tmp_path)
    first = bootstrap.init_internal(paths, allow_current_owner=True)
    assert first["status"] == "initialized"
    assert len(cast(list[str], first["created"])) == 22
    assert first["skipped_existing"] == []
    assert sorted(cast(list[str], first["auxiliary_created"])) == [
        "generation-id",
        "recovery-crypto-generation-id",
        "sms-backup-passphrase",
    ]
    assert first["ldap_bind_mode"] == "absent"

    assert stat.S_IMODE(paths.authority_dir.lstat().st_mode) == 0o700
    assert stat.S_IMODE(paths.backup_secrets_dir.lstat().st_mode) == 0o700
    assert not (paths.authority_dir / bootstrap.LOCK_FILE_NAME).exists()
    assert (paths.etc_dir / bootstrap.LOCK_FILE_NAME).is_file()

    snapshot_before: dict[str, bytes] = {}
    for name in bootstrap.INTERNAL_SECRET_NAMES:
        secret_file = paths.authority_dir / name
        assert stat.S_IMODE(secret_file.lstat().st_mode) == 0o600
        snapshot_before[name] = secret_file.read_bytes()

    keyring_raw_keys: set[bytes] = set()
    for name in bootstrap.KEYRING_SECRET_NAMES:
        parsed = json.loads(snapshot_before[name].decode("ascii"))
        assert parsed["active_version"] == 1
        raw_key = base64.b64decode(parsed["keys"]["1"], validate=True)
        assert len(raw_key) == 32
        keyring_raw_keys.add(raw_key)
    assert len(keyring_raw_keys) == 4

    audit_decoded = {
        base64.b64decode(snapshot_before[name], validate=True)
        for name in bootstrap.AUDIT_SECRET_NAMES
    }
    assert len(audit_decoded) == 4
    assert all(len(item) == 32 for item in audit_decoded)

    priv = base64.b64decode(snapshot_before["alert_credential_private_key"], validate=True)
    pub = base64.b64decode(snapshot_before["alert_credential_public_key"], validate=True)
    assert runtime_secrets._x25519_public(priv) == pub

    metrics_token = snapshot_before["metrics_scrape_token"]
    assert b"\n" not in metrics_token
    assert len(base64.urlsafe_b64decode(metrics_token)) == 48

    for group in (bootstrap.DATABASE_PASSWORD_NAMES, bootstrap.REDIS_PASSWORD_NAMES):
        values = [snapshot_before[name] for name in group]
        assert len(set(values)) == len(values)
        for val in values:
            assert len(val) == 48
            assert b"\n" not in val
            assert runtime_secrets._SERVICE_PASSWORD_PATTERN.fullmatch(val) is not None

    rec_id = paths.recovery_generation_path.read_text(encoding="ascii").strip()
    bak_id = paths.backup_generation_path.read_text(encoding="ascii").strip()
    assert re.fullmatch(r"rcg-[0-9a-f]{32}", rec_id) is not None
    assert re.fullmatch(r"bkg-[0-9a-f]{32}", bak_id) is not None
    assert len(base64.b64decode(paths.backup_passphrase_path.read_bytes(), validate=True)) == 48

    second = bootstrap.init_internal(paths, allow_current_owner=True)
    assert second["created"] == []
    assert len(cast(list[str], second["skipped_existing"])) == 22
    assert second["auxiliary_created"] == []
    assert len(cast(list[str], second["auxiliary_skipped_existing"])) == 3
    for name, original in snapshot_before.items():
        assert (paths.authority_dir / name).read_bytes() == original
    assert paths.recovery_generation_path.read_text(encoding="ascii").strip() == rec_id
    assert paths.backup_generation_path.read_text(encoding="ascii").strip() == bak_id


def test_local_auth_only_and_external_import_with_zero_leakage(tmp_path: Path) -> None:
    paths = make_paths(tmp_path)
    base_flags = [
        "--authority-dir", str(paths.authority_dir),
        "--backup-secrets-dir", str(paths.backup_secrets_dir),
        "--etc-dir", str(paths.etc_dir),
        "--allow-current-owner",
    ]
    code, init_out = run_cli(["init-internal", "--local-auth-only", *base_flags])
    assert code == 0
    assert init_out["ldap_bind_mode"] == "placeholder_disabled"
    assert "ldap_bind_password" in cast(list[str], init_out["created"])

    code_idem, idem_out = run_cli(["init-internal", "--local-auth-only", *base_flags])
    assert code_idem == 0
    assert "ldap_bind_password" in cast(list[str], idem_out["skipped_existing"])
    assert idem_out["ldap_bind_mode"] == "placeholder_disabled"

    staging = make_staging(
        tmp_path,
        {
            "vendor_secret_name": b"vendor-acct-secret-never-print-001",
            "vendor_secret_key": b"vendor-hmac-key-secret-never-print-002",
            "redis_tls_server_key": SAMPLE_PKCS8_KEY,
        },
    )
    probe_hardlink = tmp_path / "inode-zeroize-probe"
    os.link(staging / "vendor_secret_key", probe_hardlink)
    original_len = probe_hardlink.stat().st_size

    code_imp, imp_out = run_cli(
        ["import-external", "--staging-dir", str(staging), *base_flags]
    )
    assert code_imp == 0
    assert imp_out["imported"] == [
        "redis_tls_server_key",
        "vendor_secret_key",
        "vendor_secret_name",
    ]
    assert imp_out["ldap_bind_mode"] == "placeholder_disabled"
    assert list(staging.iterdir()) == []
    assert probe_hardlink.read_bytes() == b"\x00" * original_len

    code_ver, ver_out = run_cli(["verify", *base_flags])
    assert code_ver == 0
    assert ver_out["status"] == "verified"
    assert ver_out["ldap_bind_mode"] == "placeholder_disabled"

    code_st, st_out = run_cli(["status", *base_flags])
    assert code_st == 0
    assert st_out["status"] == "ready"

    # End-to-end runtime generation compatibility check with prepare_runtime_secrets.
    uid, gid = os.geteuid(), os.getegid()
    runtime_root = tmp_path / "runtime-secrets"
    tls_dir = tmp_path / "redis-tls"
    tls_dir.mkdir(mode=0o755)
    ca_path = tls_dir / "ca.pem"
    cert_path = tls_dir / "server.pem"
    ca_path.write_bytes(b"fixture-ca-cert\n")
    cert_path.write_bytes(b"fixture-server-cert\n")
    ca_path.chmod(0o644)
    cert_path.chmod(0o644)
    runtime_secrets.prepare(
        source_dir=paths.authority_dir,
        runtime_root=runtime_root,
        mode="production",
        backend_owner=(uid, gid),
        postgres_owner=(uid, gid),
        migrate_owner=(uid, gid),
        redis_owner=(uid, gid),
        production_source_owner=(uid, gid),
        redis_tls_public_owner=(uid, gid),
        redis_tls_ca_path=ca_path,
        redis_tls_certificate_path=cert_path,
        require_root=False,
    )
    assert (runtime_root / "current").is_symlink()

    # Rotate LDAP from placeholder to external secret via --replace-existing.
    ldap_staging = make_staging(
        tmp_path,
        {"ldap_bind_password": b"real-ad-bind-secret-never-leak-999"},
        name="staging-ldap",
    )
    code_no_rep, _ = run_cli(
        ["import-external", "--staging-dir", str(ldap_staging), *base_flags]
    )
    assert code_no_rep == 1
    assert (ldap_staging / "ldap_bind_password").is_file()

    code_rep, rep_out = run_cli(
        [
            "import-external",
            "--staging-dir", str(ldap_staging),
            "--replace-existing",
            *base_flags,
        ]
    )
    assert code_rep == 0
    assert rep_out["replaced"] == ["ldap_bind_password"]
    assert rep_out["ldap_bind_mode"] == "external"

    # Zero-credential-leakage audit across all outputs and receipt file.
    combined_outputs = "\n".join(
        [
            json.dumps(init_out),
            json.dumps(imp_out),
            json.dumps(ver_out),
            json.dumps(st_out),
            json.dumps(rep_out),
            paths.receipt_path.read_text(encoding="utf-8"),
        ]
    )
    all_secret_files = [
        *(paths.authority_dir / name for name in runtime_secrets.CANONICAL_SECRET_NAMES),
        paths.backup_passphrase_path,
    ]
    for secret_file in all_secret_files:
        raw_bytes = secret_file.read_bytes().strip()
        text_val = raw_bytes.decode("ascii", errors="ignore")
        if len(text_val) >= 8:
            assert text_val not in combined_outputs
            assert text_val[:12] not in combined_outputs
        digest = hashlib.sha256(secret_file.read_bytes()).hexdigest()
        assert digest not in combined_outputs
        assert digest[:16] not in combined_outputs


def test_partial_alert_keypair_recovery_and_mismatch_rejection(tmp_path: Path) -> None:
    paths = make_paths(tmp_path)
    paths.etc_dir.mkdir(mode=0o755)
    paths.authority_dir.mkdir(mode=0o700)

    # Orphan public key without private key must fail closed.
    pub_only = paths.authority_dir / "alert_credential_public_key"
    pub_only.write_bytes(base64.b64encode(b"q" * 32))
    pub_only.chmod(0o600)
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="without"):
        bootstrap.init_internal(paths, allow_current_owner=True)

    # Private key alone derives matching public key without overwriting private key.
    pub_only.unlink()
    priv_bytes = b"k" * 32
    priv_b64 = base64.b64encode(priv_bytes)
    priv_file = paths.authority_dir / "alert_credential_private_key"
    priv_file.write_bytes(priv_b64)
    priv_file.chmod(0o600)
    result = bootstrap.init_internal(paths, allow_current_owner=True)
    assert "alert_credential_private_key" in cast(list[str], result["skipped_existing"])
    assert "alert_credential_public_key" in cast(list[str], result["created"])
    assert priv_file.read_bytes() == priv_b64
    derived_pub = base64.b64decode(pub_only.read_bytes(), validate=True)
    assert derived_pub == runtime_secrets._x25519_public(priv_bytes)

    # Mismatched public key fails closed on subsequent run.
    pub_only.write_bytes(base64.b64encode(b"z" * 32))
    pub_only.chmod(0o600)
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="does not match"):
        bootstrap.init_internal(paths, allow_current_owner=True)


def test_import_external_and_verify_reject_invalid_inputs_and_locks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = make_paths(tmp_path)

    # Non-root without --allow-current-owner must fail closed when not root.
    if os.geteuid() != 0:
        with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="root:root"):
            bootstrap.init_internal(paths, allow_current_owner=False)

    # Symlink authority directory rejected.
    real_dir = tmp_path / "real-secrets"
    real_dir.mkdir(mode=0o700)
    paths.etc_dir.mkdir(mode=0o755)
    paths.authority_dir.symlink_to(real_dir)
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="symlink"):
        bootstrap.plan(paths, allow_current_owner=True)
    paths.authority_dir.unlink()

    # Staging validation failures: missing, bad mode, empty, disallowed secret, bad PEM.
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="unavailable"):
        bootstrap.import_external(
            paths, staging_dir=tmp_path / "missing", allow_current_owner=True,
        )

    bad_mode_staging = tmp_path / "bad-mode"
    bad_mode_staging.mkdir(mode=0o755)
    bad_mode_staging.chmod(0o755)
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="mode"):
        bootstrap.import_external(
            paths, staging_dir=bad_mode_staging, allow_current_owner=True,
        )

    empty_staging = tmp_path / "empty-staging"
    empty_staging.mkdir(mode=0o700)
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="empty"):
        bootstrap.import_external(paths, staging_dir=empty_staging, allow_current_owner=True)

    disallowed_staging = make_staging(
        tmp_path, {"jwt_secret": b"not-allowed-here"}, name="disallowed",
    )
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="not allowed"):
        bootstrap.import_external(
            paths, staging_dir=disallowed_staging, allow_current_owner=True,
        )

    bad_pem_staging = make_staging(
        tmp_path, {"redis_tls_server_key": b"not-a-pkcs8-key"}, name="bad-pem",
    )
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="PKCS#8"):
        bootstrap.import_external(
            paths, staging_dir=bad_pem_staging, allow_current_owner=True,
        )
    assert (bad_pem_staging / "redis_tls_server_key").read_bytes() == b"not-a-pkcs8-key"

    # Lock contention fails closed via CLI error JSON.
    bootstrap.init_internal(paths, local_auth_only=True, allow_current_owner=True)
    lock_fd = os.open(paths.etc_dir / bootstrap.LOCK_FILE_NAME, os.O_RDWR)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code_locked, err_locked = run_cli(
            [
                "init-internal",
                "--authority-dir", str(paths.authority_dir),
                "--backup-secrets-dir", str(paths.backup_secrets_dir),
                "--etc-dir", str(paths.etc_dir),
                "--allow-current-owner",
            ]
        )
        assert code_locked == 1
        assert err_locked["status"] == "failed"
        assert "already held" in str(err_locked["error"])
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    # Corrupted receipt JSON and unexpected file in authority_dir fail closed.
    paths.receipt_path.write_text("{broken-json", encoding="utf-8")
    paths.receipt_path.chmod(0o600)
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="invalid JSON"):
        bootstrap.plan(paths, allow_current_owner=True)
    paths.receipt_path.unlink()

    rogue = paths.authority_dir / "rogue_extra_file"
    rogue.write_bytes(b"rogue")
    rogue.chmod(0o600)
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="unexpected entry"):
        bootstrap.plan(paths, allow_current_owner=True)
    rogue.unlink()

    # Race simulation: FileExistsError during os.link skips without overwriting.
    target_metric = paths.authority_dir / "metrics_scrape_token"
    saved_metric = target_metric.read_bytes()
    target_metric.unlink()

    def simulated_race_link(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        dst_path = Path(dst)
        dst_path.write_bytes(saved_metric)
        dst_path.chmod(0o600)
        raise FileExistsError("simulated concurrent writer")

    monkeypatch.setattr(os, "link", simulated_race_link)
    outcome = bootstrap._install_secret(
        target_metric,
        "metrics_scrape_token",
        b"new-value-that-loses-race",
        (os.geteuid(), os.getegid()),
    )
    assert outcome == "skipped_existing"
    assert target_metric.read_bytes() == saved_metric


def test_verify_failure_branches_and_same_dir_staging(tmp_path: Path) -> None:
    paths = make_paths(tmp_path)
    bootstrap.init_internal(paths, local_auth_only=True, allow_current_owner=True)
    staging = make_staging(
        tmp_path,
        {
            "vendor_secret_name": b"vendor-name-verify-test",
            "vendor_secret_key": b"vendor-key-verify-test",
            "redis_tls_server_key": SAMPLE_PKCS8_KEY,
        },
        name="staging-ver",
    )
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="distinct"):
        bootstrap.import_external(
            paths, staging_dir=paths.authority_dir, allow_current_owner=True,
        )
    bootstrap.import_external(paths, staging_dir=staging, allow_current_owner=True)

    # Corrupt recovery generation ID -> verify fails closed.
    orig_rec = paths.recovery_generation_path.read_bytes()
    paths.recovery_generation_path.write_bytes(b"bad id with spaces\n")
    paths.recovery_generation_path.chmod(0o600)
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="invalid"):
        bootstrap.verify(paths, allow_current_owner=True)
    paths.recovery_generation_path.write_bytes(orig_rec)
    paths.recovery_generation_path.chmod(0o600)

    # Missing backup passphrase -> verify fails closed.
    orig_pass = paths.backup_passphrase_path.read_bytes()
    paths.backup_passphrase_path.unlink()
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="passphrase"):
        bootstrap.verify(paths, allow_current_owner=True)

    # Backup passphrase < 16 UTF-8 bytes or invalid UTF-8 -> plan/init/verify fail closed!
    for bad_passphrase in (
        b"short-15-bytes!",
        b"short-15-bytes!\n",
        "短口令四字".encode(),
        b"\xff\xfe" * 10,
    ):
        paths.backup_passphrase_path.write_bytes(bad_passphrase)
        paths.backup_passphrase_path.chmod(0o600)
        with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="passphrase"):
            bootstrap.plan(paths, allow_current_owner=True)
        with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="passphrase"):
            bootstrap.init_internal(paths, local_auth_only=True, allow_current_owner=True)
        with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="passphrase"):
            bootstrap.verify(paths, allow_current_owner=True)

    # Exactly 16 UTF-8 bytes passes both plan and verify.
    paths.backup_passphrase_path.write_bytes(b"exact-16-byte-pw")
    paths.backup_passphrase_path.chmod(0o600)
    assert bootstrap.plan(paths, allow_current_owner=True)["backup_archive_ready"] is True
    assert bootstrap.verify(paths, allow_current_owner=True)["status"] == "verified"
    paths.backup_passphrase_path.write_bytes(orig_pass)
    paths.backup_passphrase_path.chmod(0o600)

    # Missing backup secrets directory -> verify fails closed.
    paths.backup_passphrase_path.unlink()
    paths.backup_generation_path.unlink()
    paths.backup_secrets_dir.rmdir()
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="backup secrets"):
        bootstrap.verify(paths, allow_current_owner=True)


def test_additional_policy_guard_branches(tmp_path: Path) -> None:
    rel_paths = bootstrap.BootstrapPaths(authority_dir=Path("relative/secrets"))
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="normalized absolute"):
        bootstrap.plan(rel_paths, allow_current_owner=True)

    paths = make_paths(tmp_path)
    bootstrap.init_internal(paths, allow_current_owner=True)

    # Missing external secrets -> verify fails via _validate_source.
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="inventory"):
        bootstrap.verify(paths, allow_current_owner=True)

    # Non-root read-only check rejects non-root directory owner when allow_current_owner=False.
    if os.geteuid() != 0:
        with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="owner"):
            bootstrap.plan(paths, allow_current_owner=False)

    # Receipt non-object JSON, 0644 mode, and 0-byte receipt fail closed.
    paths.receipt_path.write_text('{"ldap_mode":"disabled"}', encoding="utf-8")
    paths.receipt_path.chmod(0o644)
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="file policy"):
        bootstrap.plan(paths, allow_current_owner=True)

    paths.receipt_path.write_text("[]", encoding="utf-8")
    paths.receipt_path.chmod(0o600)
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="JSON object"):
        bootstrap.plan(paths, allow_current_owner=True)

    paths.receipt_path.write_bytes(b"")
    paths.receipt_path.chmod(0o600)
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="file policy"):
        bootstrap.plan(paths, allow_current_owner=True)
    paths.receipt_path.unlink()

    # Corrupt 32-byte audit key and 0644 mode secret fail closed.
    bad_audit = paths.authority_dir / "audit_context_key"
    bad_audit.write_bytes(b"short")
    bad_audit.chmod(0o600)
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="invalid"):
        bootstrap.init_internal(paths, allow_current_owner=True)

    bad_audit.chmod(0o644)
    with pytest.raises(bootstrap.AuthoritySecretsBootstrapError, match="0600"):
        bootstrap.plan(paths, allow_current_owner=True)


