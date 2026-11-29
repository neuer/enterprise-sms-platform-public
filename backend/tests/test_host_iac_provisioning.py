"""单盘可选存储初始化器与原生声明式宿主 IaC 基线编排器单元测试。"""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy" / "scripts"))
sys.path.insert(0, str(ROOT / "scripts"))

import initialize_standard_single_disk as single_disk  # noqa: E402
import provision_host_baseline as host_baseline  # noqa: E402
import verify_web_transport  # noqa: E402


@dataclass
class FakeStatVfs:
    """可控可用空间的 statvfs 替身。"""

    f_bavail: int
    f_frsize: int = 4096


def fake_vfs_gib(gib: int) -> FakeStatVfs:
    block_size = 4096
    blocks = (gib * single_disk.GIB) // block_size
    return FakeStatVfs(f_bavail=blocks, f_frsize=block_size)


@dataclass
class RecordingRunner:
    """记录外部守护进程预检调用并按配置返回退出码。"""

    nft_rc: int = 0
    nginx_rc: int = 0
    calls: list[tuple[str, ...]] = field(default_factory=list)

    def run(
        self, argv: Sequence[str], *, timeout_seconds: int = 30,
    ) -> host_baseline.CommandResult:
        _ = timeout_seconds
        cmd = tuple(argv)
        self.calls.append(cmd)
        if cmd[0] == host_baseline.NFT_BINARY:
            assert cmd[1:3] == ("-c", "-f")
            assert Path(cmd[3]).is_file()
            return host_baseline.CommandResult(self.nft_rc)
        if cmd[0] == host_baseline.NGINX_BINARY:
            assert cmd[1:3] == ("-t", "-c")
            assert Path(cmd[3]).is_file()
            return host_baseline.CommandResult(self.nginx_rc)
        return host_baseline.CommandResult(127)


def sample_manifest(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "schema_version": 1,
        "topology_profile": "enterprise-5vmdk",
        "https_origin": "https://sms.example.internal:18443",
        "http_redirect_port": 18081,
        "https_listen_port": 18443,
        "upstream_http": "127.0.0.1:18080",
        "tls_cert_path": "/etc/sms-platform/tls/server.pem",
        "tls_key_path": "/etc/sms-platform/tls/server-key.pem",
        "allowed_vpn_cidrs": ["10.20.0.0/16", "fd10:20::/48"],
        "ssh_port": 22,
    }
    base.update(overrides)
    return base


def write_manifest(path: Path, payload: dict[str, object]) -> Path:
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    path.chmod(0o600)
    return path


def test_single_disk_matches_production_compose_paths_and_uids() -> None:
    compose_text = (
        ROOT / "deploy" / "docker-compose.production-storage.yml"
    ).read_text(encoding="utf-8")
    assert len(single_disk.LEAF_SUBDIRECTORY_SPECS) == 8
    expected_uids = {
        "postgres/pgdata": (70, 70),
        "redis/broker": (999, 1000),
        "redis/auth": (999, 1000),
        "redis/control": (999, 1000),
        "runtime/imports": (10001, 10001),
        "runtime/exports": (10001, 10001),
        "runtime/raw-spill": (10001, 10001),
        "runtime/backups": (0, 0),
    }
    for spec in single_disk.LEAF_SUBDIRECTORY_SPECS:
        assert (spec.uid, spec.gid) == expected_uids[spec.relative_path]
        assert spec.mode == 0o700
        if spec.compose_volume is not None:
            full_path = f"/var/lib/sms-platform/{spec.relative_path}"
            assert full_path in compose_text


