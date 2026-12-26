from __future__ import annotations

import json
import re
from functools import cache
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


@cache
def read_repo_text(rel_path: str) -> str:
    return (ROOT / rel_path).read_text(encoding="utf-8")


def load_compose() -> dict[str, Any]:
    document = yaml.safe_load(read_repo_text("deploy/docker-compose.yml"))
    assert isinstance(document, dict)
    return cast(dict[str, Any], document)


def load_deploy_yaml(name: str) -> dict[str, Any]:
    document = yaml.safe_load(read_repo_text(f"deploy/{name}"))
    assert isinstance(document, dict)
    return cast(dict[str, Any], document)


def load_env_example_entries() -> dict[str, str]:
    entries: dict[str, str] = {}
    for raw_line in read_repo_text("deploy/.env.example").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        entries[key.strip()] = value.strip()
    return entries


def load_redis_acl_block(domain: str) -> str:
    entrypoint = read_repo_text("deploy/redis-domain-entrypoint.sh")
    return entrypoint.split(f"  {domain})", maxsplit=1)[1].split("    ;;", maxsplit=1)[0]


def _assert_from_lines_pin_sha256(dockerfile: str) -> None:
    stage_aliases: set[str] = set()
    from_lines = [
        line.strip() for line in dockerfile.splitlines() if line.strip().upper().startswith("FROM ")
    ]
    assert from_lines
    for line in from_lines:
        parts = line.split()
        image_ref = parts[1]
        if len(parts) >= 4 and parts[-2].upper() == "AS":
            stage_aliases.add(parts[-1])
        if image_ref == "scratch" or image_ref in stage_aliases:
            continue
        assert "@sha256:" in image_ref, f"基础镜像未固定 sha256 digest: {line}"


def test_container_build_files_use_locked_runtime_bases() -> None:
    backend = read_repo_text("backend/Dockerfile")
    frontend = read_repo_text("frontend/Dockerfile")
    postgres = read_repo_text("deploy/postgres.Dockerfile")
    redis = read_repo_text("deploy/redis.Dockerfile")

    for dockerfile in (backend, frontend, postgres, redis):
        _assert_from_lines_pin_sha256(dockerfile)

    assert (
        "FROM ghcr.io/astral-sh/uv:0.7.12@sha256:"
        "4faec156e35a5f345d57804d8858c6ba1cf6352ce5f4bffc11b7fdebdef46a38" in backend
    )
    assert (
        backend.count(
            "FROM python:3.12-alpine@sha256:"
            "e6dae589c1c05976188fd3bd019afd091445fc533ed2ea29001beddc7368a9c8"
        )
        == 2
    )
    assert "uv sync --frozen --no-dev" in backend
    assert backend.count("RUN python -m pip uninstall --yes pip") == 2
    assert backend.count("rm -rf /usr/local/lib/python3.12/ensurepip") == 2
    assert (
        "FROM node:24-alpine@sha256:"
        "a0b9bf06e4e6193cf7a0f58816cc935ff8c2a908f81e6f1a95432d679c54fbfd" in frontend
    )
    assert "npm ci" in frontend
    assert "USER 101:101" in frontend
    assert (
        "FROM nginx:stable-alpine@sha256:"
        "3bc3836dc0be3b811f238210360bf8e7ca8a2d0effdae46160bf1f3578710051" in frontend
    )
    for dockerfile in (backend, frontend, postgres, redis):
        assert "RUN --network=none --mount=type=bind" in dockerfile
        assert "sh /install-retained-apk.sh" in dockerfile
        assert "RUN apk add" not in dockerfile
    assert (
        "FROM postgres:16-alpine@sha256:"
        "0cefaabd882e42bcb2a2f3dc56d3ce4770560ba62fd7f197f1a2e008fd5731ab" in postgres
    )
    assert "rm /usr/local/bin/gosu" in postgres
    assert "ln -s /sbin/su-exec /usr/local/bin/gosu" in postgres
    assert "PG_VERSION=16.15" in postgres
    assert "FROM scratch" in postgres
    for metadata in (
        "ENV PGDATA=/var/lib/postgresql/data",
        "EXPOSE 5432",
        'VOLUME ["/var/lib/postgresql/data"]',
        "USER 70:70",
        'ENTRYPOINT ["docker-entrypoint.sh"]',
        'CMD ["postgres"]',
        "STOPSIGNAL SIGINT",
    ):
        assert metadata in postgres
    assert (
        "FROM redis:7-alpine@sha256:"
        "8da19c7399dca900c6822a1cf30f9d2285585e2c4b457ff4095b0f4500054d3f" in redis
    )
    assert "sh /install-retained-apk.sh redis" in redis
    assert "RUN apk add" not in redis
    assert "USER 999:1000" in redis


