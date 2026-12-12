"""全新 PostgreSQL 上通过真实管理员登录、Redis 二次认证和业务 HTTP 认证验证原 Key。"""

import base64
import os
import secrets
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text

from app import catalog_cli, catalog_import
from app import first_app_cli as console
from app.api.apps import get_app_management_service
from app.api.messages import router
from app.catalog_bundle import read_catalog
from app.core.apikey import get_api_key_authenticator
from app.core.auth.admin_authorization import AdminAuthorization
from app.core.auth.jwt import JwtClaims
from app.core.auth.passwords import LocalPasswordHasher
from app.core.auth.principal_context import audit_principal_scope
from app.core.auth.runtime import get_auth_facade
from app.core.correlation import correlation_scope
from app.core.errors import ApiError, api_error_handler
from app.core.runtime_resources import close_runtime_resources
from app.services.app_management import AppManagementService, AppUpdate, InvalidAppConfig
from app.services.app_repository import SqlAppRepository
from app.services.catalog_source import CONFIG_KEY, SOURCE_NOTE
from app.services.crypto import CryptoService
from app.services.idempotency import IdempotencyConflict, IdempotencyScope
from app.services.pipeline_repository import SqlPipelineStore, SqlTemplateRenderer
from app.settings import get_settings
from tests.catalog_samples import package, sample
from tests.integration.app_authorization_fixtures import authorized_app_write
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
@pytest.mark.parametrize("from_catalog", [False, True])
async def test_console_keeps_delivered_key_and_rejects_second_enrollment(
    config_context, tmp_path, monkeypatch, capsys, from_catalog,
):
    owner, principal, db_settings, _, _ = config_context
    url = db_settings.database_url_for("auth")
    redis = urlsplit(os.environ["AUTH_GUARD_REDIS_URL"])
    assert url.host == redis.hostname == "127.0.0.1"
    for name, value in {
        "DB_HOST": url.host, "DB_PORT": str(url.port), "DB_NAME": url.database,
        "REDIS_AUTH_HOST": redis.hostname, "REDIS_AUTH_PORT": str(redis.port),
        "REDIS_AUTH_DB": "13" if from_catalog else "15",
        "REDIS_AUTH_PASSWORD_FILE": str(tmp_path / "absent"),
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
        transfer = package(sample())
        if from_catalog:
            monkeypatch.setattr(catalog_cli, "load_transfer", lambda: transfer)
            monkeypatch.setattr("builtins.input", lambda _: "")
            with pytest.raises(InvalidAppConfig):
                await catalog_cli.enroll_catalog()
            answers = iter(["ALL", "local", principal.login_name])
            hidden = iter([password, password, token, token])
            monkeypatch.setattr("builtins.input", lambda _: next(answers))
            monkeypatch.setattr(console, "_hidden", lambda _: next(hidden))
            await console._run(catalog_cli.enroll_catalog)
        else:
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

        async def check_key(key, address, expected):
            # 只对来源策略判定使用生产规则。网络、Redis、数据库与厂商始终隔离。
            with monkeypatch.context() as policy:
                settings = get_settings().model_copy(update={"environment": "production"})
                policy.setattr("app.core.apikey.get_settings", lambda: settings)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=api, client=(address, 10000)),
                    base_url="http://isolated.test",
                ) as client:
                    response = await client.get(
                        "/api/v1/messages/batches/enrollment-check/details",
                        headers={"X-Api-Key": key},
                    )
            assert response.status_code == expected

        await check_key(token, "127.0.0.1", 403 if from_catalog else 200)
        await check_key(token[:8] + "incorrect", "127.0.0.1", 401)
        await check_key(token, "192.0.2.17", 403)
        # 每组交互使用独立的测试 Redis DB，不让多轮登录连续消耗同一来源窗口。
        with monkeypatch.context() as isolated:
            isolated.setenv("REDIS_AUTH_DB", "12" if from_catalog else "14")
            get_settings.cache_clear()
            await _exercise_catalog(
                owner, principal, password, isolated, row.api_key_hash, transfer, from_catalog,
            )
        get_settings.cache_clear()
        await check_key(token, "127.0.0.1", 200)
        await check_key(token, "192.0.2.17", 200 if from_catalog else 403)
        await check_key(token, "2001:db8::2", 200 if from_catalog else 403)
        await check_key(token[:8] + "incorrect", "192.0.2.17", 401)
        if from_catalog:
            await _check_source_revocation(owner, principal, row.id, monkeypatch)
            await check_key(token, "192.0.2.17", 403)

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