def test_single_disk_anti_downgrade_fence_and_risk_flag(tmp_path: Path) -> None:
    etc_dir = tmp_path / "etc-sms"
    storage_root = tmp_path / "var-lib-sms"
    etc_dir.mkdir(mode=0o755)

    init = single_disk.SingleDiskStorageInitializer(
        storage_root=storage_root,
        etc_dir=etc_dir,
        min_free_gib=1,
        allow_current_owner=True,
        statvfs_fn=lambda _: fake_vfs_gib(120),
    )

    # Apply without --accept-single-filesystem-risk fails closed immediately.
    with pytest.raises(
        single_disk.SingleDiskStorageError,
        match="single_filesystem_risk_not_accepted",
    ):
        init.apply(accept_single_filesystem_risk=False)

    # Presence of either production marker blocks plan/apply/verify/status.
    for marker_name in (
        "production-storage-state.json",
        "production-host-assets.json",
    ):
        marker = etc_dir / marker_name
        marker.write_text("{}", encoding="utf-8")
        for action_fn in (
            init.plan,
            lambda: init.apply(accept_single_filesystem_risk=True),
            init.verify,
            init.status,
        ):
            with pytest.raises(
                single_disk.SingleDiskStorageError,
                match="production_five_vmdk_host_detected",
            ):
                action_fn()
        marker.unlink()


def test_single_disk_full_lifecycle_cli_and_drift_detection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    etc_dir = tmp_path / "etc-sms"
    storage_root = tmp_path / "storage"
    monkeypatch.setattr(os, "statvfs", lambda _: fake_vfs_gib(100))

    base_args = [
        "--storage-root", str(storage_root),
        "--etc-dir", str(etc_dir),
        "--min-free-gib", "80",
        "--allow-current-owner",
    ]

    # Status before apply is absent (exit 1); plan is ready (exit 0).
    out, err = io.StringIO(), io.StringIO()
    assert single_disk.main([*base_args, "status"], stdout=out, stderr=err) == 1
    assert json.loads(out.getvalue())["status"] == "absent"

    out, err = io.StringIO(), io.StringIO()
    assert single_disk.main(["plan", *base_args], stdout=out, stderr=err) == 0
    plan_doc = json.loads(out.getvalue())
    assert plan_doc["topology_profile"] == "single_disk_standard"
    assert plan_doc["production_five_vmdk_certified"] is False
    assert len(plan_doc["directories"]) == 8

    # CLI apply without risk flag returns exit 1 blocked.
    out, err = io.StringIO(), io.StringIO()
    assert single_disk.main(["apply", *base_args], stdout=out, stderr=err) == 1
    assert json.loads(err.getvalue())["safe_code"] == "single_filesystem_risk_not_accepted"

    # CLI apply with --accept-single-filesystem-risk creates 8 dirs and 0600 state.
    out, err = io.StringIO(), io.StringIO()
    assert (
        single_disk.main(
            ["apply", "--accept-single-filesystem-risk", *base_args],
            stdout=out,
            stderr=err,
        )
        == 0
    )
    state_path = etc_dir / "standard-storage-state.json"
    assert stat.S_IMODE(state_path.lstat().st_mode) == 0o600
    state_json = json.loads(state_path.read_text(encoding="utf-8"))
    assert state_json["topology_profile"] == "single_disk_standard"
    assert state_json["storage_isolation"] == "single_filesystem"
    assert state_json["production_five_vmdk_certified"] is False

    assert stat.S_IMODE(storage_root.lstat().st_mode) == 0o750
    for group_name in ("postgres", "redis", "runtime"):
        assert stat.S_IMODE((storage_root / group_name).lstat().st_mode) == 0o750
    for spec in single_disk.LEAF_SUBDIRECTORY_SPECS:
        leaf = storage_root / spec.relative_path
        assert leaf.is_dir() and not leaf.is_symlink()
        assert stat.S_IMODE(leaf.lstat().st_mode) == 0o700

    # Verify & status both return 0.
    out, err = io.StringIO(), io.StringIO()
    assert single_disk.main(["verify", *base_args], stdout=out, stderr=err) == 0
    out, err = io.StringIO(), io.StringIO()
    assert single_disk.main(["status", *base_args], stdout=out, stderr=err) == 0
    assert json.loads(out.getvalue())["status"] == "initialized"

    # Permission drift on a subdirectory triggers drifted status and verify failure.
    (storage_root / "redis/broker").chmod(0o755)
    out, err = io.StringIO(), io.StringIO()
    assert single_disk.main(["status", *base_args], stdout=out, stderr=err) == 1
    assert json.loads(out.getvalue())["status"] == "drifted"
    (storage_root / "redis/broker").chmod(0o700)

    # Insufficient free space fails closed.
    monkeypatch.setattr(os, "statvfs", lambda _: fake_vfs_gib(20))
    out, err = io.StringIO(), io.StringIO()
    assert single_disk.main(["verify", *base_args], stdout=out, stderr=err) == 1
    assert json.loads(err.getvalue())["safe_code"] == "insufficient_free_space"