def test_all_compose_services_enforce_container_hardening() -> None:
    services = load_compose()["services"]
    assert services

    for name, service in services.items():
        assert service.get("read_only") is True, f"{name} 必须启用 read_only: true"
        assert service.get("cap_drop") == ["ALL"], f"{name} 必须配置 cap_drop: [ALL]"
        assert "no-new-privileges:true" in service.get("security_opt", []), (
            f"{name} 必须启用 no-new-privileges:true"
        )
        user = str(service.get("user", "")).strip()
        assert user, f"{name} 必须显式指定非 root user"
        assert all(part not in {"", "0", "root"} for part in user.split(":")), (
            f"{name} 禁止以 root UID/GID 运行: {user}"
        )
        for volume in service.get("volumes") or []:
            spec = str(volume)
            assert "docker.sock" not in spec, f"{name} 禁止挂载 docker.sock"
            assert "/run/sms-platform/secrets" not in spec, (
                f"{name} 禁止整目录挂载 /run/sms-platform/secrets"
            )
            assert "deploy/secrets" not in spec, f"{name} 禁止整目录挂载 deploy/secrets"


def test_compose_builds_and_names_the_same_four_release_images() -> None:
    compose = load_compose()
    services = compose["services"]
    backend = compose["x-backend"]

    assert backend["image"] == "${SMS_API_IMAGE:-sms-platform-api:local}"
    assert backend["build"]["dockerfile"] == "backend/Dockerfile"

    expected = {
        "postgres": (
            "${SMS_POSTGRES_IMAGE:-sms-platform-postgres:local}",
            "deploy/postgres.Dockerfile",
        ),
        "redis": (
            "${SMS_REDIS_IMAGE:-sms-platform-redis:local}",
            "deploy/redis.Dockerfile",
        ),
        "web": ("${SMS_WEB_IMAGE:-sms-platform-web:local}", "frontend/Dockerfile"),
    }
    for service_name, (image, dockerfile) in expected.items():
        service = services[service_name]
        assert service["image"] == image
        assert service["build"] == {"context": "..", "dockerfile": dockerfile}


def test_api_uses_two_workers_in_image_and_compose_contracts() -> None:
    dockerfile = read_repo_text("backend/Dockerfile")
    api_command = load_compose()["services"]["api"]["command"].split()

    assert '"--workers", "2"' in dockerfile
    assert api_command.count("--workers") == 1
    assert api_command[api_command.index("--workers") + 1] == "2"


def test_private_checkout_modes_do_not_block_non_root_runtime_assets() -> None:
    """umask 077 检出的配置与 Vite 原样复制的 public 文件也必须能由运行用户读取。"""
    api = read_repo_text("backend/Dockerfile")
    web = read_repo_text("frontend/Dockerfile")
    assert (
        "chmod 0644 /app/alembic.ini /app/schema.sql /app/VERSION"
        in api.split("COPY VERSION ./VERSION")[1].split("USER sms")[0]
    )

    build, runtime = web.split("FROM nginx:", 1)
    assets = build.split("npm run build", 1)[1]
    assert "find /app/dist -type d -exec chmod 0755 {} +" in assets
    assert "find /app/dist -type f -exec chmod 0644 {} +" in assets
    config = runtime.rsplit("COPY ", 1)[1].split("USER 101:101")[0]
    assert (
        "chmod 0644 /etc/nginx/nginx.conf /etc/nginx/browser-security-headers.conf "
        "/etc/nginx/runtime-upstreams/active-api.conf /etc/nginx/trusted-proxies.conf"
    ) in " ".join(config.replace("\\", "").split())


