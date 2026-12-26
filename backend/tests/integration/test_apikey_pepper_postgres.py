"""独立 API Key pepper 在真实 PostgreSQL 上的创建、轮换、legacy 与就绪检查。"""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.apikey import (
    ApiKeyAuthenticator,
    InvalidApiKey,
    SqlApiKeyRepository,
    issue_api_key_record,
)
from app.core.health import ApiKeyPepperReferenceCheck
from app.services.app_repository import SqlAppRepository
from tests.integration.app_authorization_fixtures import authorized_app_write
from tests.integration.audit_fixtures import (
    accept_runtime as accept_runtime,
)
from tests.integration.audit_fixtures import (
    live_audit_principal as live_audit_principal,
)
from tests.test_apikey_pepper import b64, keyring, settings_with_secrets

pytestmark = pytest.mark.skipif(
    "OUTBOX_POSTGRES_DSN" not in os.environ,
    reason="requires isolated migrated PostgreSQL",
)


class _ReferenceSettings:
    def __init__(self, inner: Any, database_url: Any) -> None:
        self._inner = inner
        self._database_url = database_url

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def credential(self, name: str) -> str:
        return self._inner.credential(name)

    def database_url_for(self, _role: str) -> Any:
        return self._database_url


async def _insert_app(
    repository: SqlAppRepository,
    *,
    key: str,
    digest: str,
    version: int | None,
    name: str,
    algorithm: str | None = None,
) -> int:
    return await authorized_app_write(
        repository,
        "create",
        name=name,
        dept="测试部",
        api_key_hash=digest,
        api_key_prefix=key[:8],
        api_key_hash_version=version,
        api_key_hash_algorithm=algorithm,
        allowed_categories="notice",
        default_sign=None,
        daily_quota=0,
        rate_limit_per_min=60,
        recipient_limit_per_min=6000,
        segment_limit_per_min=6000,
        max_in_flight_chunks=100,
        ip_allowlist_exempt_until=None,
        unlimited_quota_exempt_until=None,
        admission_exempt_note=None,
        blacklist_check=True,
        freq_override=None,
        allowed_ips=("10.0.0.0/8",),
        callback_url=None,
        callback_secret_enc=None,
        callback_report_enabled=False,
        actor="integration",
        ip="127.0.0.1",
    )