def test_single_disk_root_uid_chown_and_symlink_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    etc_dir = tmp_path / "etc-root"
    storage_root = tmp_path / "storage-root"

    # Non-root without allow_current_owner fails closed.
    if os.geteuid() != 0:
        init_nonroot = single_disk.SingleDiskStorageInitializer(
            storage_root=storage_root,
            etc_dir=etc_dir,
            min_free_gib=1,
            allow_current_owner=False,
            statvfs_fn=lambda _: fake_vfs_gib(90),
        )
        with pytest.raises(single_disk.SingleDiskStorageError, match="root_required"):
            init_nonroot.apply(accept_single_filesystem_risk=True)

    # Simulated root execution records exact production UID/GID pairs via fchown_fn.
    real_euid, real_egid = os.geteuid, os.getegid
    chown_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "getegid", lambda: 0)
    init_root = single_disk.SingleDiskStorageInitializer(
        storage_root=storage_root,
        etc_dir=etc_dir,
        min_free_gib=1,
        allow_current_owner=False,
        statvfs_fn=lambda _: fake_vfs_gib(90),
        fchown_fn=lambda _fd, uid, gid: chown_calls.append((uid, gid)),
    )
    init_root.apply(accept_single_filesystem_risk=True)
    monkeypatch.setattr(os, "geteuid", real_euid)
    monkeypatch.setattr(os, "getegid", real_egid)
    assert (70, 70) in chown_calls
    assert (999, 1000) in chown_calls
    assert (10001, 10001) in chown_calls

    # Symlink ancestor rejected.
    sym_target = tmp_path / "real"
    sym_target.mkdir(mode=0o755)
    sym_link = tmp_path / "sym-storage"
    sym_link.symlink_to(sym_target)
    init_sym = single_disk.SingleDiskStorageInitializer(
        storage_root=sym_link / "sms",
        etc_dir=tmp_path / "etc-clean",
        min_free_gib=1,
        allow_current_owner=True,
        statvfs_fn=lambda _: fake_vfs_gib(90),
    )
    with pytest.raises(single_disk.SingleDiskStorageError, match="symlink_forbidden"):
        init_sym.plan()

    # Relative path, invalid min_free_gib, low space on plan/apply, and verify state errors.
    with pytest.raises(single_disk.SingleDiskStorageError, match="invalid_min_free_gib"):
        single_disk.SingleDiskStorageInitializer(
            storage_root=tmp_path / "s", etc_dir=tmp_path / "e", min_free_gib=0,
        ).plan()
    with pytest.raises(single_disk.SingleDiskStorageError, match="invalid_path"):
        single_disk.SingleDiskStorageInitializer(
            storage_root=Path("relative/storage"), etc_dir=tmp_path / "e2",
        ).plan()

    low_space = single_disk.SingleDiskStorageInitializer(
        storage_root=tmp_path / "low-s",
        etc_dir=tmp_path / "low-e",
        min_free_gib=80,
        allow_current_owner=True,
        statvfs_fn=lambda _: fake_vfs_gib(10),
    )
    with pytest.raises(single_disk.SingleDiskStorageError, match="insufficient_free_space"):
        low_space.plan()
    with pytest.raises(single_disk.SingleDiskStorageError, match="insufficient_free_space"):
        low_space.apply(accept_single_filesystem_risk=True)
    with pytest.raises(single_disk.SingleDiskStorageError, match="state_missing"):
        low_space.verify()

    check_etc = tmp_path / "state-err-etc"
    check_storage = tmp_path / "state-err-storage"
    checker = single_disk.SingleDiskStorageInitializer(
        storage_root=check_storage,
        etc_dir=check_etc,
        min_free_gib=1,
        allow_current_owner=True,
        statvfs_fn=lambda _: fake_vfs_gib(90),
    )
    checker.apply(accept_single_filesystem_risk=True)
    (check_storage / "runtime/backups").rmdir()
    with pytest.raises(
        single_disk.SingleDiskStorageError, match="directory_missing_or_invalid",
    ):
        checker.verify()

    checker.state_path.write_text('{"schema_version":99}', encoding="utf-8")
    checker.state_path.chmod(0o600)
    with pytest.raises(single_disk.SingleDiskStorageError, match="state_contract_invalid"):
        checker.verify()
    checker.state_path.write_text("{bad", encoding="utf-8")
    checker.state_path.chmod(0o600)
    with pytest.raises(single_disk.SingleDiskStorageError, match="state_json_invalid"):
        checker.verify()
    checker.state_path.chmod(0o644)
    with pytest.raises(single_disk.SingleDiskStorageError, match="state_metadata_invalid"):
        checker.verify()