def test_web_healthcheck_uses_wget_available_in_the_final_nginx_image() -> None:
    assert load_compose()["services"]["web"]["healthcheck"] == {
        "test": ["CMD-SHELL", "wget -q --spider http://127.0.0.1:8080/"],
        "interval": "10s",
        "timeout": "5s",
        "retries": 12,
        "start_period": "10s",
    }


def test_frontend_requires_node_24() -> None:
    package = json.loads(read_repo_text("frontend/package.json"))
    lock = json.loads(read_repo_text("frontend/package-lock.json"))

    assert package["engines"]["node"] == ">=24 <25"
    assert lock["packages"][""]["engines"]["node"] == ">=24 <25"


def test_root_build_context_excludes_credentials_and_local_artifacts() -> None:
    patterns = read_repo_text(".dockerignore").splitlines()
    for excluded in (".env*", "deploy/secrets/", "**/node_modules/", "**/.venv/", ".git/"):
        assert excluded in patterns


def test_runtime_services_never_mount_owner_password() -> None:
    compose = load_compose()
    services = compose["services"]
    runtime_roles = (
        "auth",
        "accept",
        "send",
        "callback",
        "export",
        "scheduler",
        "metrics",
        "channel",
    )

    assert services["postgres"]["secrets"] == [
        {"source": "postgres_db_owner_password", "target": "db_owner_password"}
    ]
    provision = services["db-role-provision"]
    assert provision["depends_on"] == {"postgres": {"condition": "service_healthy"}}
    assert {item["target"] for item in provision["secrets"]} == {
        "db_owner_password",
        *{f"db_{role}_password" for role in runtime_roles},
    }
    migrate = services["migrate"]
    assert migrate["environment"]["DB_OWNER_PASSWORD_FILE"] == "/run/secrets/db_owner_password"
    assert migrate["environment"]["SMS_COMPONENT"] == "migrate"
    expected_migrate_secrets = [
        ("db_owner_password", "db_owner_password"),
        ("data_aes_key", "data_aes_key"),
        ("data_hmac_key", "data_hmac_key"),
        ("migrate_audit_context_key", "audit_context_key"),
        ("migrate_audit_system_api_context_key", "audit_system_api_context_key"),
        ("migrate_audit_system_realtime_context_key", "audit_system_realtime_context_key"),
        ("migrate_audit_system_bulk_context_key", "audit_system_bulk_context_key"),
    ]
    assert migrate["secrets"] == [
        {"source": src, "target": dst} for src, dst in expected_migrate_secrets
    ]

    expected_service_roles = {
        "api": "accept",
        "worker-realtime": "send",
        "worker-report": "send",
        "worker-bulk": "send",
        "worker-callback": "callback",
        "worker-channel": "channel",
        "outbox-dispatcher": "scheduler",
        "beat": "scheduler",
    }
    for name, role in expected_service_roles.items():
        service = services[name]
        assert service["environment"]["DB_RUNTIME_ROLE"] == role
        targets = {item["target"] for item in service["secrets"]}
        assert f"db_{role}_password" in targets
        assert "db_owner_password" not in targets

    owner_holders = {
        name
        for name, service in services.items()
        if any(item["target"] == "db_owner_password" for item in service.get("secrets", []))
    }
    assert owner_holders == {"postgres", "db-role-provision", "migrate"}

    runtime = "${SMS_RUNTIME_SECRETS_DIR:-/run/sms-platform/secrets/current}"
    secrets = compose["secrets"]
    assert secrets["db_owner_password"]["file"] == f"{runtime}/migrate/db_owner_password"
    assert secrets["postgres_db_owner_password"]["file"] == (
        f"{runtime}/postgres/db_owner_password"
    )
    for role in runtime_roles:
        assert secrets[f"db_{role}_password"]["file"] == f"{runtime}/backend/db_{role}_password"
        assert secrets[f"postgres_db_{role}_password"]["file"] == (
            f"{runtime}/postgres/db_{role}_password"
        )


def test_database_role_provision_repairs_attributes_and_search_path_boundary() -> None:
    script = read_repo_text("deploy/provision-db-roles.sh")

    safe_attributes = "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOINHERIT"
    for role in ("auth", "accept", "send", "callback", "export", "scheduler", "metrics"):
        assert f"'ALTER ROLE sms_{role} {safe_attributes} PASSWORD %L'" in script
    assert "REVOKE CONNECT, TEMPORARY ON DATABASE %I FROM PUBLIC" in script
    assert "ALTER ROLE sms_app LOGIN" not in script