@pytest.mark.asyncio
async def test_pepper_bound_key_survives_data_hmac_rotation_and_legacy_sha256(
    tmp_path,
) -> None:
    database_url = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
    pepper_v1 = settings_with_secrets(tmp_path / "v1", api_key_pepper_key=b64(b"p"))
    hmac_rotated = settings_with_secrets(
        tmp_path / "hmac",
        data_hmac_key=keyring(2, {1: b64(b"h"), 2: b64(b"H")}),
        api_key_pepper_key=b64(b"p"),
    )
    pepper_rotated = settings_with_secrets(
        tmp_path / "pepper",
        api_key_pepper_key=keyring(2, {1: b64(b"p"), 2: b64(b"q")}),
    )
    missing_history = settings_with_secrets(
        tmp_path / "missing",
        api_key_pepper_key=b64(b"q"),
    )
    db_settings = cast(
        Any,
        SimpleNamespace(
            database_url=database_url,
            database_url_for=lambda _role: database_url,
        ),
    )
    engine = create_async_engine(database_url)
    repository = SqlAppRepository(db_settings)
    key_repository = SqlApiKeyRepository(db_settings)
    nonce = uuid4().hex
    # 有效的已登记密钥与停用占位记录可能前缀相同，不能仅依靠前缀判断。
    modern_key = f"revoked0-{nonce}-with-enough-entropy"
    legacy_key = f"legacy-{nonce}-with-enough-entropy"
    rotated_key = f"rotated-{nonce}-with-enough-entropy"
    issued_v1 = issue_api_key_record(modern_key, settings=pepper_v1)
    issued_v2 = issue_api_key_record(rotated_key, settings=pepper_rotated)
    assert issued_v1.pepper_version == 1
    assert issued_v2.pepper_version == 2
    app_ids: list[int] = []
    now = datetime.now(UTC).replace(second=0, microsecond=0)

    try:
        app_id = await _insert_app(
            repository,
            key=modern_key,
            digest=issued_v1.digest,
            version=issued_v1.pepper_version,
            name=f"pepper-{nonce}",
        )
        app_ids.append(app_id)
        async with engine.connect() as connection:
            row = (
                (
                    await connection.execute(
                        text(
                            """
                        SELECT api_key_hash_version, api_key_prev_hash_version
                        FROM app WHERE id=:app_id
                        """
                        ),
                        {"app_id": app_id},
                    )
                )
                .mappings()
                .one()
            )
        assert row["api_key_hash_version"] == 1
        assert row["api_key_prev_hash_version"] is None

        hmac_auth = ApiKeyAuthenticator(key_repository, settings=hmac_rotated)
        assert (await hmac_auth.authenticate(modern_key)).app_id == app_id
        current = await repository.get(app_id)
        assert current and current["api_key_prefix"] == modern_key[:8]

        await authorized_app_write(
            repository,
            "rotate_key",
            app_id,
            api_key_hash=issued_v2.digest,
            api_key_prefix=rotated_key[:8],
            api_key_hash_version=issued_v2.pepper_version,
            old_key_expires_at=now + timedelta(hours=72),
            actor="integration",
            ip="127.0.0.1",
        )
        pepper_auth = ApiKeyAuthenticator(key_repository, settings=pepper_rotated)
        assert (await pepper_auth.authenticate(modern_key)).app_id == app_id
        assert (await pepper_auth.authenticate(rotated_key)).app_id == app_id
        grace = await repository.get(app_id)
        assert grace and grace["old_key_prefix"] == modern_key[:8]
        assert grace["old_key_expires_at"] == now + timedelta(hours=72)

        await authorized_app_write(
            repository, "revoke_old_key", app_id, actor="integration", ip="127.0.0.1"
        )
        with pytest.raises(InvalidApiKey):
            await pepper_auth.authenticate(modern_key)

        legacy_id = await _insert_app(
            repository,
            key=legacy_key,
            digest=hashlib.sha256(legacy_key.encode()).hexdigest(),
            version=None,
            name=f"legacy-{nonce}",
            algorithm="legacy_sha256",
        )
        app_ids.append(legacy_id)
        assert (await pepper_auth.authenticate(legacy_key)).app_id == legacy_id

        unclassified_key = f"unclass-{nonce}-with-enough-entropy"
        unclassified_id = await _insert_app(
            repository,
            key=unclassified_key,
            digest=hashlib.sha256(unclassified_key.encode()).hexdigest(),
            version=None,
            name=f"unclass-{nonce}",
            algorithm=None,
        )
        app_ids.append(unclassified_id)
        with pytest.raises(InvalidApiKey):
            await pepper_auth.authenticate(unclassified_key)

        await ApiKeyPepperReferenceCheck(_ReferenceSettings(pepper_rotated, database_url))()
        with pytest.raises(RuntimeError, match="unavailable"):
            await ApiKeyPepperReferenceCheck(_ReferenceSettings(missing_history, database_url))()
    finally:
        async with engine.begin() as connection:
            if app_ids:
                await connection.execute(
                    text("DELETE FROM app WHERE name LIKE :prefix"),
                    {"prefix": f"%{nonce}%"},
                )
        await engine.dispose()