@pytest.mark.parametrize(
    ("overrides", "expected_code"),
    [
        ({"allowed_vpn_cidrs": ["0.0.0.0/0"]}, "wildcard_cidr_rejected"),
        ({"allowed_vpn_cidrs": ["::/0"]}, "wildcard_cidr_rejected"),
        (
            {"allowed_vpn_cidrs": [".".join(("93", "184", "216", "0")) + "/24"]},
            "non_private_cidr_rejected",
        ),
        ({"allowed_vpn_cidrs": ["127.0.0.0/8"]}, "non_private_cidr_rejected"),
        (
            {"allowed_vpn_cidrs": [".".join(("224", "0", "0", "0")) + "/4"]},
            "non_private_cidr_rejected",
        ),
        ({"allowed_vpn_cidrs": ["10.20.0.0/16", "10.20.0.0/16"]}, "duplicate_cidr_rejected"),
        ({"https_origin": "https://sms.example.internal:18443;rm"}, "manifest_injection_rejected"),
        ({"tls_cert_path": "/etc/sms/cert.pem\ninjected"}, "manifest_injection_rejected"),
        ({"tls_key_path": "/etc/sms/${bad}.pem"}, "manifest_injection_rejected"),
        ({"upstream_http": "127.0.0.1:18080\"bad"}, "manifest_injection_rejected"),
        ({"topology_profile": "invalid-profile"}, "manifest_topology_invalid"),
        ({"http_redirect_port": 8080}, "manifest_port_reserved"),
        ({"http_redirect_port": 18443}, "manifest_ports_collide"),
        ({"https_origin": "http://sms.example.internal:18443"}, "manifest_https_origin_invalid"),
        ({"https_origin": "https://sms.example.internal:9443"}, "manifest_origin_port_mismatch"),
        ({"upstream_http": "0.0.0.0:18080"}, "manifest_upstream_ip_unsafe"),
        ({"tls_key_path": "/etc/sms-platform/tls/../leak.pem"}, "manifest_tls_path_invalid"),
        (
            {"tls_key_path": "/etc/sms-platform/tls/server.pem"},
            "manifest_tls_paths_identical",
        ),
        ({"schema_version": 2}, "manifest_schema_version_invalid"),
        ({"extra_unknown": 1}, "manifest_keys_invalid"),
        ({"ssh_port": True}, "manifest_port_invalid"),
        ({"https_origin": 123}, "manifest_field_type_invalid"),
        ({"https_origin": "https://0.0.0.0:18443"}, "manifest_origin_host_unsafe"),
        ({"https_origin": "https://-bad-host-:18443"}, "manifest_origin_host_invalid"),
        ({"upstream_http": "missing-port"}, "manifest_upstream_invalid"),
        ({"upstream_http": "127.0.0.1:22"}, "manifest_upstream_port_invalid"),
        ({"upstream_http": "not-an-ip:18080"}, "manifest_upstream_ip_invalid"),
        ({"allowed_vpn_cidrs": []}, "manifest_vpn_cidrs_invalid"),
        ({"allowed_vpn_cidrs": ["10.20.0.1/16"]}, "manifest_cidr_invalid"),
    ],
)
def test_host_baseline_manifest_rejects_public_cidrs_and_injections(
    overrides: dict[str, object],
    expected_code: str,
) -> None:
    raw = json.dumps(sample_manifest(**overrides)).encode("utf-8")
    with pytest.raises(host_baseline.HostBaselineError) as exc_info:
        host_baseline.parse_manifest(raw)
    assert exc_info.value.code == expected_code