def test_backend_services_mount_only_role_required_secrets() -> None:
    compose = load_compose()
    services = compose["services"]

    def targets(service_name: str) -> set[str]:
        return {item["target"] for item in services[service_name]["secrets"]}

    assert "secrets" not in compose["x-backend"]
    assert targets("channel-loader") == {"redis_control_password"}
    assert targets("worker-channel") == {
        "db_channel_password","redis_control_password","redis_broker_password",
        "channel_endpoint_private_key","channel_smtp_credentials","channel_wecom_credentials",
    }
    assert targets("api") == {
        "host_intent_verify_pubkeys","api_host_ingress_private_key",
        "channel_endpoint_public_key","notify_credential_pepper","notify_plan_binding_key",
        "notify_cursor_key",
        "data_aes_key",
        "data_hmac_key",
        "api_key_pepper_key",
        "audit_context_key",
        "audit_system_api_context_key",
        "alert_credential_public_key",
        "jwt_secret",
        "ldap_bind_password",
        "metrics_scrape_token",
        "db_auth_password",
        "db_accept_password",
        "db_callback_password",
        "db_export_password",
        "db_metrics_password",
        "redis_auth_password",
        "redis_control_password",
    }
    assert targets("worker-realtime") == {
        "vendor_secret_name",
        "vendor_secret_key",
        "data_aes_key",
        "data_hmac_key",
        "audit_system_realtime_context_key",
        "db_send_password",
        "db_callback_password",
        "redis_broker_password",
        "redis_control_password",
    }
    assert {"vendor_secret_name", "vendor_secret_key"}.isdisjoint(targets("api"))
    assert {"vendor_secret_name", "vendor_secret_key"} <= targets("worker-realtime")
    assert targets("worker-report") == {
        "vendor_secret_name",
        "vendor_secret_key",
        "data_aes_key",
        "data_hmac_key",
        "db_send_password",
        "redis_broker_password",
        "redis_control_password",
    }
    assert targets("worker-bulk") == {
        "vendor_secret_name",
        "vendor_secret_key",
        "data_aes_key",
        "data_hmac_key",
        "audit_system_bulk_context_key",
        "db_send_password",
        "db_export_password",
        "redis_broker_password",
        "redis_control_password",
    }
    assert targets("worker-callback") == {
        "data_aes_key",
        "data_hmac_key",
        "alert_credential_private_key",
        "db_callback_password",
        "redis_broker_password",
        "redis_control_password",
    }
    assert targets("beat") == {
        "db_scheduler_password",
        "redis_broker_password",
        "redis_control_password",
    }
    assert targets("outbox-dispatcher") == {
        "db_scheduler_password",
        "redis_broker_password",
    }
    assert "redis_broker_password" not in targets("api")
    assert "redis_auth_password" not in targets("worker-callback")


def test_compose_uses_locking_beat_entrypoint_and_fixed_queues() -> None:
    services = load_compose()["services"]
    expected_workers = {
        "worker-realtime": ("realtime", 2),
        "worker-report": ("realtime-report", 1),
        "worker-bulk": ("bulk", 2),
        "worker-callback": ("callback", 2),
    }
    for name, (queue, concurrency) in expected_workers.items():
        assert services[name]["command"] == (
            f"celery -A app.tasks worker -Q {queue} -c {concurrency} -l info "
            "--without-gossip --without-mingle --without-heartbeat"
        )
    assert services["worker-report"]["cpus"] == 1.0
    assert services["worker-report"]["mem_limit"] == "768m"
    assert services["worker-report"]["user"] == "10001:10001"
    assert "group_add" not in services["worker-report"]
    assert services["worker-report"]["environment"]["DB_WORKER_POOL_SIZE"] == "2"
    assert services["worker-report"]["environment"]["DB_WORKER_MAX_OVERFLOW"] == "0"
    assert services["beat"]["command"] == "python -m app.tasks.beat"
    assert services["outbox-dispatcher"]["command"] == "python -m app.outbox_dispatcher"