async def _exercise_catalog(owner, principal, password, monkeypatch, key_hash, transfer, opened):
    """在开户后的实际授权上下文中验证失败回滚、原 ID 重加密、重复核对和漂移阻断。"""
    catalog = transfer.decode()
    monkeypatch.setattr(catalog_cli, "load_transfer", lambda: transfer)

    async def run_database_check():
        # 回滚与冲突测试直接从受权事务边界进入，正常导入仍走真实登录和单次重认证。
        actor = JwtClaims(
            principal.account_id, principal.identity_id, "local", principal.login_name,
            role="admin", dept=principal.dept,
        )
        with correlation_scope(), audit_principal_scope(actor.principal):
            return await catalog_import.restore_catalog(
                transfer, actor, await get_app_management_service(actor),
                AdminAuthorization.from_claims(actor, transfer.intent()),
            )

    async def run_import():
        get_auth_facade.cache_clear()
        monkeypatch.setattr("app.core.auth.admission_policy._RUNTIME", None)
        monkeypatch.setattr("app.core.auth.session_policy_sync._RUNTIME", None)
        visible = iter(["local", principal.login_name])
        monkeypatch.setattr("builtins.input", lambda _: next(visible))
        monkeypatch.setattr(console, "_hidden", lambda _: password)
        await console._run(catalog_cli.import_catalog)

    async def fail_audit(*_args):
        raise RuntimeError("synthetic audit failure")

    with monkeypatch.context() as temporary:
        temporary.setattr(catalog_import, "insert_audit", fail_audit)
        with pytest.raises(RuntimeError, match="synthetic audit failure"):
            await run_database_check()
    async with owner.connect() as db:
        assert await db.scalar(text(
            "SELECT count(*) FROM sys_config WHERE key=:key"
        ), {"key": CONFIG_KEY}) == 0
        assert await db.scalar(text("SELECT count(*) FROM idempotency_claim")) == 0
        assert await db.scalar(text("SELECT count(*) FROM sms_template")) == 0
        assert await db.scalar(text("SELECT count(*) FROM sms_sign")) == 0
        assert await db.scalar(text(
            "SELECT default_sign FROM app WHERE name='first-app'"
        )) is None
    await run_import()
    assert await run_database_check() is False
    async with owner.begin() as db:
        result = await read_catalog(db, CryptoService.from_settings(get_settings()), "first-app")
        assert result.templates == catalog.templates
        assert result.signs == catalog.signs
        assert result.policy.default_sign == "样例"
        assert result.policy.rate_limit_per_min == 23
        assert result.policy.allowed_ips == ([] if opened else ["127.0.0.1/32"])
        renderer = SqlTemplateRenderer()
        assert await renderer.render(10, ["甲"*12, "乙"*6], "operations") == (
            "您好" + "甲"*12 + "，识别码为" + "乙"*6
        )
        for wrong_id in (1, 2, 19, 751):
            with pytest.raises(ValueError, match="尚未审核通过"):
                await renderer.render(wrong_id, [], "operations")
        assert result.policy.freq_override == catalog.policy.freq_override
        assert await db.scalar(text("SELECT nextval('sms_sign_id_seq')")) > catalog.sign_high
        next_id = await db.scalar(text("SELECT nextval('sms_template_id_seq')"))
        assert next_id > catalog.template_high
        assert await db.scalar(text(
            "SELECT api_key_hash FROM app WHERE name='first-app'"
        )) == key_hash
        assert await db.scalar(text(
            "SELECT count(*) FROM outbox_event WHERE task_name LIKE 'app.tasks.bind_%'"
        )) == 0
        audit = (await db.execute(text(
            "SELECT after_val FROM audit_log WHERE action='catalog_import'"
        ))).scalar_one()
        assert audit == {
            "sign_count": 1, "template_count": 2, "protected_count": 1,
            **({"catalog_unrestricted_source": True} if opened else {}),
        }
        app_id = await db.scalar(text("SELECT id FROM app WHERE name='first-app'"))
        expiry = await db.scalar(text("SELECT expires_at FROM idempotency_claim"))
        assert expiry == catalog.protected[0].expires_at
        await db.execute(text("UPDATE sms_template SET vendor_template_id='754' WHERE id=10"))
    with pytest.raises(ValueError, match="verification failed"):
        await run_database_check()
    async with owner.begin() as db:
        await db.execute(text("UPDATE sms_template SET vendor_template_id='751' WHERE id=10"))
        await db.execute(text("UPDATE sms_template SET vendor_state='rejected' WHERE id=10"))
    scope = IdempotencyScope("app", str(app_id))
    store = SqlPipelineStore()
    request = catalog.protected[0].biz_id
    with correlation_scope(), audit_principal_scope():
        with pytest.raises(IdempotencyConflict, match="禁止重发"):
            await store.load_idempotency_claim(scope, request)
        assert await store.reserve_idempotency_claim(
            scope, request, token=secrets.token_hex(16), fingerprint="a" * 64, ttl_s=30,
        ) is None
        assert await store.load_idempotency_claim(scope, "another-order") is None
    with pytest.raises(ValueError, match="verification failed"):
        await run_database_check()
    async with owner.begin() as db:
        assert await db.scalar(text(
            "SELECT vendor_state FROM sms_template WHERE id=10"
        )) == "rejected"
        await db.execute(text("""
            UPDATE idempotency_claim SET expires_at=now()-interval '1 second',
                result_expires_at=now()-interval '1 second' WHERE biz_id=:biz_id
        """), {"biz_id": request})
    with correlation_scope(), audit_principal_scope():
        assert await store.reserve_idempotency_claim(
            scope, request, token=secrets.token_hex(16), fingerprint="b" * 64, ttl_s=30,
        ) == 2
        claim = await store.load_idempotency_claim(scope, request)
        assert claim and claim["lease_valid"] and claim["fingerprint"] == "b" * 64
    async with owner.begin() as db:
        await db.execute(text("DELETE FROM idempotency_claim WHERE biz_id=:biz"), {"biz": request})
        await db.execute(text("DELETE FROM sms_template WHERE id IN (10,19)"))
        await db.execute(text("DELETE FROM sms_sign WHERE id=7"))