def test_host_baseline_duplicate_json_keys_rejected(tmp_path: Path) -> None:
    base = json.dumps(sample_manifest())
    duplicated = base[:-1] + ',"ssh_port":2222}'
    with pytest.raises(host_baseline.HostBaselineError, match="manifest_duplicate_key"):
        host_baseline.parse_manifest(duplicated.encode("utf-8"))
    with pytest.raises(host_baseline.HostBaselineError, match="manifest_size_invalid"):
        host_baseline.parse_manifest(b"")
    with pytest.raises(host_baseline.HostBaselineError, match="manifest_not_object"):
        host_baseline.parse_manifest(b"[]")

    # Missing manifest, missing template, non-root apply, and state/manifest drift branches.
    prov_missing = host_baseline.HostBaselineProvisioner(
        manifest_path=tmp_path / "missing.json",
        etc_dir=tmp_path / "etc-m",
        allow_current_owner=True,
    )
    with pytest.raises(host_baseline.HostBaselineError, match="manifest_missing"):
        prov_missing.plan()
    with pytest.raises(host_baseline.HostBaselineError, match="state_missing_or_invalid"):
        prov_missing.verify()

    valid_m = write_manifest(tmp_path / "etc-m" / "ok.json", sample_manifest())
    if os.geteuid() != 0:
        prov_nonroot = host_baseline.HostBaselineProvisioner(
            manifest_path=valid_m,
            etc_dir=tmp_path / "etc-m",
            allow_current_owner=False,
        )
        with pytest.raises(host_baseline.HostBaselineError, match="root_required"):
            prov_nonroot.apply(skip_daemon_syntax_check=True)

    prov_bad_tmpl = host_baseline.HostBaselineProvisioner(
        manifest_path=valid_m,
        etc_dir=tmp_path / "etc-m",
        template_dir=tmp_path / "no-templates",
        allow_current_owner=True,
    )
    with pytest.raises(host_baseline.HostBaselineError, match="template_missing"):
        prov_bad_tmpl.plan()

    prov_ok = host_baseline.HostBaselineProvisioner(
        manifest_path=valid_m,
        etc_dir=tmp_path / "etc-m",
        nft_target=tmp_path / "out" / "a.nft",
        nginx_target=tmp_path / "out" / "b.conf",
        allow_current_owner=True,
    )
    prov_ok.apply(skip_daemon_syntax_check=True)
    write_manifest(valid_m, sample_manifest(ssh_port=2222))
    with pytest.raises(host_baseline.HostBaselineError, match="manifest_state_drift"):
        prov_ok.verify()
    (tmp_path / "out" / "b.conf").chmod(0o600)
    with pytest.raises(host_baseline.HostBaselineError, match="target_metadata_drift"):
        prov_ok.verify()
    prov_ok.state_path.write_text('{"schema_version":9}', encoding="utf-8")
    prov_ok.state_path.chmod(0o600)
    with pytest.raises(host_baseline.HostBaselineError, match="state_contract_invalid"):
        prov_ok.verify()
    prov_ok.state_path.write_text("{bad", encoding="utf-8")
    prov_ok.state_path.chmod(0o600)
    with pytest.raises(host_baseline.HostBaselineError, match="state_json_invalid"):
        prov_ok.verify()