def test_host_ports_are_overridable_without_changing_container_contract() -> None:
    services = load_compose()["services"]

    assert "ports" not in services["api"]
    development = load_deploy_yaml("docker-compose.development-api.yml")
    assert development["services"]["api"]["ports"] == ["127.0.0.1:${API_PORT:-8000}:8000"]
    assert services["web"]["ports"] == ["${WEB_BIND_IP:-127.0.0.1}:${WEB_PORT:-18080}:8080"]
    assert services["mock-vendor"]["ports"] == ["127.0.0.1:${MOCK_VENDOR_PORT:-9028}:9028"]


def test_env_example_and_callback_egress_defaults_stay_locked() -> None:
    compose = load_compose()
    env_entries = load_env_example_entries()

    assert compose["x-backend-environment"]["CALLBACK_EGRESS_ALLOWED_PORTS"] == (
        "${CALLBACK_EGRESS_ALLOWED_PORTS:-}"
    )
    assert "9028" not in env_entries.get("CALLBACK_EGRESS_ALLOWED_PORTS", "")
    assert env_entries["WEB_BASE_URL"] == "https://sms.example.com:18443"
    assert env_entries["SMS_WEB_HOST_GID"] == "1000"


def test_nginx_serves_spa_and_proxies_api() -> None:
    config = read_repo_text("deploy/nginx.conf")

    assert "server_tokens off" in config
    assert "try_files $uri $uri/ /index.html" in config
    assert "livez|readyz|healthz" in config
    health_block = config.split("location ~ ^/(?:livez|readyz|healthz)$ {", 1)[1].split("}", 1)[0]
    assert "proxy_connect_timeout 2s;" in health_block
    assert "proxy_send_timeout 3s;" in health_block
    assert "proxy_read_timeout 3s;" in health_block
    assert "location /api/" in config
    assert "/api/v1/web/messages/import" not in config
    loopback, public = config.split("listen 8080;", 1)
    assert "listen 127.0.0.1:18081;" in loopback
    assert "X-Sms-Route $upstream_addr;" in loopback
    assert "X-Sms-Route" not in public
    assert loopback.count("proxy_pass http://sms_active;") == 1
    assert public.count("proxy_pass http://sms_active;") == 4
    assert "proxy_pass http://sms_active/;" not in config
    assert "proxy_pass http://sms_active;" in health_block
    assert read_repo_text("deploy/runtime-upstreams/active-api.conf") == "server api:8000;\n"
    assert "proxy_pass http://api:8000" not in config


def test_nginx_bounds_pre_authentication_body_storage() -> None:
    config = read_repo_text("deploy/nginx.conf")
    web_tmpfs = load_compose()["services"]["web"]["tmpfs"]

    assert "client_max_body_size 1m;" in config
    assert "location ~ ^/(?:livez|readyz|healthz)$" in config
    assert "client_max_body_size 1k;" in config
    assert "/api/v1/web/messages/import" not in config
    assert "client_max_body_size 12m;" not in config
    from app.core.request_limits import (
        API_JSON_BODY_LIMIT,
        HEALTH_BODY_LIMIT,
    )

    assert API_JSON_BODY_LIMIT == 1 * 1024 * 1024
    assert HEALTH_BODY_LIMIT == 1024
    assert "limit_conn_zone $server_addr zone=sms_api_concurrency:1m;" in config
    assert "limit_conn_zone $binary_remote_addr zone=sms_client_concurrency:10m;" in config
    assert config.count("limit_conn sms_api_concurrency 16;") == 1
    assert config.count("limit_conn sms_client_concurrency 8;") == 1
    assert "sms_import_concurrency" not in config
    assert (
        "/tmp/client_temp:rw,noexec,nosuid,nodev,size=64m,uid=101,gid=101,mode=0700"
    ) in web_tmpfs

    worst_case_mib = 16 * 1
    assert worst_case_mib == 16 < 64


