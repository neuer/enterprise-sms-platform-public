from __future__ import annotations

import inspect

import pytest

import app.services.pipeline_repository as pipeline_repository_module
from app.core.auth.accounts import SecurityPrincipal
from app.services.batch_query import BatchAccessScope
from app.services.crypto import CryptoService, EncryptionContext
from app.services.resend import (
    EncryptedFailedPhone,
    NoFailedRecipients,
    ResendService,
    ResendSource,
)
from app.services.resend_eligibility import ResendBlocked
from tests.support.crypto_fixtures import make_crypto


def bound_content(service: CryptoService, batch_no: str, content: str) -> bytes:
    return service.encrypt_bound_packed_text(
        content,
        EncryptionContext(
            domain="sms-content",
            table="sms_batch",
            column="send_content_enc",
            object_id=batch_no,
        ),
    )


class FakeRepository:
    def __init__(self, source: ResendSource) -> None:
        self.source = source
        self.calls: list[tuple[str, BatchAccessScope]] = []

    async def load(self, batch_no: str, scope: BatchAccessScope) -> ResendSource:
        self.calls.append((batch_no, scope))
        return self.source

    async def existing_result(
        self, batch_no: str, scope: BatchAccessScope, channel: str
    ) -> None:
        return None


@pytest.mark.asyncio
async def test_resend_decrypts_failed_phones_in_memory_and_preserves_controls() -> None:
    service = make_crypto(b"r")
    protected = service.protect_phone("13800138000")
    repository = FakeRepository(
        ResendSource(
            batch_no="original-1",
            dept="市场部",
            category="notice",
            channel="web",
            send_content_enc=bound_content(service, "original-1", "维护通知"),
            sign_name="【青鸾】",
            is_test=False,
            failed_phones=(
                EncryptedFailedPhone(
                    protected.phone_enc,
                    protected.phone_hmac,
                    protected.key_version,
                ),
            ),
        )
    )

    actor = SecurityPrincipal(2, 20, "operator01", "市场部", "operator")
    request = await ResendService(repository, service).build_request(
        "original-1",
        BatchAccessScope(dept="市场部"),
        actor=actor,
    )

    assert request.mobiles == ("13800138000",)
    assert request.content == "维护通知"
    assert request.category == "notice" and request.channel == "web"
    assert request.sign_name == "【青鸾】"
    assert request.actor == actor
    assert request.resend_of == "original-1"
    assert request.resend_dept == "市场部"
    assert request.biz_id == "failed-recipients-v1" and request.scheduled_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("category", "is_test"), [("notice", True), ("market", False)])
async def test_retired_send_is_blocked_before_decryption(category: str, is_test: bool) -> None:
    source = ResendSource(
        batch_no="legacy", dept="平台部", category=category, channel="web",
        send_content_enc=b"unreadable", sign_name=None, is_test=is_test,
        failed_phones=(EncryptedFailedPhone(b"unreadable", "a" * 64, 1),),
    )
    with pytest.raises(ResendBlocked) as blocked:
        await ResendService(FakeRepository(source), make_crypto(b"r")).build_request(
            "legacy", BatchAccessScope(dept="平台部")
        )
    assert blocked.value.reason == "send_type_retired"


@pytest.mark.asyncio
async def test_resend_rejects_source_without_failed_recipient() -> None:
    service = make_crypto(b"r")
    repository = FakeRepository(
        ResendSource(
            batch_no="original-1",
            dept="平台部",
            category="notice",
            channel="api",
            send_content_enc=bound_content(service, "original-1", "通知"),
            sign_name=None,
            is_test=False,
            failed_phones=(),
        )
    )
    with pytest.raises(NoFailedRecipients):
        await ResendService(repository, service).build_request(
            "original-1", BatchAccessScope(app_id=7)
        )


def test_optional_resend_reference_has_explicit_asyncpg_type() -> None:
    source = inspect.getsource(pipeline_repository_module._insert_batch_and_bind_reservations)
    assert "batch_no=CAST(:resend_of AS char(32))" in source
    assert ":resend_of IS NULL" not in source


def test_idempotency_fingerprint_and_scheduled_retention_are_persisted() -> None:
    source = inspect.getsource(pipeline_repository_module._commit_idempotency_record)
    assert "request_hash" in source
    assert "COALESCE((CAST(:scheduled_at AS timestamptz) + interval '7 days')," in source
    assert "now() + interval '24 hours')" in source
    assert "scope_kind" in source and "scope_id" in source
