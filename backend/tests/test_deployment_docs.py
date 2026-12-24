from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"

CORE_DEPLOYMENT_DOCS = (
    "README.md",
    "MAINTENANCE.md",
    "HANDOVER.md",
    "SECURITY.md",
    "deploy/README.md",
    "deploy/secrets.md",
    "deploy/database-roles.md",
    "deploy/redis-ha.md",
    "deploy/backup-restore.md",
    "deploy/failover.md",
    "deploy/storage.md",
)

RETIRED_DANGEROUS_ENTRYPOINTS = (
    "/messages/uat-send",
    "api_key_legacy_hmac_pepper",
    "sync_standby.py",
    "scripts/test_update.sh",
    "BOOTSTRAP_ADMIN_USERS",
)

_DB_ROLES = ("owner", "auth", "accept", "send", "callback", "export", "scheduler", "metrics")
_BROKER_ROLES = ("realtime", "report", "bulk", "callback", "beat", "dispatcher", "channel")
_AUDIT_SYSTEM_SCOPES = ("api", "realtime", "bulk")
REDIS_SECRET_NAMES = {
    "redis_broker_password",
    "redis_auth_password",
    "redis_control_password",
    "redis_tls_server_key",
}
PRODUCTION_SECRETS = (
    {
        "vendor_secret_name",
        "vendor_secret_key",
        "data_aes_key",
        "data_hmac_key",
        "api_key_pepper_key",
        "audit_context_key",
        "alert_credential_public_key",
        "alert_credential_private_key",
        "jwt_secret",
        "ldap_bind_password",
        "metrics_scrape_token",
    }
    | {f"audit_system_{scope}_context_key" for scope in _AUDIT_SYSTEM_SCOPES}
    | {f"db_{role}_password" for role in _DB_ROLES}
    | REDIS_SECRET_NAMES
)
NOTIFICATION_SECRETS = {
    "db_channel_password", "host_intent_verify_pubkeys", "api_host_ingress_private_key",
    "channel_endpoint_public_key", "channel_endpoint_private_key",
    "notify_credential_pepper", "notify_plan_binding_key", "notify_cursor_key",
    "channel_wecom_credentials", "channel_smtp_credentials",
}
CONTROL_DERIVED_SECRETS = {
    "redis_control_channel_ctrl_password", "redis_control_channel_loader_password",
}
COMPOSE_DIRECT_REDIS_SECRETS = {"redis_tls_server_key"}
COMPOSE_INTERNAL_SECRET_ALIASES = (
    {"postgres_db_channel_password"}
    | {"migrate_audit_context_key", "redis_broker_users_acl", "redis_control_channel_acl"}
    | {f"redis_{domain}_reload_acl" for domain in ("broker", "auth", "control")}
    | {f"migrate_audit_system_{scope}_context_key" for scope in _AUDIT_SYSTEM_SCOPES}
    | {f"postgres_db_{role}_password" for role in _DB_ROLES}
    | {f"redis_{domain}_server_password" for domain in ("broker", "auth", "control")}
    | {f"redis_{domain}_client_password" for domain in ("auth", "control")}
    | {f"redis_broker_{role}_client_password" for role in _BROKER_ROLES}
)