def test_nginx_enforces_browser_policies_without_internal_hsts() -> None:
    config = read_repo_text("deploy/nginx.conf")
    headers = read_repo_text("deploy/nginx-security-headers.conf")

    assert "add_header Content-Security-Policy" in headers
    for directive in (
        "default-src 'self'",
        "script-src 'self'",
        "script-src-attr 'none'",
        "style-src 'self'",
        "style-src-attr 'unsafe-inline'",
        "object-src 'none'",
        "frame-src 'none'",
        "worker-src 'none'",
        "frame-ancestors 'none'",
        "form-action 'self'",
    ):
        assert directive in headers
    assert "script-src 'self' 'unsafe-inline'" not in headers
    assert "style-src 'self' 'unsafe-inline'" not in headers
    assert (
        'add_header Permissions-Policy "camera=(), microphone=(), geolocation=(), '
        'payment=(), usb=()" always;' in headers
    )
    assert config.count("include /etc/nginx/browser-security-headers.conf;") == 3
    assert "Strict-Transport-Security" not in config
    assert "Strict-Transport-Security" not in headers


def test_api_trusts_only_fixed_nginx_proxy_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "*")
    compose = load_compose()
    command = compose["services"]["api"]["command"]
    assert "--proxy-headers" in command
    assert "--forwarded-allow-ips ${SMS_WEB_INGRESS_IPV4:-172.31.250.3}" in command
    assert "TRUSTED_PROXY_IPS" not in command
    assert "*" not in command
    assert "TRUSTED_PROXY_IPS" not in json.dumps(compose)
    assert compose["services"]["web"]["networks"]["ingress"]["ipv4_address"] == (
        "${SMS_WEB_INGRESS_IPV4:-172.31.250.3}"
    )
    config = read_repo_text("deploy/nginx.conf")
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in config
    assert "proxy_set_header X-Real-IP $remote_addr;" in config
    assert "proxy_set_header X-Forwarded-Proto $forwarded_proto;" in config
    assert 'map "$sms_trusted_proxy|$http_x_forwarded_proto" $forwarded_proto' in config
    assert "$http_x_forwarded_for" not in config
    assert "include /etc/nginx/trusted-proxies.conf;" in config
    assert "if ($sms_plaintext_client_allowed = 0)" in config
    assert "$proxy_add_x_forwarded_for" not in config
    assert "COPY deploy/trusted-proxies.conf /etc/nginx/trusted-proxies.conf" in read_repo_text(
        "frontend/Dockerfile"
    )
    trusted = read_repo_text("deploy/trusted-proxies.conf")
    assert "geo $realip_remote_addr $sms_trusted_proxy" in trusted
    assert "default 0;" in trusted
    web_volumes = compose["services"]["web"]["volumes"]
    assert any(str(volume).endswith("/etc/nginx/trusted-proxies.conf:ro") for volume in web_volumes)
    assert any(
        str(volume).startswith(
            "${SMS_TRUSTED_PROXY_CONF:-/usr/local/share/sms-platform/trusted-proxies.conf}"
        )
        for volume in web_volumes
    )
    assert "deploy/trusted-proxies.conf" not in " ".join(map(str, web_volumes))
    assert compose["services"]["web"]["group_add"] == ["${SMS_WEB_HOST_GID:-1000}"]


def test_phone_query_strings_are_excluded_from_access_logs() -> None:
    config = read_repo_text("deploy/nginx.conf")
    backend = read_repo_text("backend/Dockerfile")
    compose = load_compose()

    assert "log_format pii_safe" in config
    assert "access_log /dev/stdout pii_safe" in config
    log_format = config.split("log_format pii_safe", 1)[1].split(";", 1)[0]
    assert "$time_local" in log_format
    assert "$uri" in log_format
    assert "$request_uri" not in log_format and "$request" not in log_format
    assert '"--no-access-log"' in backend
    assert "--no-access-log" in compose["services"]["api"]["command"]


def test_postgres_error_logs_keep_errors_but_suppress_pii_statements_and_detail() -> None:
    assert load_compose()["services"]["postgres"]["command"] == [
        "postgres",
        "-c",
        "log_error_verbosity=terse",
        "-c",
        "log_min_error_statement=panic",
        "-c",
        "log_parameter_max_length_on_error=0",
    ]


