from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.core.auth.accounts import SecurityPrincipal, UncertainEffectPrincipal
from app.services.outbox import OutboxEventSpec
from app.services.pipeline import SendRequest
from app.services.uncertain_resolution import (
    UncertainResolutionConflict,
    UncertainResolutionForbidden,
    UncertainResolutionService,
    _apply_not_accepted,
    _load_resend_context,
    _row,
)
from app.services.usage_subject import UsageSubject
from tests.support.fake_db import FakeConnection, FakeEngine, FakeResult

PROPOSER = SecurityPrincipal(1, 10, "admin01", "平台部", "admin")
CONFIRMER = SecurityPrincipal(2, 20, "admin02", "平台部", "admin")


def _connection(
    results: list[FakeResult], *, authorized: bool = True
) -> FakeConnection:
    remaining = list(results)

    def handle(statement: str, _params: object) -> FakeResult:
        sql = " ".join(statement.split())
        if "lock_business_authorization" in sql:
            return FakeResult(scalar=authorized)
        if "txid_current" in sql:
            return FakeResult({"database_user": "sms_accept", "txid": 1})
        if "set_config" in sql or "INSERT INTO audit_log" in sql:
            return FakeResult()
        if sql == "SELECT chunk_id,batch_id FROM sms_uncertain_resolution WHERE id=:id":
            return FakeResult({"chunk_id": 9, "batch_id": 3})
        if sql in {
            "SELECT id FROM sms_chunk WHERE id=:id FOR UPDATE",
            "SELECT id FROM sms_batch WHERE id=:id FOR UPDATE",
            "SELECT id FROM sms_uncertain_resolution WHERE id=:id FOR UPDATE",
        }:
            return FakeResult({"id": 1})
        assert remaining, f"FakeConnection results exhausted for SQL: {statement}"
        return remaining.pop(0)

    return FakeConnection(handler=handle)


def service(
    monkeypatch: pytest.MonkeyPatch, connection: FakeConnection
) -> UncertainResolutionService:
    item = UncertainResolutionService(object())  # type: ignore[arg-type]
    monkeypatch.setattr(item, "_engine", lambda: FakeEngine(connection))
    return item


def _resolution(
    *,
    state: str = "proposed",
    action: str = "keep_unknown",
    confirmer: int | None = None,
) -> dict[str, object]:
    return {
        "id": 4,
        "chunk_id": 9,
        "batch_id": 3,
        "action": action,
        "state": state,
        "proposer_account_id": 1,
        "confirmer_account_id": confirmer,
        "child_batch_id": None,
        "effect_generation": 1,
        "effect_error": None,
        "app_id": 7,
        "channel": "api",
        "category": "notice",
        "is_test": False,
        "source_app_id": 7,
        "source_channel": "api",
        "source_category": "notice",
        "source_dept": "平台部",
        "dept": "平台部",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("category", "is_test"), [("notice", True), ("market", False)])
async def test_legacy_resolution_allows_classification_but_blocks_new_batch(
    monkeypatch: pytest.MonkeyPatch, category: str, is_test: bool,
) -> None:
    chunk = {"id": 9, "batch_id": 3, "category": category, "is_test": is_test}
    resolution = {
        **_resolution(action="resend_new_batch"), "category": category, "is_test": is_test,
    }
    proposal = _connection([FakeResult(chunk)])
    with pytest.raises(UncertainResolutionConflict, match="不可重发"):
        await service(monkeypatch, proposal).propose(
            9, "resend_new_batch", PROPOSER, ip="192.0.2.10"
        )
    confirmation = _connection([FakeResult(resolution)])
    with pytest.raises(UncertainResolutionConflict, match="不可重发"):
        await service(monkeypatch, confirmation).confirm(4, CONFIRMER, ip="192.0.2.11")
    for connection in (proposal, confirmation):
        assert not any("INSERT INTO outbox_event" in sql for sql, _ in connection.calls)
    for action in ("confirm_accepted", "confirm_not_accepted", "keep_unknown"):
        connection = _connection([FakeResult(chunk), FakeResult({**resolution, "action": action})])
        row = await service(monkeypatch, connection).propose(9, action, PROPOSER, ip="192.0.2.10")
        assert row.action == action


@pytest.mark.asyncio
async def test_same_admin_cannot_confirm_own_proposal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _connection([FakeResult(_resolution())])

    with pytest.raises(UncertainResolutionConflict, match="确认人不能是提案人"):
        await service(monkeypatch, connection).confirm(4, PROPOSER, ip="192.0.2.10")

    assert not any(
        isinstance(params, dict) and params.get("action") == "uncertain_resolve_confirm"
        for _statement, params in connection.calls
    )