def test_host_baseline_example_manifest_and_rendered_templates_contract() -> None:
    example_bytes = (
        ROOT / "deploy" / "host-baseline" / "host-baseline-manifest.example.json"
    ).read_bytes()
    manifest = host_baseline.parse_manifest(example_bytes)
    provisioner = host_baseline.HostBaselineProvisioner()
    nft_bytes, nginx_bytes = provisioner.render_configs(manifest)
    nft_text = nft_bytes.decode("utf-8")
    nginx_text = nginx_bytes.decode("utf-8")

    assert "80, 443, 8080, 8443, 8000, 9028" in nft_text
    assert "chain DOCKER-USER" in nft_text
    assert "ip saddr 10.20.0.0/16 tcp dport { 22, 18081, 18443 } accept" in nft_text

    assert "return 308 https://sms.example.internal:18443$request_uri;" in nginx_text
    assert "ssl_protocols TLSv1.2 TLSv1.3;" in nginx_text
    assert 'Strict-Transport-Security "max-age=31536000; includeSubDomains" always;' in nginx_text
    assert "proxy_set_header X-Real-IP $remote_addr;" in nginx_text
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in nginx_text
    assert "proxy_set_header X-Forwarded-Proto https;" in nginx_text
    assert "proxy_pass http://127.0.0.1:18080;" in nginx_text
    assert "Content-Security-Policy" not in nginx_text

    # Verify redirect target satisfies scripts/verify_web_transport.py contract.
    verify_web_transport.validate_redirect(
        status=308,
        location="https://sms.example.internal:18443/login",
        http_base="http://sms.example.internal:18081",
        https_base="https://sms.example.internal:18443",
    )


def test_host_baseline_daemon_failure_blocks_disk_write_and_full_lifecycle(
    tmp_path: Path,
) -> None:
    etc_dir = tmp_path / "etc-sms"
    nft_target = tmp_path / "nft" / "sms-platform.nft"
    nginx_target = tmp_path / "nginx" / "sms-platform-tls.conf"
    manifest_path = write_manifest(etc_dir / "manifest.json", sample_manifest())

    base_flags = [
        "--manifest", str(manifest_path),
        "--etc-dir", str(etc_dir),
        "--nft-target", str(nft_target),
        "--nginx-target", str(nginx_target),
        "--allow-current-owner",
    ]

    # Status before apply is absent.
    out, err = io.StringIO(), io.StringIO()
    assert host_baseline.main(["status", *base_flags], stdout=out, stderr=err) == 1
    assert json.loads(out.getvalue())["status"] == "absent"

    # Plan succeeds without writing target files or state.
    out, err = io.StringIO(), io.StringIO()
    assert host_baseline.main(["plan", *base_flags], stdout=out, stderr=err) == 0
    assert not nft_target.exists()
    assert not nginx_target.exists()
    assert not (etc_dir / "host-baseline-state.json").exists()

    # nft -c failure aborts before touching target files or state.
    nft_fail_runner = RecordingRunner(nft_rc=1)
    out, err = io.StringIO(), io.StringIO()
    assert (
        host_baseline.main(
            ["apply", *base_flags], stdout=out, stderr=err, runner=nft_fail_runner,
        )
        == 1
    )
    assert json.loads(err.getvalue())["safe_code"] == "nft_syntax_check_failed"
    assert not nft_target.exists()
    assert not nginx_target.exists()
    assert not (etc_dir / "host-baseline-state.json").exists()

    # nginx -t failure also aborts before touching target files or state.
    nginx_fail_runner = RecordingRunner(nft_rc=0, nginx_rc=1)
    out, err = io.StringIO(), io.StringIO()
    assert (
        host_baseline.main(
            ["apply", *base_flags], stdout=out, stderr=err, runner=nginx_fail_runner,
        )
        == 1
    )
    assert json.loads(err.getvalue())["safe_code"] == "nginx_syntax_check_failed"
    assert not nft_target.exists()
    assert not nginx_target.exists()

    # Passing both syntax checks writes targets and 0600 state with exact SHA-256.
    ok_runner = RecordingRunner(nft_rc=0, nginx_rc=0)
    out, err = io.StringIO(), io.StringIO()
    assert (
        host_baseline.main(
            ["apply", *base_flags], stdout=out, stderr=err, runner=ok_runner,
        )
        == 0
    )
    assert len(ok_runner.calls) == 2
    assert nft_target.is_file() and stat.S_IMODE(nft_target.lstat().st_mode) == 0o600
    assert nginx_target.is_file() and stat.S_IMODE(nginx_target.lstat().st_mode) == 0o644

    state_file = etc_dir / "host-baseline-state.json"
    assert stat.S_IMODE(state_file.lstat().st_mode) == 0o600
    state_doc = json.loads(state_file.read_text(encoding="utf-8"))
    assert state_doc["daemon_syntax_checked"] is True
    assert (
        state_doc["files"]["nftables"]["sha256"]
        == hashlib.sha256(nft_target.read_bytes()).hexdigest()
    )
    assert (
        state_doc["files"]["nginx_tls"]["sha256"]
        == hashlib.sha256(nginx_target.read_bytes()).hexdigest()
    )

    # Verify & status return 0.
    out, err = io.StringIO(), io.StringIO()
    assert host_baseline.main(["verify", *base_flags], stdout=out, stderr=err) == 0
    out, err = io.StringIO(), io.StringIO()
    assert host_baseline.main(["status", *base_flags], stdout=out, stderr=err) == 0
    assert json.loads(out.getvalue())["status"] == "verified"

    # Tampering with rendered target file causes SHA-256 drift detection.
    nginx_target.write_bytes(nginx_target.read_bytes() + b"\n# drift\n")
    out, err = io.StringIO(), io.StringIO()
    assert host_baseline.main(["status", *base_flags], stdout=out, stderr=err) == 1
    drift_doc = json.loads(out.getvalue())
    assert drift_doc["status"] == "drifted"
    assert drift_doc["reason"] == "target_sha256_drift"


