from __future__ import annotations

import inspect
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.core.apikey import SqlApiKeyRepository
from app.core.auth.accounts import UncertainEffectPrincipal
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.services.crypto import CryptoService, EncryptionContext
from app.services.pipeline import SendPipeline
from app.services.usage_subject import SYSTEM_UNCERTAIN_RESEND_APP_NAME
from tests.integration.audit_fixtures import _create_admin
from tests.integration.uncertain_web_fixtures import (
    UNCERTAIN_WEB_POSTGRES_MARK,
    BoundResolution,
)
from tests.integration.uncertain_web_fixtures import (
    resend_env as resend_env,
)

pytestmark = UNCERTAIN_WEB_POSTGRES_MARK


async def _insert_api_app(engine: Any, nonce: str, *, status: int = 1) -> int:
    async with engine.begin() as connection:
        return int(
            (
                await connection.execute(
                    text(
                        """
                        INSERT INTO app(
                          name,dept,api_key_hash,api_key_prefix,
                          allowed_categories,daily_quota,status,created_by
                        ) VALUES(
                          :name,'平台部',:digest,:prefix,'notice',100,:status,'test'
                        ) RETURNING id
                        """
                    ),
                    {
                        "name": f"api-{nonce}",
                        "digest": "c" * 64,
                        "prefix": nonce[:8],
                        "status": status,
                    },
                )
            ).scalar_one()
        )


async def _seed_unknown_batch(
    engine: Any,
    crypto: CryptoService,
    *,
    channel: str,
    dept: str,
    app_id: int | None,
) -> tuple[int, int]:
    batch_no = uuid4().hex
    content = crypto.encrypt_bound_packed_text(
        "通知内容",
        EncryptionContext(
            domain="sms-content",
            table="sms_batch",
            column="send_content_enc",
            object_id=batch_no,
        ),
    )
    display = crypto.encrypt_bound_packed_text(
        "通知内容",
        EncryptionContext(
            domain="sms-display-content",
            table="sms_batch",
            column="display_content_enc",
            object_id=batch_no,
        ),
    )
    phone = crypto.protect_phone("13800138000")
    custom_id = uuid4().hex
    async with engine.begin() as connection:
        batch_id = int(
            (
                await connection.execute(
                    text(
                        """
                        INSERT INTO sms_batch(
                          batch_no,category,channel,app_id,creator,dept,content,
                          display_content_enc,send_content_enc,segments,quota_cost,
                          status,total,unknown_cnt
                        ) VALUES(
                          :batch_no,'notice',:channel,:app_id,'ops',:dept,
                          '[encrypted]',:display,:content,1,1,'completed_unknown',1,1
                        ) RETURNING id
                        """
                    ),
                    {
                        "batch_no": batch_no,
                        "channel": channel,
                        "app_id": app_id,
                        "dept": dept,
                        "display": display,
                        "content": content,
                    },
                )
            ).scalar_one()
        )
        chunk_id = int(
            (
                await connection.execute(
                    text(
                        """
                        INSERT INTO sms_chunk(
                          batch_id,chunk_no,custom_id,phone_count,status
                        ) VALUES(:batch_id,1,:custom_id,1,'unknown_terminal')
                        RETURNING id
                        """
                    ),
                    {"batch_id": batch_id, "custom_id": custom_id},
                )
            ).scalar_one()
        )
        await connection.execute(
            text(
                """
                INSERT INTO sms_message(
                  batch_id,chunk_id,phone_enc,phone_hmac,phone_mask,key_version,status
                ) VALUES(
                  :batch_id,:chunk_id,:phone_enc,:phone_hmac,:phone_mask,:key_version,
                  'unknown'
                )
                """
            ),
            {
                "batch_id": batch_id,
                "chunk_id": chunk_id,
                "phone_enc": phone.phone_enc,
                "phone_hmac": phone.phone_hmac,
                "phone_mask": phone.phone_mask,
                "key_version": phone.key_version,
            },
        )
    return batch_id, chunk_id