@pytest.mark.asyncio
async def test_second_admin_confirm_only_enqueues_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.uncertain_resolution as module
    import app.services.uncertain_resolution.decision as decision

    enqueued: list[OutboxEventSpec] = []

    async def fake_enqueue(_connection: object, spec: OutboxEventSpec) -> None:
        enqueued.append(spec)

    released: list[object] = []

    async def fake_release(*_args: object, **_kwargs: object) -> bool:
        released.append(_kwargs)
        return True

    monkeypatch.setattr(decision, "enqueue_outbox", fake_enqueue)
    monkeypatch.setattr(module, "request_usage_release_for_batch", fake_release)
    pending = {**_resolution(), "state": "effect_pending", "confirmer_account_id": 2}
    connection = _connection(
        [
            FakeResult(_resolution()),
            FakeResult(pending),
        ]
    )

    item = await service(monkeypatch, connection).confirm(4, CONFIRMER)

    assert item.state == "effect_pending"
    assert item.confirmer_account_id == 2
    assert released == []
    assert len(enqueued) == 1
    assert enqueued[0].task_name == "app.tasks.outbox.apply_uncertain_effect"
    assert enqueued[0].dedup_key == "uncertain.effect:4:1"
    sql = "\n".join(call[0] for call in connection.calls)
    assert "effect_pending" in sql
    assert "source_dept" in sql
    update = next(params for statement, params in connection.calls if "effect_pending" in statement)
    assert isinstance(update, dict)
    assert update["dept"] == "平台部"
    assert "SET status='pending'" not in sql
    audit = next(
        params
        for _statement, params in connection.calls
        if isinstance(params, dict) and params.get("action") == "uncertain_resolve_confirm"
    )
    assert audit["actor"] == CONFIRMER.login_name
    assert "phone" not in str(audit["before"]).casefold()
    assert "phone" not in str(audit["after"]).casefold()


@pytest.mark.asyncio
async def test_propose_requires_unknown_terminal_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _connection(
        [
            FakeResult({"id": 9, "batch_id": 3, "category": "notice", "is_test": False}),
            FakeResult(_resolution(action="confirm_accepted")),
        ]
    )

    item = await service(monkeypatch, connection).propose(
        9, "confirm_accepted", PROPOSER, ip="192.0.2.10"
    )

    sql = "\n".join(call[0] for call in connection.calls)
    assert "unknown_terminal" in sql
    assert item.action == "confirm_accepted"
    assert "SET status='pending'" not in sql
    audit = next(
        params
        for _statement, params in connection.calls
        if isinstance(params, dict) and params.get("action") == "uncertain_resolve_propose"
    )
    assert audit["object_id"] == 4
    assert "confirm_accepted" in str(audit["after"])


@pytest.mark.asyncio
async def test_second_propose_on_same_chunk_conflicts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _connection(
        [
            FakeResult({"id": 9, "batch_id": 3, "category": "notice", "is_test": False}),
            FakeResult(),
        ]
    )

    with pytest.raises(UncertainResolutionConflict, match="该分片已有处置单"):
        await service(monkeypatch, connection).propose(9, "keep_unknown", PROPOSER)

    assert not any(
        isinstance(params, dict) and params.get("action") == "uncertain_resolve_propose"
        for _statement, params in connection.calls
    )


@pytest.mark.asyncio
async def test_concurrent_confirm_is_rejected_after_first_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _connection(
        [FakeResult(_resolution(state="effect_pending", confirmer=2))]
    )

    with pytest.raises(UncertainResolutionConflict, match="处置单已确认"):
        await service(monkeypatch, connection).confirm(4, CONFIRMER)


