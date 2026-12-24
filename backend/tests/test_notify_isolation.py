"""新增数据库角色、密钥与通道执行环境的失败关闭反例。"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from app.settings import Settings, reject_unknown_runtime_environment

ROOT = Path(__file__).resolve().parents[2]
OWNERS = {"sms_channel_definer", "sms_channel_auth_verifier", "sms_notify_writer"}


def test_empty_and_existing_roles() -> None:
    """空库与补建入口必须拥有同一组角色。"""
    for script in ("deploy/initdb/01-create-app-role.sh", "deploy/provision-db-roles.sh"):
        sql = (ROOT / script).read_text()
        assert all(f"'{name}'" in sql for name in OWNERS | {"sms_channel"})
        assert "NOBYPASSRLS" in sql
    provision = (ROOT / "deploy/provision-db-roles.sh").read_text()
    assert "/run/secrets/db_channel_password" in provision
    assert "ALTER ROLE sms_channel LOGIN" in provision
    assert "rolsuper" in provision and "pg_auth_members" in provision


def test_new_mock_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CHANNEL_MOCK", raising=False)
    with pytest.raises(ValueError, match="CHANNEL_MOCK"):
        Settings(environment="development", debug=True, auth_mock=True, vendor_mock=True)
    with pytest.raises(ValueError, match="CHANNEL_MOCK"):
        Settings(
            environment="test", debug=True, auth_mock=True, vendor_mock=True, channel_mock=False
        )
    with pytest.raises(ValueError, match="production"):
        Settings(
            environment="production",
            debug=False,
            auth_mock=False,
            vendor_mock=False,
            channel_mock=True,
            trusted_hosts="sms.example.test",
        )
    for key in ("DB_CHANNEL_PASSWORD", "CHANNEL_ENDPOINT_PRIVATE_KEY", "CHANNEL_MOKC"):
        with pytest.raises(RuntimeError, match=key):
            reject_unknown_runtime_environment({key: "not-a-credential"})


def test_component_isolation(tmp_path: Path) -> None:
    """身份、DSN 与控制域必须一起受组件限权。"""
    path = tmp_path / "secret"
    path.write_text("synthetic-only\n")
    broker, ctrl = tmp_path / "broker", tmp_path / "ctrl"
    broker.write_text("mock-broker")
    ctrl.write_text("mock-control")
    settings = Settings(
        sms_component="channel",
        environment="test",
        debug=True,
        auth_mock=True,
        vendor_mock=True,
        channel_mock=True,
        db_runtime_role="channel",
        redis_broker_role="channel",
        db_channel_password_file=path,
        redis_broker_password_file=broker,
        redis_control_password_file=ctrl,
    )
    assert settings.database_url.username == "sms_channel"
    assert settings.database_url.password == "synthetic-only"
    assert "sms_broker_channel:" in settings.redis_broker_url
    assert "channel_ctrl:" in settings.redis_control_url
    with pytest.raises(RuntimeError, match="channel"):
        settings.database_url_for("auth")
    with pytest.raises(RuntimeError, match="channel"):
        _ = settings.redis_auth_url
    with pytest.raises(RuntimeError, match="channel"):
        _ = settings.database_owner_url
    with pytest.raises(RuntimeError, match="channel"):
        settings.credential("data_aes_key")
    with pytest.raises(ValueError, match="channel"):
        Settings(sms_component="channel", db_runtime_role="accept")
    with pytest.raises(ValueError, match="channel"):
        Settings(sms_component="api", db_runtime_role="channel")
    with pytest.raises(RuntimeError, match="channel"):
        Settings().database_url_for("channel")


def test_runtime_mount_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    """同名伪装、源替换、明文环境与能力漂移都必须被预检拒绝。"""
    monkeypatch.syspath_prepend(str(ROOT / "deploy/scripts"))
    from channel_boundary import validate

    config = yaml.safe_load((ROOT / "deploy/docker-compose.yml").read_text())
    validate(config)
    channel = config["services"]["worker-channel"]
    assert channel["mem_limit"] == "768m" and channel["pids_limit"] == 256
    assert channel["read_only"] and channel["cap_drop"] == ["ALL"]
    assert channel["security_opt"] == ["no-new-privileges:true"]
    for component, forbidden in [
        ("api", "channel_endpoint_private_key"),
        ("api", "redis_broker_channel_client_password"),
        ("worker-channel", "data_aes_key"),
        ("worker-channel", "data_hmac_key"),
        ("worker-channel", "vendor_secret_key"),
        ("worker-channel", "db_owner_password"),
        ("worker-channel", "redis_auth_client_password"),
        ("worker-channel", "jwt_secret"),
        ("worker-channel", "redis_control_channel_loader_password"),
        ("outbox-dispatcher", "channel_wecom_credentials"),
        ("worker-callback", "channel_endpoint_private_key"),
    ]:
        altered = copy.deepcopy(config)
        altered["services"][component]["secrets"].append({"source": forbidden, "target": "renamed"})
        with pytest.raises(ValueError):
            validate(altered)
    for key, value in [
        ("cap_add", ["SYS_ADMIN"]),
        ("volumes", ["/var/run/docker.sock:/var/run/docker.sock"]),
        ("read_only", False),
        ("privileged", True),
        ("pids_limit", -1),
        ("mem_limit", "2g"),
    ]:
        altered = copy.deepcopy(config)
        altered["services"]["worker-channel"][key] = value
        with pytest.raises(ValueError):
            validate(altered)
    for key in ("DB_CHANNEL_PASSWORD", "CHANNEL_WECOM_CREDENTIALS"):
        altered = copy.deepcopy(config)
        altered["services"]["worker-channel"]["environment"][key] = "sentinel"
        with pytest.raises(ValueError):
            validate(altered)
    aliased = copy.deepcopy(config)
    aliased["secrets"]["channel_endpoint_public_key"]["file"] = config["secrets"][
        "channel_endpoint_private_key"
    ]["file"]
    with pytest.raises(ValueError):
        validate(aliased)


@pytest.mark.parametrize("owned", [True, False])
def test_migration_cleanup_requires_container_id_and_random_label(
    monkeypatch: pytest.MonkeyPatch, owned: bool
) -> None:
    import subprocess

    from scripts_support import check_migration

    calls: list[list[str]] = []
    expected = "c" * 32
    cid = "a" * 64

    def docker(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(
            args, 0, cid + " " + (expected if owned else "foreign"), ""
        )

    monkeypatch.setattr(check_migration, "run", docker)
    if owned:
        check_migration.remove_owned("temporary", expected)
        assert calls[-1] == ["docker", "rm", "-fv", cid]
    else:
        with pytest.raises(RuntimeError, match="ownership"):
            check_migration.remove_owned("temporary", expected)
        assert len(calls) == 1 and calls[0][1] == "inspect"


def test_first_boot_waits_for_final_postgres_tcp_listener() -> None:
    """初始化临时库只开放 Unix socket，角色配置和回归都要等待最终 TCP 监听。"""
    services = yaml.safe_load((ROOT / "deploy/docker-compose.yml").read_text())["services"]
    assert services["db-role-provision"]["depends_on"]["postgres"]["condition"] == "service_healthy"
    probe = services["postgres"]["healthcheck"]["test"]
    assert probe[0] == "CMD-SHELL" and "pg_isready -h 127.0.0.1 " in probe[1]
    recovery = (ROOT / "scripts/verify_vendor_postgres_recovery.sh").read_text()
    assert 'docker exec "$container" pg_isready -h 127.0.0.1 ' in recovery