_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```|~~~[\s\S]*?~~~")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_MARKDOWN_LINK_RE = re.compile(r"(?<!!)\[[^\]]+\]\(([^)]+)\)")
_EXTERNAL_PREFIXES = ("http://", "https://", "mailto:", "tel:", "file://", "conversation://")


def _extract_relative_links(markdown: str) -> list[str]:
    stripped = _INLINE_CODE_RE.sub("", _FENCED_CODE_RE.sub("", markdown))
    targets: list[str] = []
    for raw_target in _MARKDOWN_LINK_RE.findall(stripped):
        candidate = raw_target.strip().strip("<>")
        if not candidate or candidate.startswith("#") or candidate.startswith(_EXTERNAL_PREFIXES):
            continue
        path_part = candidate.split(maxsplit=1)[0].split("#", maxsplit=1)[0]
        if path_part:
            targets.append(path_part)
    return targets


@pytest.mark.parametrize("rel_path", CORE_DEPLOYMENT_DOCS)
def test_core_deployment_docs_exist_and_are_non_empty(rel_path: str) -> None:
    path = ROOT / rel_path
    assert path.is_file(), f"缺少核心部署/运维文档: {rel_path}"
    assert path.read_text(encoding="utf-8").strip(), f"文档内容为空: {rel_path}"


def test_core_deployment_docs_have_no_broken_relative_links() -> None:
    checked_links = 0
    for rel_path in CORE_DEPLOYMENT_DOCS:
        doc_path = ROOT / rel_path
        for link in _extract_relative_links(doc_path.read_text(encoding="utf-8")):
            resolved = (doc_path.parent / link).resolve()
            assert resolved.is_relative_to(ROOT), f"{rel_path} 链接越出仓库根目录: {link}"
            assert resolved.exists(), f"{rel_path} 存在死链: {link}"
            checked_links += 1
    assert checked_links > 0


def test_core_deployment_docs_exclude_retired_dangerous_entrypoints() -> None:
    for rel_path in (*CORE_DEPLOYMENT_DOCS, "deploy/.env.example"):
        content = (ROOT / rel_path).read_text(encoding="utf-8")
        for retired in RETIRED_DANGEROUS_ENTRYPOINTS:
            assert retired not in content, f"{rel_path} 不得残留已退役危险入口: {retired}"

    for runbook_rel in (
        "HANDOVER.md",
        "deploy/README.md",
        "deploy/secrets.md",
        "deploy/backup-restore.md",
    ):
        runbook = (ROOT / runbook_rel).read_text(encoding="utf-8")
        assert "docker compose -f deploy/docker-compose.yml" not in runbook

    retired_pr986_terms = (
        "prepare-forward-rollback",
        "offline-release-signing",
        "Ed25519",
        "writer_cutover",
        "写者切换",
        "production_control_snapshot",
        "受验证的控制快照",
        "production-control-approved",
    )
    for doc_rel in (
        "deploy/README.md",
        "docs/threat-model.md",
        "docs/runbooks/production-phase0-baseline.md",
        "docs/runbooks/production-resource-responsibility-freeze.md",
        "docs/poll-report-queue-split.md",
    ):
        doc_text = (ROOT / doc_rel).read_text(encoding="utf-8")
        for retired_term in retired_pr986_terms:
            assert retired_term not in doc_text, f"{doc_rel} 不得残留已退役机制: {retired_term}"

    deploy_readme = (ROOT / "deploy/README.md").read_text(encoding="utf-8")
    assert "二十组（共 20 项）" in deploy_readme
    assert "十六组" not in deploy_readme
    assert "升级 0012" not in deploy_readme
    for manifest_key in ("schema_version", "release_id", "git_sha", "built_at", "images"):
        assert f"`{manifest_key}`" in deploy_readme

    test_manual = (ROOT / "docs/TEST-MANUAL.md").read_text(encoding="utf-8")
    assert "vendor-control-agent" not in test_manual


def test_compose_and_secret_runbook_cover_exact_production_secrets() -> None:
    compose = yaml.safe_load((DEPLOY / "docker-compose.yml").read_text(encoding="utf-8"))
    redis_tls = yaml.safe_load(
        (DEPLOY / "docker-compose.redis-tls.yml").read_text(encoding="utf-8")
    )
    compose_secrets = {**compose["secrets"], **redis_tls["secrets"]}
    assert len(PRODUCTION_SECRETS) == 26 and len(NOTIFICATION_SECRETS) == 10
    assert not PRODUCTION_SECRETS & NOTIFICATION_SECRETS
    assert (
        set(compose_secrets)
        == (PRODUCTION_SECRETS - REDIS_SECRET_NAMES)
        | COMPOSE_INTERNAL_SECRET_ALIASES
        | COMPOSE_DIRECT_REDIS_SECRETS
        | NOTIFICATION_SECRETS
        | CONTROL_DERIVED_SECRETS
    )
    assert {Path(item["file"]).name for item in compose_secrets.values()} == (
        PRODUCTION_SECRETS
        | NOTIFICATION_SECRETS
        | CONTROL_DERIVED_SECRETS
        | {f"redis_broker_{role}_password" for role in _BROKER_ROLES}
        | {"redis_broker_users.acl", "redis_control_channel.acl"}
        | {f"redis_{domain}_reload.acl" for domain in ("broker", "auth", "control")}
    )

    secrets_doc = (DEPLOY / "secrets.md").read_text(encoding="utf-8")
    for name in PRODUCTION_SECRETS | NOTIFICATION_SECRETS | CONTROL_DERIVED_SECRETS:
        assert f"`{name}`" in secrets_doc


def test_prometheus_example_scrape_contract() -> None:
    config = yaml.safe_load((DEPLOY / "prometheus.example.yml").read_text(encoding="utf-8"))
    job = config["scrape_configs"][0]
    assert job["metrics_path"] == "/metrics"
    assert job["scrape_interval"] == "15s"
    assert job["scrape_timeout"] == "3s"
    assert job["authorization"]["credentials_file"] == (
        "/etc/prometheus/secrets/metrics_scrape_token"
    )
    assert job["static_configs"][0]["targets"] == ["172.31.250.2:8000"]