def test_export_ciphertext_volume_is_shared_only_by_api_and_bulk_worker() -> None:
    services = load_compose()["services"]
    assert "exportdata:/var/lib/sms/exports" in services["api"]["volumes"]
    assert "exportdata:/var/lib/sms/exports" in services["worker-bulk"]["volumes"]
    assert "rawspill:/var/lib/sms/raw-spill" in services["worker-realtime"]["volumes"]
    assert "rawspill:/var/lib/sms/raw-spill" in services["worker-report"]["volumes"]
    for name in (
        "worker-realtime",
        "worker-report",
        "worker-callback",
        "outbox-dispatcher",
        "beat",
    ):
        assert "exportdata:/var/lib/sms/exports" not in services[name].get("volumes", [])

    dockerfile = read_repo_text("backend/Dockerfile")
    assert "adduser -D -u 10001 sms" in dockerfile
    assert "chown -R sms:sms /var/lib/sms" in dockerfile
    assert "chmod 0700" in dockerfile
    for state_dir in ("beat", "imports", "exports", "raw-spill", "mock-catalog"):
        assert f"/var/lib/sms/{state_dir}" in dockerfile
    assert "USER sms" in dockerfile


def test_beat_schedule_state_uses_an_exclusive_persistent_volume() -> None:
    compose = load_compose()
    services = compose["services"]

    assert services["beat"]["volumes"] == ["beatdata:/var/lib/sms/beat"]
    assert services["beat"]["user"] == "10001:10001"
    assert "beatdata" in compose["volumes"]
    for name, service in services.items():
        if name != "beat":
            assert "beatdata:/var/lib/sms/beat" not in service.get("volumes", [])


def test_production_storage_overlay_binds_business_data_volumes_to_fixed_paths() -> None:
    overlay = load_deploy_yaml("docker-compose.production-storage.yml")
    expected_devices = {
        "pgdata": "/var/lib/sms-platform/postgres/pgdata",
        "redisdata": "/var/lib/sms-platform/redis/broker",
        "redisauthdata": "/var/lib/sms-platform/redis/auth",
        "rediscontroldata": "/var/lib/sms-platform/redis/control",
        "exportdata": "/var/lib/sms-platform/runtime/exports",
        "rawspill": "/var/lib/sms-platform/runtime/raw-spill",
    }
    assert "beatdata" not in overlay["volumes"]
    assert overlay == {
        "volumes": {
            name: {
                "driver": "local",
                "driver_opts": {"type": "none", "o": "bind", "device": device},
            }
            for name, device in expected_devices.items()
        }
    }


def test_production_restart_overlay_disables_daemon_restart_for_every_runtime_service() -> None:
    overlay = load_deploy_yaml("docker-compose.production-restart.yml")
    runtime_services = (
        "postgres",
        "redis",
        "redis-auth",
        "redis-control",
        "api",
        "worker-realtime",
        "worker-report",
        "worker-bulk",
        "worker-callback",
        "worker-channel",
        "channel-loader",
        "outbox-dispatcher",
        "beat",
        "web",
    )
    services = {name: {"restart": "no", "pull_policy": "never"} for name in runtime_services}
    services.update({name: {"pull_policy": "never"} for name in ("migrate", "db-role-provision")})
    assert overlay == {"services": services}


def test_isolated_redis_tls_overlay_fixes_server_and_client_identity_contract() -> None:
    overlay = load_deploy_yaml("docker-compose.redis-tls.yml")
    services = overlay["services"]
    expected_environment = {
        "REDIS_HA_MODE": "isolated-standalone",
        "REDIS_BROKER_HOST": "redis",
        "REDIS_BROKER_PORT": "6379",
        "REDIS_AUTH_HOST": "redis-auth",
        "REDIS_AUTH_PORT": "6379",
        "REDIS_CONTROL_HOST": "redis-control",
        "REDIS_CONTROL_PORT": "6379",
        "REDIS_CA_CERTS_FILE": "/etc/sms-platform/redis-tls/ca.pem",
    }
    server_mounts = {
        "/etc/sms-platform/redis-tls/ca.pem:/run/redis-tls/ca.pem:ro",
        "/etc/sms-platform/redis-tls/server.pem:/run/redis-tls/server.pem:ro",
    }
    for name in ("redis", "redis-auth", "redis-control"):
        service = services[name]
        assert service["environment"] == {"REDIS_TLS_REQUIRED": "1"}
        assert service["secrets"] == [
            {"source": "redis_tls_server_key", "target": "redis_tls_server_key"}
        ]
        assert set(service["volumes"]) == server_mounts
        assert "ports" not in service

    for name in (
        "migrate",
        "api",
        "worker-realtime",
        "worker-report",
        "worker-bulk",
        "worker-callback",
        "beat",
        "outbox-dispatcher",
    ):
        service = services[name]
        assert service["environment"] == expected_environment
        assert service["volumes"] == [
            {
                "type": "bind",
                "source": "/etc/sms-platform/redis-tls/ca.pem",
                "target": "/etc/sms-platform/redis-tls/ca.pem",
                "read_only": True,
            }
        ]
    assert overlay["secrets"] == {
        "redis_tls_server_key": {
            "file": (
                "${SMS_RUNTIME_SECRETS_DIR:-/run/sms-platform/secrets/current}"
                "/redis/redis_tls_server_key"
            )
        }
    }