def _effect_actor(resolution: Any) -> UncertainEffectPrincipal:
    return UncertainEffectPrincipal(
        resolution.id,
        resolution.proposer_account_id,
        int(resolution.confirmer_account_id),
        resolution.effect_generation,
        str(resolution.source_dept),
    )


@pytest.mark.asyncio
async def test_web_unknown_resend_creates_system_subject_child(
    resend_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proposer = await _create_admin(resend_env.engine, f"p-{uuid4().hex[:8]}")
    confirmer = await _create_admin(resend_env.engine, f"c-{uuid4().hex[:8]}")
    _batch_id, chunk_id = await _seed_unknown_batch(
        resend_env.engine,
        resend_env.crypto,
        channel="web",
        dept="运营一部",
        app_id=None,
    )
    service = BoundResolution(resend_env.crypto, resend_env.engine)

    async def fake_pipeline(
        *,
        dept: str,
        include_acceptance_limiter: bool = False,
        settings: object = None,
    ) -> SendPipeline:
        del dept, include_acceptance_limiter, settings
        return resend_env.pipeline

    monkeypatch.setattr("app.services.pipeline.factory.build_send_pipeline", fake_pipeline)
    proposed = await service.propose(chunk_id, "resend_new_batch", proposer)
    confirmed = await service.confirm(proposed.id, confirmer)
    assert confirmed.source_dept == "运营一部"
    with audit_principal_scope(_effect_actor(confirmed)), correlation_scope(uuid4()):
        closed = await service.apply_effect(proposed.id)
    assert closed.state == "closed"
    async with resend_env.engine.connect() as connection:
        child = (
            await connection.execute(
                text(
                    """
                    SELECT b.id,b.app_id,b.dept,b.channel,r.subject_kind,r.app_id usage_app
                    FROM sms_uncertain_child c
                    JOIN sms_batch b ON b.id=c.child_batch_id
                    JOIN usage_reservation r ON r.id=b.usage_reservation_id
                    WHERE c.resolution_id=:id
                    """
                ),
                {"id": proposed.id},
            )
        ).mappings().one()
        system_app = int(
            (
                await connection.execute(
                    text("SELECT id FROM app WHERE name=:name"),
                    {"name": SYSTEM_UNCERTAIN_RESEND_APP_NAME},
                )
            ).scalar_one()
        )
    assert int(child["app_id"]) == system_app
    assert int(child["app_id"]) >= 1
    assert str(child["dept"]) == "运营一部"
    assert str(child["subject_kind"]) == "system_effect"
    assert int(child["usage_app"]) == system_app
    assert str(child["channel"]) == "web"
    with audit_principal_scope(_effect_actor(confirmed)), correlation_scope(uuid4()):
        again = await service.apply_effect(proposed.id)
    assert again.child_batch_id == int(child["id"])


@pytest.mark.asyncio
async def test_api_unknown_resend_uses_source_app(
    resend_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nonce = uuid4().hex[:8]
    app_id = await _insert_api_app(resend_env.engine, nonce)
    proposer = await _create_admin(resend_env.engine, f"ap-{nonce}")
    confirmer = await _create_admin(resend_env.engine, f"ac-{nonce}")
    _batch_id, chunk_id = await _seed_unknown_batch(
        resend_env.engine,
        resend_env.crypto,
        channel="api",
        dept="平台部",
        app_id=app_id,
    )
    service = BoundResolution(resend_env.crypto, resend_env.engine)

    async def fake_pipeline(
        *,
        dept: str,
        include_acceptance_limiter: bool = False,
        settings: object = None,
    ) -> SendPipeline:
        del dept, include_acceptance_limiter, settings
        return resend_env.pipeline

    monkeypatch.setattr("app.services.pipeline.factory.build_send_pipeline", fake_pipeline)
    proposed = await service.propose(chunk_id, "resend_new_batch", proposer)
    confirmed = await service.confirm(proposed.id, confirmer)
    with audit_principal_scope(_effect_actor(confirmed)), correlation_scope(uuid4()):
        closed = await service.apply_effect(proposed.id)
    assert closed.state == "closed"
    async with resend_env.engine.connect() as connection:
        child = (
            await connection.execute(
                text(
                    """
                    SELECT b.app_id,r.subject_kind,r.dept
                    FROM sms_uncertain_child c
                    JOIN sms_batch b ON b.id=c.child_batch_id
                    JOIN usage_reservation r ON r.id=b.usage_reservation_id
                    WHERE c.resolution_id=:id
                    """
                ),
                {"id": proposed.id},
            )
        ).mappings().one()
    assert int(child["app_id"]) == app_id
    assert str(child["subject_kind"]) == "api_app"
    assert str(child["dept"]) == "平台部"


@pytest.mark.asyncio
async def test_disabled_source_app_enters_manual_intervention(
    resend_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nonce = uuid4().hex[:8]
    app_id = await _insert_api_app(resend_env.engine, nonce)
    proposer = await _create_admin(resend_env.engine, f"dp-{nonce}")
    confirmer = await _create_admin(resend_env.engine, f"dc-{nonce}")
    _batch_id, chunk_id = await _seed_unknown_batch(
        resend_env.engine,
        resend_env.crypto,
        channel="api",
        dept="平台部",
        app_id=app_id,
    )
    service = BoundResolution(resend_env.crypto, resend_env.engine)
    proposed = await service.propose(chunk_id, "resend_new_batch", proposer)
    await service.confirm(proposed.id, confirmer)
    async with resend_env.engine.begin() as connection:
        await connection.execute(
            text("UPDATE app SET status=0 WHERE id=:id"),
            {"id": app_id},
        )

    async def fake_pipeline(
        *,
        dept: str,
        include_acceptance_limiter: bool = False,
        settings: object = None,
    ) -> SendPipeline:
        del dept, include_acceptance_limiter, settings
        raise AssertionError("disabled source app must not call pipeline")

    monkeypatch.setattr("app.services.pipeline.factory.build_send_pipeline", fake_pipeline)
    with pytest.raises(Exception, match="源应用不可用"):
        await service.apply_effect(proposed.id)
    async with resend_env.engine.connect() as connection:
        state = (
            await connection.execute(
                text("SELECT state,effect_error FROM sms_uncertain_resolution WHERE id=:id"),
                {"id": proposed.id},
            )
        ).mappings().one()
    assert str(state["state"]) == "manual_intervention_required"
    assert str(state["effect_error"]) == "source_app_invalid"


@pytest.mark.asyncio
async def test_web_resolution_without_dept_stays_manual(resend_env: Any) -> None:
    nonce = uuid4().hex[:8]
    proposer = await _create_admin(resend_env.engine, f"wp-{nonce}")
    confirmer = await _create_admin(resend_env.engine, f"wc-{nonce}")
    _batch_id, chunk_id = await _seed_unknown_batch(
        resend_env.engine,
        resend_env.crypto,
        channel="web",
        dept="运营一部",
        app_id=None,
    )
    service = BoundResolution(resend_env.crypto, resend_env.engine)
    proposed = await service.propose(chunk_id, "resend_new_batch", proposer)
    async with resend_env.engine.begin() as connection:
        await connection.execute(
            text("UPDATE sms_batch SET dept='' WHERE id=:id"),
            {"id": _batch_id},
        )
    with pytest.raises(Exception, match="source dept unavailable"):
        await service.confirm(proposed.id, confirmer)


@pytest.mark.asyncio
async def test_usage_ledger_rejects_negative_app_id(resend_env: Any) -> None:
    with pytest.raises(ValueError, match="invalid usage reservation"):
        await resend_env.ledger.start_reservation(
            request_key=f"acceptance:{uuid4()}",
            app_id=-1,
            dept="运营一部",
            category="notice",
            subject_kind="system_effect",
        )


def test_api_key_lookup_excludes_system_effect_apps() -> None:
    sql = inspect.getsource(SqlApiKeyRepository.find_candidates)
    assert "usage_subject_kind = 'api_app'" in sql
