"""原生声明式宿主 IaC 基线编排器单元测试。"""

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

import provision_host_baseline as host_baseline  # noqa: E402
import verify_web_transport  # noqa: E402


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
        ({"upstream_http": "127.0.0.1:8080"}, "manifest_upstream_port_invalid"),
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

    assert "table inet sms_platform_host {\n}\nflush table inet sms_platform_host" in nft_text
    assert nft_text.index("flush table inet sms_platform_host") < nft_text.index("chain input {")
    assert "80, 443, 8080, 8443, 8000, 9028" in nft_text
    assert "flush chain ip filter DOCKER-USER" in nft_text
    assert "flush chain ip6 filter DOCKER-USER" in nft_text
    assert "chain DOCKER-USER" in nft_text
    vpn_rule = "ip saddr 10.20.0.0/16 tcp dport { 22, 18081, 18443 } accept"
    assert vpn_rule in nft_text
    assert nft_text.index(vpn_rule) < nft_text.index("80, 443, 8080, 8443, 8000, 9028")

    # Standard 80/443 ports are reachable by VPN before blocked-port drop!
    std_manifest = host_baseline.parse_manifest(
        json.dumps(
            sample_manifest(
                http_redirect_port=80,
                https_listen_port=443,
                https_origin="https://sms.example.internal",
            )
        ).encode("utf-8")
    )
    std_nft = provisioner.render_configs(std_manifest)[0].decode("utf-8")
    assert std_nft.index("tcp dport { 22, 80, 443 } accept") < std_nft.index(
        "tcp dport { 80, 443, 8080, 8443, 8000, 9028, 18080 } drop"
    )

    assert "log_format sms_host_pii_safe '$remote_addr [$time_local] $uri $status" in nginx_text
    assert "access_log /var/log/nginx/access.log sms_host_pii_safe;" in nginx_text
    assert "ssl_ciphers ECDHE-" in nginx_text
    assert "client_max_body_size 1m;" in nginx_text
    assert "/api/v1/web/messages/import" not in nginx_text
    assert "client_max_body_size 1m;" in nginx_text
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

    # Single-disk storage state initialized via initialize_production_storage --topology-profile
    # single-disk-standard is accepted by single-disk-standard and rejected by enterprise-5vmdk!
    (etc_dir / "production-storage-state.json").write_text(
        '{"topology_profile": "single-disk-standard"}', encoding="utf-8"
    )
    assert prov.plan()["topology_profile"] == "single-disk-standard"
    for bad_state in ("{broken", "[]", '{"topology_profile": "bogus"}'):
        (etc_dir / "production-storage-state.json").write_text(bad_state, encoding="utf-8")
        with pytest.raises(host_baseline.HostBaselineError, match="storage_state_invalid"):
            prov.plan()

    # platform.env proxy trust-chain check enforces SMS_EXTERNAL_TLS_MODE=1 & trusted CIDRs.
    (etc_dir / "production-storage-state.json").write_text(
        '{"topology_profile": "single-disk-standard"}', encoding="utf-8"
    )
    env_file = etc_dir / "platform.env"
    env_file.write_text("SMS_EXTERNAL_TLS_MODE=0\n", encoding="utf-8")
    with pytest.raises(host_baseline.HostBaselineError, match="platform_env_tls_mode_mismatch"):
        prov.plan()
    env_file.write_text(
        "SMS_EXTERNAL_TLS_MODE=1\nSMS_TRUSTED_PROXY_CIDRS=127.0.0.1/32\n", encoding="utf-8"
    )
    with pytest.raises(host_baseline.HostBaselineError, match="platform_env_trusted_proxy_missing"):
        prov.plan()
    env_file.write_text(
        "SMS_EXTERNAL_TLS_MODE=1\nSMS_TRUSTED_PROXY_CIDRS=not-a-cidr\n", encoding="utf-8"
    )
    with pytest.raises(host_baseline.HostBaselineError, match="platform_env_trusted_proxy_invalid"):
        prov.plan()
    env_file.write_text(
        "SMS_EXTERNAL_TLS_MODE=1\nSMS_TRUSTED_PROXY_CIDRS=127.0.0.1/32,172.31.250.1/32\n",
        encoding="utf-8",
    )
    assert prov.plan()["status"] == "ready"
    env_file.unlink()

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
