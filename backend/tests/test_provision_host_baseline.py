"""宿主机基线可信代理校验对齐与 .env 行内注释解析单元测试。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy" / "scripts"))

import provision_host_baseline as host_baseline  # noqa: E402


def _make_manifest(upstream_http: str = "127.0.0.1:18080") -> dict[str, object]:
    return {
        "schema_version": 1,
        "topology_profile": "enterprise-5vmdk",
        "https_origin": "https://sms.example.internal:18443",
        "http_redirect_port": 18081,
        "https_listen_port": 18443,
        "upstream_http": upstream_http,
        "tls_cert_path": "/etc/sms-platform/tls/server.pem",
        "tls_key_path": "/etc/sms-platform/tls/server-key.pem",
        "allowed_vpn_cidrs": ["10.20.0.0/16"],
        "ssh_port": 22,
    }


def test_single_docker_gateway_cidr_passes_plan_apply_verify_with_inline_comments(
    tmp_path: Path,
) -> None:
    etc_dir = tmp_path / "etc-sms"
    etc_dir.mkdir(mode=0o755)
    manifest_path = etc_dir / "manifest.json"
    # 即使 upstream_http 为宿主机私网监听地址且不含 127.0.0.1/32，仅配置 172.31.250.1/32 也必须通过
    manifest_path.write_text(
        json.dumps(_make_manifest(upstream_http="10.10.1.5:18080"), sort_keys=True),
        encoding="utf-8",
    )
    manifest_path.chmod(0o600)

    env_file = etc_dir / "platform.env"
    env_file.write_text(
        "# Host platform env\n"
        "SMS_EXTERNAL_TLS_MODE=1 # external nginx tls terminator\n"
        "SMS_TRUSTED_PROXY_CIDRS=172.31.250.1/32   # fixed docker ingress gateway\n"
        'OTHER_QUOTED="value # keep hash inside quotes" # trailing comment\n',
        encoding="utf-8",
    )
    env_file.chmod(0o600)

    provisioner = host_baseline.HostBaselineProvisioner(
        manifest_path=manifest_path,
        etc_dir=etc_dir,
        nft_target=tmp_path / "out" / "sms.nft",
        nginx_target=tmp_path / "out" / "sms-tls.conf",
        allow_current_owner=True,
    )
    assert provisioner.plan()["status"] == "ready"
    assert provisioner.apply(skip_daemon_syntax_check=True)["status"] == "applied"
    assert provisioner.verify()["status"] == "verified"

    # 引号包裹的 CIDR 与 IPv6 /128 同样通过
    env_file.write_text(
        "SMS_EXTERNAL_TLS_MODE='1'\n"
        'SMS_TRUSTED_PROXY_CIDRS="172.31.250.1/32,fd00::1/128" # exact hosts\n',
        encoding="utf-8",
    )
    assert provisioner.verify()["status"] == "verified"


@pytest.mark.parametrize(
    ("cidrs_line", "expected_code"),
    [
        ("SMS_TRUSTED_PROXY_CIDRS= # comment only", "platform_env_trusted_proxy_missing"),
        ("SMS_TRUSTED_PROXY_CIDRS=127.0.0.1/32", "platform_env_trusted_proxy_missing"),
        ("SMS_TRUSTED_PROXY_CIDRS=0.0.0.0/0", "platform_env_trusted_proxy_invalid"),
        ("SMS_TRUSTED_PROXY_CIDRS=::/0", "platform_env_trusted_proxy_invalid"),
        ("SMS_TRUSTED_PROXY_CIDRS=0.0.0.0/32", "platform_env_trusted_proxy_invalid"),
        ("SMS_TRUSTED_PROXY_CIDRS=172.31.250.0/24", "platform_env_trusted_proxy_invalid"),
        ("SMS_TRUSTED_PROXY_CIDRS=172.31.250.1/24", "platform_env_trusted_proxy_invalid"),
        (
            "SMS_TRUSTED_PROXY_CIDRS=172.31.250.1/32,fd00::/64",
            "platform_env_trusted_proxy_invalid",
        ),
        (
            "SMS_TRUSTED_PROXY_CIDRS=172.31.250.1/32,fd00::1/64",
            "platform_env_trusted_proxy_invalid",
        ),
    ],
)
def test_platform_env_rejects_broad_non_strict_or_missing_gateway_cidrs(
    tmp_path: Path,
    cidrs_line: str,
    expected_code: str,
) -> None:
    etc_dir = tmp_path / "etc-reject"
    etc_dir.mkdir(mode=0o755)
    manifest_path = etc_dir / "manifest.json"
    manifest_path.write_text(json.dumps(_make_manifest(), sort_keys=True), encoding="utf-8")
    manifest_path.chmod(0o600)
    (etc_dir / "platform.env").write_text(
        f"SMS_EXTERNAL_TLS_MODE=1\n{cidrs_line}\n",
        encoding="utf-8",
    )

    provisioner = host_baseline.HostBaselineProvisioner(
        manifest_path=manifest_path,
        etc_dir=etc_dir,
        allow_current_owner=True,
    )
    with pytest.raises(host_baseline.HostBaselineError) as exc_info:
        provisioner.plan()
    assert exc_info.value.code == expected_code