def test_host_baseline_topology_fences_shell_wrapper_and_subprocess_runner(
    tmp_path: Path,
) -> None:
    etc_dir = tmp_path / "etc-fence"
    etc_dir.mkdir(mode=0o755)
    (etc_dir / "production-storage-state.json").write_text("{}", encoding="utf-8")
    manifest_single = write_manifest(
        etc_dir / "single.json",
        sample_manifest(topology_profile="single-disk-standard"),
    )
    prov = host_baseline.HostBaselineProvisioner(
        manifest_path=manifest_single,
        etc_dir=etc_dir,
        allow_current_owner=True,
    )
    with pytest.raises(
        host_baseline.HostBaselineError,
        match="topology_conflict_production_five_vmdk",
    ):
        prov.plan()

    (etc_dir / "production-storage-state.json").unlink()
    (etc_dir / "standard-storage-state.json").write_text("{}", encoding="utf-8")
    manifest_5vmdk = write_manifest(
        etc_dir / "five.json",
        sample_manifest(topology_profile="enterprise-5vmdk"),
    )
    prov_5 = host_baseline.HostBaselineProvisioner(
        manifest_path=manifest_5vmdk,
        etc_dir=etc_dir,
        allow_current_owner=True,
    )
    with pytest.raises(
        host_baseline.HostBaselineError,
        match="topology_conflict_single_disk_state",
    ):
        prov_5.plan()

    # Lock contention fails closed.
    (etc_dir / "standard-storage-state.json").unlink()
    lock_file = etc_dir / host_baseline.LOCK_FILE_NAME
    lock_fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(host_baseline.HostBaselineError, match="lock_already_held"):
            prov_5.apply(skip_daemon_syntax_check=True)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    # SubprocessRunner rejects relative binaries and handles missing binaries cleanly.
    sub_runner = host_baseline.SubprocessRunner()
    assert sub_runner.run(["relative-bin"]).returncode == 126
    assert sub_runner.run(["/nonexistent/sms-missing-binary"]).returncode == 127
    assert sub_runner.run([sys.executable, "-c", "raise SystemExit(0)"]).returncode == 0

    # Thin shell wrapper deploy/provision-host.sh executes --skip-daemon-syntax-check cleanly.
    wrapper = ROOT / "deploy" / "provision-host.sh"
    assert os.access(wrapper, os.X_OK)
    nft_out = tmp_path / "wrap-nft.conf"
    nginx_out = tmp_path / "wrap-nginx.conf"
    completed = subprocess.run(
        [
            "bash",
            str(wrapper),
            "apply",
            "--skip-daemon-syntax-check",
            "--manifest", str(manifest_5vmdk),
            "--etc-dir", str(etc_dir),
            "--nft-target", str(nft_out),
            "--nginx-target", str(nginx_out),
            "--allow-current-owner",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert completed.returncode == 0
    assert json.loads(completed.stdout)["daemon_syntax_checked"] is False