@pytest.mark.asyncio
async def test_not_accepted_release_is_chunk_fact_and_batch_only_when_all_proven(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.uncertain_resolution as module

    reservation = "11111111-1111-1111-1111-111111111111"
    released: list[tuple[int, str]] = []

    async def locked(*_args: object) -> dict[str, object]:
        return {"usage_reservation_id": reservation, "actual_app_id": 7,
                "usage_state": "committed", **_resolution(action="confirm_not_accepted")}

    async def active(*_args: object) -> None:
        return None

    async def release(_connection: object, *, batch_id: int, event_id: str) -> bool:
        released.append((batch_id, event_id))
        return True

    monkeypatch.setattr(module, "_lock_not_accepted", locked)
    monkeypatch.setattr(module, "_require_active_dual_control", active)
    monkeypatch.setattr(module, "request_usage_release_for_batch", release)
    for eligible in (True, False):
        async def eligibility(*_args: object, result: bool = eligible) -> bool:
            return result

        monkeypatch.setattr(module, "_all_chunks_not_accepted", eligibility)
        connection = _connection([
            FakeResult({"reservation_id": reservation, "batch_id": 3, "app_id": 7,
                        "recipient_count": 10, "segment_count": 10, "request_count": 1}),
            FakeResult(), FakeResult(),
        ])
        await _apply_not_accepted(connection, resolution_id=4, chunk_id=9, batch_id=3)
        assert connection.calls[-1][1]["release_event_id"] == "resolution:4:not-accepted"
        assert connection.calls[-1][1]["effect_generation"] == 1
    assert released == [(3, f"usage:{reservation}:uncertain-unused")]


@pytest.mark.asyncio
async def test_resend_builds_resolution_scoped_biz_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeCrypto:
        active_version = 1

        def hmac_candidates(self, _phone: str) -> dict[int, str]:
            return {1: "a" * 64}

        def idempotency_fingerprint(self, *_args: object, **_kwargs: object) -> str:
            return "b" * 64

        def decrypt_phone(self, *_: object) -> str:
            return "13800138000"

        def decrypt_bound_packed_text(self, *_: object) -> str:
            return "通知内容"

    connection = _connection(
        [
            FakeResult(
                {
                    "batch_no": "BATCH-1",
                    "batch_id": 3,
                    "category": "notice",
                    "channel": "api",
                    "dept": "平台部",
                    "send_content_enc": b"cipher",
                    "sign_name": "青鸾",
                    "consent_confirmed": False,
                    "is_test": False,
                }
            ),
            FakeResult(
                {
                    "id": 1, "created_at": datetime.now(UTC),
                    "batch_id": 3, "chunk_id": 9, "status": "unknown",
                    "report_status": None, "report_time": None, "report_event_key": None,
                    "phone_enc": b"enc",
                    "phone_hmac": "a" * 64,
                    "key_version": 1,
                }
            ),
        ]
    )
    item = UncertainResolutionService(FakeCrypto())  # type: ignore[arg-type]
    usage = UsageSubject(
        kind="system_effect",
        app_id=88,
        dept="运营一部",
        category="notice",
        resolution_id=4,
        effect_generation=2,
    )
    request = await item._build_resend(
        connection,
        chunk_id=9,
        resolution_id=4,
        generation=2,
        actor=UncertainEffectPrincipal(
            resolution_id=4,
            proposer_account_id=1,
            confirmer_account_id=2,
            effect_generation=2,
            dept="运营一部",
        ),
        usage_subject=usage,
    )
    assert request.biz_id == "manual-resend:4:2"
    assert connection.calls[1][1] == {"chunk_id": 9, "batch_id": 3}
    assert request.resend_of is None
    assert request.mobiles == ("13800138000",)
    assert isinstance(request.actor, UncertainEffectPrincipal)
    assert request.actor.confirmer_account_id == 2
    assert request.actor.actor_account_id is None
    assert request.usage_subject == usage
    assert request.usage_subject.app_id != -1
    sql = "\n".join(call[0] for call in connection.calls)
    assert "SET status='pending'" not in sql
    assert "unknown_terminal" in sql


@pytest.mark.asyncio
async def test_confirm_without_source_dept_is_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _connection([FakeResult({**_resolution(), "dept": ""})])

    with pytest.raises(UncertainResolutionConflict, match="source dept unavailable"):
        await service(monkeypatch, connection).confirm(4, CONFIRMER)


@pytest.mark.asyncio
async def test_web_resend_context_uses_system_app_and_source_dept() -> None:
    current = _row(
        {
            **_resolution(
                state="applying",
                action="resend_new_batch",
                confirmer=2,
            ),
            "source_app_id": None,
            "source_channel": "web",
            "source_dept": "运营一部",
        }
    )
    connection = _connection(
        [
            FakeResult(
                rows=[
                    {"id": 1, "status": 1, "role": "admin"},
                    {"id": 2, "status": 1, "role": "admin"},
                ]
            ),
            FakeResult(
                {
                    "id": 88,
                    "name": "system-uncertain-resend",
                    "daily_quota": 10000,
                    "allowed_categories": "verify,notice,market",
                    "max_in_flight_chunks": 200,
                    "rate_limit_per_min": 60,
                    "blacklist_check": True,
                }
            ),
        ]
    )

    context, app_ctx = await _load_resend_context(connection, current)

    assert context.usage_subject.kind == "system_effect"
    assert context.usage_subject.app_id == 88
    assert context.usage_subject.dept == "运营一部"
    assert context.source_dept == "运营一部"
    assert app_ctx.app_id == 88
    assert app_ctx.dept == "运营一部"
    assert app_ctx.name == "system-uncertain-resend"


@pytest.mark.asyncio
async def test_api_resend_context_rejects_disabled_source_app() -> None:
    current = _row(
        {
            **_resolution(
                state="applying",
                action="resend_new_batch",
                confirmer=2,
            ),
            "source_channel": "api",
        }
    )
    connection = _connection(
        [
            FakeResult(
                rows=[
                    {"id": 1, "status": 1, "role": "admin"},
                    {"id": 2, "status": 1, "role": "admin"},
                ]
            ),
            FakeResult(
                {
                    "id": 7,
                    "name": "oa",
                    "dept": "平台部",
                    "allowed_categories": "notice",
                    "daily_quota": 100,
                    "status": 0,
                    "unlimited_quota_exempt_until": None,
                    "max_in_flight_chunks": 200,
                    "rate_limit_per_min": 60,
                    "blacklist_check": True,
                }
            ),
        ]
    )

    with pytest.raises(UncertainResolutionConflict, match="源应用不可用"):
        await _load_resend_context(connection, current)


def test_usage_subject_rejects_negative_app_id() -> None:
    with pytest.raises(ValueError, match="positive id"):
        UsageSubject(
            kind="system_effect",
            app_id=-1,
            dept="运营一部",
            category="notice",
            resolution_id=4,
            effect_generation=1,
        )


def test_pipeline_usage_subject_is_not_forgeable_from_http() -> None:
    from app.services.pipeline import SendPipeline

    usage = UsageSubject(
        kind="system_effect",
        app_id=88,
        dept="运营一部",
        category="notice",
        resolution_id=4,
        effect_generation=1,
    )
    with pytest.raises(ValueError, match="not forgeable"):
        SendPipeline._validate_usage_subject(
            SendRequest("notice", ["13800138000"], content="通知", usage_subject=usage)
        )
    with pytest.raises(ValueError, match="system resend requires usage subject"):
        SendPipeline._validate_usage_subject(
            SendRequest(
                "notice",
                ["13800138000"],
                content="通知",
                actor=UncertainEffectPrincipal(
                    resolution_id=4,
                    proposer_account_id=1,
                    confirmer_account_id=2,
                    effect_generation=1,
                    dept="运营一部",
                ),
            )
        )


def test_subject_errors_are_manual_and_unavailable_is_retryable() -> None:
    from app.services.uncertain_resolution import (
        _is_retryable_effect_error,
        _manual_effect_error,
    )

    assert _is_retryable_effect_error(UncertainResolutionConflict("源应用不可用")) is False
    assert _is_retryable_effect_error(ValueError("invalid usage reservation")) is False
    assert _is_retryable_effect_error(ConnectionError("redis down")) is True
    assert _manual_effect_error(UncertainResolutionConflict("处置 generation 已变化")) == (
        "generation_mismatch"
    )


@pytest.mark.asyncio
async def test_three_resolution_actions_record_proposer_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for action in ("confirm_accepted", "confirm_not_accepted", "resend_new_batch"):
        connection = _connection(
            [
                FakeResult({"id": 9, "batch_id": 3, "category": "notice", "is_test": False}),
                FakeResult(_resolution(action=action)),
            ]
        )
        item = await service(monkeypatch, connection).propose(
            9, action, PROPOSER, ip="192.0.2.11"
        )
        assert item.action == action
        audit = next(
            params
            for _statement, params in connection.calls
            if isinstance(params, dict) and params.get("action") == "uncertain_resolve_propose"
        )
        assert action in str(audit["after"])
        assert "phone" not in str(audit["before"]).casefold()
        assert "phone" not in str(audit["after"]).casefold()


@pytest.mark.asyncio
async def test_revoked_admin_is_rejected_before_resolution_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _connection(
        [FakeResult({"id": 9, "batch_id": 3})], authorized=False
    )

    with pytest.raises(UncertainResolutionForbidden):
        await service(monkeypatch, connection).propose(9, "keep_unknown", PROPOSER)

    sql = "\n".join(call[0] for call in connection.calls)
    assert "INSERT INTO sms_uncertain_resolution" not in sql
    assert "uncertain_resolve_propose" not in sql


@pytest.mark.asyncio
async def test_audit_failure_propagates_for_the_same_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.uncertain_resolution.decision as decision

    async def fail_audit(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(decision, "insert_audit", fail_audit)
    connection = _connection(
        [
            FakeResult({"id": 9, "batch_id": 3, "category": "notice", "is_test": False}),
            FakeResult(_resolution(action="keep_unknown")),
        ]
    )

    with pytest.raises(RuntimeError, match="audit unavailable"):
        await service(monkeypatch, connection).propose(9, "keep_unknown", PROPOSER)


def test_http_send_model_rejects_usage_subject() -> None:
    from pydantic import ValidationError

    from app.api.messages import SendRequestModel

    with pytest.raises(ValidationError):
        SendRequestModel.model_validate(
            {
                "category": "notice",
                "mobiles": ["13800138000"],
                "content": "通知",
                "biz_id": "http-forge-1",
                "usage_subject": {"kind": "system_effect", "app_id": 88},
            }
        )