@pytest.mark.asyncio
async def test_production_inventory_distinguishes_system_subject_from_both_app_key_slots(
    tmp_path,
) -> None:
    """内置计费主体不影响启动，业务应用当前及宽限期内的旧 Key 仍须分类。"""
    database_url = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
    settings = settings_with_secrets(tmp_path / "inventory", api_key_pepper_key=b64(b"p"))
    reference = cast(Any, _ReferenceSettings(settings, database_url))
    reference.is_production = True
    probe = ApiKeyPepperReferenceCheck(reference)
    engine = create_async_engine(database_url)
    repository = SqlAppRepository(SimpleNamespace(
        database_url=database_url, database_url_for=reference.database_url_for
    ))
    nonce = uuid4().hex
    key = f"unclassified-{nonce}-original"
    app_id = None
    try:
        async with engine.connect() as connection:
            assert await connection.scalar(text(
                "SELECT EXISTS (SELECT 1 FROM app WHERE usage_subject_kind='system_effect' "
                "AND status=1 AND api_key_hash_algorithm IS NULL)"
            ))
        await probe()
        app_id = await _insert_app(
            repository, key=key, digest=hashlib.sha256(key.encode()).hexdigest(),
            version=None, name=f"inventory-{nonce}",
        )
        with pytest.raises(RuntimeError, match="unclassified api key"):
            await probe()
        replacement = f"rotated-{nonce}-replacement"
        issued = issue_api_key_record(replacement, settings=settings)
        await authorized_app_write(
            repository, "rotate_key", app_id,
            api_key_hash=issued.digest, api_key_prefix=replacement[:8],
            api_key_hash_version=issued.pepper_version,
            old_key_expires_at=datetime.now(UTC) + timedelta(hours=24),
            actor="integration", ip="127.0.0.1",
        )
        with pytest.raises(RuntimeError, match="unclassified api key"):
            await probe()
        await authorized_app_write(
            repository, "revoke_old_key", app_id, actor="integration", ip="127.0.0.1"
        )
        await probe()
    finally:
        if app_id is not None:
            async with engine.begin() as connection:
                await connection.execute(text("DELETE FROM app WHERE id=:id"), {"id": app_id})
        await engine.dispose()


@pytest.mark.asyncio
async def test_unclassified_sha256_digest_requires_deploy_inventory(
    tmp_path,
) -> None:
    database_url = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
    settings = settings_with_secrets(
        tmp_path / "legacy",
        api_key_pepper_key=b64(b"p"),
    )
    db_settings = cast(
        Any,
        SimpleNamespace(
            database_url=database_url,
            database_url_for=lambda _role: database_url,
        ),
    )
    engine = create_async_engine(database_url)
    repository = SqlAppRepository(db_settings)
    key_repository = SqlApiKeyRepository(db_settings)
    nonce = uuid4().hex
    key = f"sha256-{nonce}-with-enough-entropy"
    digest = hashlib.sha256(key.encode()).hexdigest()
    app_id = await _insert_app(
        repository,
        key=key,
        digest=digest,
        version=None,
        name="sha-" + nonce.translate(str.maketrans("0123456789", "ghijklmnop")),
        algorithm=None,
    )
    try:
        with pytest.raises(InvalidApiKey):
            await ApiKeyAuthenticator(key_repository, settings=settings).authenticate(key)
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    UPDATE sys_config
                       SET value='legacy_sha256'
                     WHERE key='api_key_unclassified_algorithms'
                    """
                )
            )
        auth = ApiKeyAuthenticator(key_repository, settings=settings)
        assert (await auth.authenticate(key)).app_id == app_id
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    UPDATE sys_config
                       SET value=''
                     WHERE key='api_key_unclassified_algorithms'
                    """
                )
            )
        # 已认证的旧摘要已迁移为独立 pepper，清空旧清单不能撤销这次迁移。
        migrated = await ApiKeyAuthenticator(key_repository, settings=settings).authenticate(key)
        assert migrated.app_id == app_id
        async with engine.connect() as connection:
            assert (
                await connection.scalar(
                    text("SELECT api_key_hash_algorithm FROM app WHERE id=:id"), {"id": app_id}
                )
                == "api_pepper"
            )
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                text("DELETE FROM app WHERE id=:app_id"),
                {"app_id": app_id},
            )
            await connection.execute(
                text(
                    """
                    UPDATE sys_config
                       SET value=''
                     WHERE key='api_key_unclassified_algorithms'
                    """
                )
            )
        await engine.dispose()
