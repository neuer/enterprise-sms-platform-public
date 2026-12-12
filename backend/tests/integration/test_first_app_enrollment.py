"""全新 PostgreSQL 上通过真实管理员登录、Redis 二次认证和业务 HTTP 认证验证原 Key。"""

import base64
import os
import secrets
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text

from app import first_app_cli as console
from app.api.messages import router
from app.core.apikey import get_api_key_authenticator
from app.core.auth.passwords import LocalPasswordHasher
from app.core.auth.runtime import get_auth_facade
from app.core.errors import ApiError, api_error_handler
from app.core.runtime_resources import close_runtime_resources
from app.services.app_management import AppManagementService
from app.settings import get_settings
from tests.integration.auth_flow_fixtures import (
    config_context as config_context,
)
from tests.integration.auth_flow_fixtures import (
    flow_owner as flow_owner,
)

pytestmark = pytest.mark.skipif(
    not {"SMS_ISOLATED_TEST_DATABASE", "EXPORT_AUTH_POSTGRES_DSN", "AUTH_GUARD_REDIS_URL"}
    .issubset(os.environ),
    reason="requires the disposable PostgreSQL and Redis gate",
)


@pytest.mark.asyncio
async def test_console_keeps_delivered_key_and_rejects_second_enrollment(
    config_context, tmp_path, monkeypatch, capsys,
):
    owner, principal, db_settings, _, _ = config_context
    url = db_settings.database_url_for("auth")
    redis = urlsplit(os.environ["AUTH_GUARD_REDIS_URL"])
    assert url.host == redis.hostname == "127.0.0.1"
    for name, value in {
        "DB_HOST": url.host, "DB_PORT": str(url.port), "DB_NAME": url.database,
        "REDIS_AUTH_HOST": redis.hostname, "REDIS_AUTH_PORT": str(redis.port),
        "REDIS_AUTH_DB": "15", "REDIS_AUTH_PASSWORD_FILE": str(tmp_path / "absent"),
    }.items():
        monkeypatch.setenv(name, value)
    for name in ("data_aes_key", "data_hmac_key", "api_key_pepper_key", "jwt_secret",
                 "db_auth_password", "db_accept_password"):
        secret_file = tmp_path / name
        secret_file.write_text(
            url.password if name.startswith("db_") else base64.b64encode(os.urandom(32)).decode()
        )
        secret_file.chmod(0o600)
        monkeypatch.setenv(name.upper() + "_FILE", str(secret_file))
    password = secrets.token_urlsafe(32)
    token = secrets.token_urlsafe(32)
    async with owner.begin() as db:
        await db.execute(text(
            "INSERT INTO local_credential(identity_id,password_hash,must_change_password) "
            "VALUES(:id,:hash,false)"
        ), {"id": principal.identity_id, "hash": LocalPasswordHasher().hash(password)})
    # 命令通常在一次性容器运行；每轮重建进程级认证缓存。
    monkeypatch.setattr("app.core.auth.admission_policy._RUNTIME", None)
    monkeypatch.setattr("app.core.auth.session_policy_sync._RUNTIME", None)
    get_settings.cache_clear()
    get_auth_facade.cache_clear()
    get_api_key_authenticator.cache_clear()

    def enter(hidden, name="first-app"):
        visible = iter([name, "operations", "verify", "127.0.0.1/32", "400",
                        "local", principal.login_name])
        monkeypatch.setattr("builtins.input", lambda _: next(visible))
        monkeypatch.setattr(console, "_hidden", lambda _: next(hidden))

    try:
        enter(iter([password, password, token, token]))
        await console._run()
        async with owner.connect() as db:
            row = (await db.execute(text(
                "SELECT id, api_key_hash, api_key_hash_algorithm, api_key_hash_version "
                "FROM app WHERE name='first-app'"
            ))).one()
            audit = (await db.execute(text(
                "SELECT after_val FROM audit_log WHERE action='app_create' AND object_id=:id"
            ), {"id": str(row.id)})).scalar_one()
        assert row.api_key_hash != token
        assert (row.api_key_hash_algorithm, row.api_key_hash_version) == ("api_pepper", 1)
        assert audit["key_source"] == "existing" and token not in str(audit)
        api = FastAPI()
        api.add_exception_handler(ApiError, api_error_handler)
        api.include_router(router)
        for key, address, expected in (
            (token, "127.0.0.1", 200), (token[:8] + "incorrect", "127.0.0.1", 401),
            (token, "192.0.2.17", 403),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api, client=(address, 10000)),
                base_url="http://isolated.test",
            ) as client:
                response = await client.get(
                    "/api/v1/messages/batches/enrollment-check/details",
                    headers={"X-Api-Key": key},
                )
            assert response.status_code == expected
        async def earlier_empty_read(_service):
            return []

        for stale_read in (False, True):
            get_auth_facade.cache_clear()
            monkeypatch.setattr("app.core.auth.admission_policy._RUNTIME", None)
            monkeypatch.setattr("app.core.auth.session_policy_sync._RUNTIME", None)
            if stale_read:
                # 两个开户方都已完成只读预检时，最终数据库事务仍须拒绝后到者。
                monkeypatch.setattr(AppManagementService, "list", earlier_empty_read)
            enter(iter([password, password, token, token] if stale_read else [password]), "second")
            with pytest.raises(ApiError) as refused:
                await console._run()
            assert refused.value.status_code == 409
        async with owner.connect() as db:
            assert await db.scalar(text("SELECT count(*) FROM app WHERE name='second'")) == 0
        printed = capsys.readouterr()
        assert token not in printed.out + printed.err and password not in printed.out + printed.err
        assert f"应用 ID {row.id}" in printed.out
    finally:
        await close_runtime_resources()
        get_settings.cache_clear()
        get_auth_facade.cache_clear()
        get_api_key_authenticator.cache_clear()
        async with owner.begin() as db:
            await db.execute(text("DELETE FROM app WHERE created_by=:name"),
                             {"name": principal.login_name})
            await db.execute(text("DELETE FROM local_credential WHERE identity_id=:id"),
                             {"id": principal.identity_id})
