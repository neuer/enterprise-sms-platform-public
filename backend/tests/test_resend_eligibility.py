"""回执未到齐不能消耗唯一重发；未覆盖号码必须走显式补发。

审计动作：resend_supplement_preview、resend_supplement_confirm。
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest

from app.core.sensitive_text import reject_phone_business_id
from app.services.batch_query import BatchAccessScope
from app.services.idempotency import resend_supplement_biz_id
from app.services.resend_eligibility import (
    ResendBlocked,
    decide_resend,
    reject_open_receipts,
)
from app.services.resend_supplement import ResendSupplementService
from tests.support.fake_db import FakeConnection, FakeEngine, FakeResult

INTENT = UUID("40000000-0000-4000-8000-000000000882")


def test_supplement_biz_id_preserves_accepted_legacy_key() -> None:
    assert resend_supplement_biz_id(INTENT) == INTENT.hex


@pytest.mark.parametrize(
    "value",
    [
        "a1234567-8901-4abc-8abc-abcdefabcdef",
        "44444444-4444-4444-8444-112345678900",
        "11111111-1111-4111-8111-111111111111",
    ],
)
def test_supplement_biz_id_avoids_phone_shape_without_losing_identity(value: str) -> None:
    """系统 UUID 经过确定性映射通过同一保护规则，外部原始键仍须拒绝。"""
    intent_id = UUID(value)
    with pytest.raises(ValueError, match="不得包含手机号"):
        reject_phone_business_id(intent_id.hex, field_name="biz_id")
    biz_id = resend_supplement_biz_id(intent_id)
    reject_phone_business_id(biz_id, field_name="biz_id")
    assert len(biz_id) == 32 and "g" in biz_id
    assert biz_id.replace("g", "1") == intent_id.hex
    assert resend_supplement_biz_id(intent_id) == biz_id


def test_open_receipts_block_the_only_ordinary_resend() -> None:
    blocked = decide_resend(
        status="sending",
        active=1,
        failed=1,
        covered=0,
        child_batch_no=None,
        needs_review=False,
    )
    ready = decide_resend(
        status="completed",
        active=0,
        failed=2,
        covered=0,
        child_batch_no=None,
        needs_review=False,
    )
    partial = decide_resend(
        status="completed",
        active=0,
        failed=2,
        covered=1,
        child_batch_no="CHILD-1",
        needs_review=False,
    )

    assert blocked.can_resend_failed is False
    assert blocked.block_reason == "receipts_pending"
    assert ready.can_resend_failed is True and ready.uncovered_failed == 2
    assert partial.block_reason == "supplement_required"
    assert partial.covered_failed == 1 and partial.uncovered_failed == 1


@pytest.mark.asyncio
async def test_locked_source_rejects_pending_receipts_before_any_child() -> None:
    connection = FakeConnection([FakeResult(scalar=1)])
    with pytest.raises(ResendBlocked) as blocked:
        await reject_open_receipts(connection, 8, "completed")
    assert blocked.value.reason == "receipts_pending"
    assert "pending" in connection.calls[0][0] and "sent" in connection.calls[0][0]


@pytest.mark.asyncio
async def test_stale_supplement_releases_members_without_sending() -> None:
    accepted: list[object] = []

    def handle(sql: str, _params: object) -> FakeResult:
        if "claim_state='frozen'" in sql and "SELECT" in sql:
            return FakeResult(
                rows=[
                    {
                        "id": 3,
                        "created_at": datetime(2026, 7, 12, tzinfo=UTC),
                        "status": "delivered",
                        "phone_enc": b"",
                        "phone_hmac": "a" * 64,
                        "key_version": 1,
                    }
                ]
            )
        if "FOR UPDATE OF b" in sql:
            return FakeResult(
                rows=[
                    {
                        "id": 8,
                        "batch_no": "SOURCE-1",
                        "category": "notice",
                        "channel": "web",
                        "dept": "平台部",
                        "send_content_enc": b"unused",
                        "sign_name": None,
                        "consent_confirmed": False,
                        "is_test": False,
                    }
                ]
            )
        if "FROM sms_resend_supplement\n" in sql and "FOR UPDATE" in sql:
            return FakeResult(
                rows=[{"id": INTENT, "state": "preview", "child_batch_id": None}]
            )
        return FakeResult()

    connection = FakeConnection(handler=handle)
    service = ResendSupplementService(crypto=None)  # type: ignore[arg-type]
    service._engine = lambda: FakeEngine(connection)  # type: ignore[method-assign]

    async def accept(request: object) -> object:
        accepted.append(request)
        raise AssertionError("stale preview must not send")

    with pytest.raises(ResendBlocked) as blocked:
        await service.confirm(
            "SOURCE-1",
            INTENT,
            BatchAccessScope(dept="平台部"),
            actor=None,
            accept=accept,
        )
    assert blocked.value.reason == "preview_stale"
    assert accepted == []
    assert any("claim_state='released'" in sql for sql, _ in connection.calls)


@pytest.mark.parametrize("status", ["cancelled", "rejected", "expired"])
def test_unsent_terminal_source_does_not_wait_for_receipts(status: str) -> None:
    result = decide_resend(
        status=status,
        active=1,
        failed=0,
        covered=0,
        child_batch_no=None,
        needs_review=False,
    )
    assert not result.can_resend_failed
    assert result.block_reason == "source_terminated"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["cancelled", "rejected", "expired"])
async def test_locked_unsent_terminal_source_rejects_without_query(status: str) -> None:
    connection = FakeConnection([FakeResult(scalar=1)])
    with pytest.raises(ResendBlocked) as blocked:
        await reject_open_receipts(connection, 1, status)
    assert blocked.value.reason == "source_terminated"
    assert connection.calls == []