async def _check_source_revocation(owner, principal, app_id, monkeypatch):
    """真实事务撤销旧授权，之后即使恢复空数组也不能凭备注获得权限。"""
    repo = SqlAppRepository(get_settings())
    found = await repo.get(app_id)
    assert found["catalog_unrestricted_source"] is True
    assert found["allowed_ips"] == [] and found["ip_allowlist_exempt_until"] is None
    async with owner.begin() as db:
        another = await db.scalar(text("""
            INSERT INTO app(name,dept,api_key_hash,api_key_prefix,api_key_hash_algorithm,
                api_key_hash_version,daily_quota,admission_exempt_note,created_by)
            SELECT 'unrelated',dept,api_key_hash,api_key_prefix,api_key_hash_algorithm,
                api_key_hash_version,daily_quota,admission_exempt_note,created_by
            FROM app WHERE id=:id RETURNING id
        """), {"id": app_id})
    assert (await repo.get(another))["catalog_unrestricted_source"] is False
    async with owner.begin() as db:
        await db.execute(text("DELETE FROM app WHERE id=:id"), {"id": another})
    with correlation_scope(), audit_principal_scope(principal):
        actor = JwtClaims(
            principal.account_id, principal.identity_id, "local", principal.login_name,
            role="admin", dept=principal.dept,
        )
        service = await get_app_management_service(actor)
        values = await service._config_values(AppUpdate(
            dept="operations", daily_quota=400, allowed_ips=("127.0.0.1/32",),
            allowed_categories=frozenset({"verify"}), admission_exempt_note=SOURCE_NOTE,
        ))
        updated = await authorized_app_write(
            repo, "update", app_id, **values, status=1, actor=principal.login_name, ip="127.0.0.1",
        )
        assert updated["catalog_unrestricted_source"] is False
    async with owner.begin() as db:
        assert await db.scalar(text(
            "SELECT count(*) FROM sys_config WHERE key=:key"
        ), {"key": CONFIG_KEY}) == 0
        await db.execute(text("UPDATE app SET allowed_ips='{}' WHERE id=:id"), {"id": app_id})
    with monkeypatch.context() as policy:
        settings = get_settings().model_copy(update={"environment": "production"})
        policy.setattr("app.settings.get_settings", lambda: settings)
        with pytest.raises(InvalidAppConfig, match="来源 IP"):
            service._validate(AppUpdate(
                dept="operations", daily_quota=400, admission_exempt_note=SOURCE_NOTE,
            ))