def test_redis_domain_runtime_enforces_aof_noeviction_and_bounded_memory() -> None:
    entrypoint = read_repo_text("deploy/redis-domain-entrypoint.sh")
    for token in (
        "--appendonly yes",
        "--appendfsync everysec",
        "--maxmemory-policy noeviction",
        "maxmemory='384mb'",
        "maxmemory='192mb'",
        "--port 0",
        "--tls-port 6379",
        "--tls-auth-clients no",
    ):
        assert token in entrypoint


def test_auth_redis_acl_allows_auth_lua_primitives() -> None:
    from app.core.auth.session_policy import (
        POLICY_CAS_LUA,
        POLICY_LOAD_LUA,
        POLICY_MIN_ACCEPTED_LUA,
    )

    auth_block = load_redis_acl_block("auth")
    service = read_repo_text("backend/app/core/auth/service.py")
    required = {
        f"+{name.lower()}"
        for name in re.findall(
            r"redis\.call\('([A-Z]+)'",
            POLICY_CAS_LUA + POLICY_LOAD_LUA + POLICY_MIN_ACCEPTED_LUA + service,
        )
    }
    assert {"+type", "+hgetall", "+persist", "+zrangebyscore", "+time"} <= required
    for command in sorted(required | {"+eval", "+evalsha", "+ping"}):
        assert command in auth_block
    assert "+scan" in auth_block
    assert "+zscore" in auth_block
    for forbidden in ("+keys", "+flushall", "+config", "+script|load"):
        assert forbidden not in auth_block


def test_control_redis_acl_allows_admission_and_ratelimit_lua_primitives() -> None:
    from app.services.app_ratelimit import SLIDING_WINDOW_LUA, WEIGHTED_WINDOW_LUA
    from app.services.send_admission_repository import RECOVERY_BUDGET_LUA

    control_block = load_redis_acl_block("control")
    assert "~admission:*" in control_block
    required = {
        f"+{name.lower()}"
        for name in re.findall(
            r"redis\.call\('([A-Z]+)'",
            RECOVERY_BUDGET_LUA + SLIDING_WINDOW_LUA + WEIGHTED_WINDOW_LUA,
        )
    }
    assert {"+hincrby", "+type"} <= required
    for command in sorted(required | {"+eval"}):
        assert command in control_block
    for forbidden in ("+keys", "+flushall", "+config"):
        assert forbidden not in control_block


def test_lifecycle_partition_maintenance_stays_in_owner_migrate_boundary() -> None:
    services = load_compose()["services"]
    migrate = services["migrate"]
    assert migrate["command"] == [
        "sh",
        "-ec",
        "alembic upgrade head && "
        "python -m scripts_support.provision_audit_context_key && "
        "python -m scripts_support.maintain_partitions",
    ]
    assert migrate["environment"]["DB_OWNER_PASSWORD_FILE"] == "/run/secrets/db_owner_password"
    assert "importdata" not in load_compose()["volumes"]
    assert "/var/lib/sms/imports" not in str(services)
    assert "COPY backend/scripts_support ./scripts_support" in read_repo_text("backend/Dockerfile")


def test_retired_daily_collector_and_mailer_have_no_deployment_entry() -> None:
    compose = read_repo_text("deploy/docker-compose.yml")
    assert "security-report" not in compose
    assert "SMS_SECURITY_REPORT_" not in compose
    assert not (ROOT / "deploy/security-report/docker-compose.yml").exists()
    assert not list((ROOT / "deploy/systemd").glob("security-report-collector.*"))
    assert not list((ROOT / "deploy/scripts").glob("*security_daily*.py"))
