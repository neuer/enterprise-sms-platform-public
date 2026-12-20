from __future__ import annotations

from typing import Any

import pytest

import app.services.sign_repository as sign_repository_module
import app.services.template_repository as template_repository_module
import app.services.vendor_review_repository as review_repository_module
from app.core.auth.accounts import SecurityPrincipal
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.services.sign_management import SignStateConflict
from app.services.sign_repository import SqlSignRepository
from app.services.template_management import TemplateStateConflict
from app.services.template_repository import SqlTemplateRepository
from app.services.vendor_review import VendorStateUpdate
from tests.support.fake_db import FakeConnection, FakeEngine, FakeResult


@pytest.mark.parametrize(
    ("repository", "object_type"),
    (
        (SqlTemplateRepository(), "template"),
        (SqlSignRepository(), "sign"),
    ),
)
@pytest.mark.asyncio
async def test_automatic_approval_sync_audits_only_effective_transition(
    repository: SqlTemplateRepository | SqlSignRepository,
    object_type: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeConnection(
        [FakeResult(row={"id": 7, "vendor_state": "approved"}), FakeResult()]
    )
    monkeypatch.setattr(repository, "_engine", lambda: FakeEngine(connection))
    bindings: list[tuple[str, str]] = []

    async def bind_system(
        _connection: object, *, actor_name: str, action: str
    ) -> None:
        bindings.append((actor_name, action))

    monkeypatch.setattr(review_repository_module, "bind_connection_system_audit", bind_system)

    states: list[VendorStateUpdate] = (
        [
            (7, "21", 101, "approved", None),
            (8, "22", 102, "rejected", "vendor detail"),
        ]
        if object_type == "template"
        else [
            (7, "31", 201, "approved", None),
            (8, "32", 202, "rejected", "vendor detail"),
        ]
    )
    applied = await repository.apply_states(states)

    assert applied == 1
    assert bindings == [("vendor-state-sync", f"{object_type}_sync")]
    update_sql, update_params = connection.calls[0]
    assert "RETURNING t.id,t.vendor_state" in update_sql
    assert "ORDER BY t.id FOR UPDATE OF t" in update_sql
    assert "t.xmin::text::bigint=s.version" in update_sql
    assert f"t.vendor_{object_type}_id=s.vendor_id" in update_sql
    assert isinstance(update_params, dict)
    assert update_params["ids"] == [7, 8]
    assert update_params["vendor_ids"] == [row[1] for row in states]
    audit_sql, audit_params = connection.calls[1]
    assert "'vendor-state-sync','system','system'" in audit_sql
    assert audit_params == {
        "ids": [7],
        "states": ["approved"],
        "kind": object_type,
        "action": f"{object_type}_sync",
    }
    assert "vendor detail" not in str(audit_params)


@pytest.mark.asyncio
async def test_template_sync_sql_allows_rejected_and_skips_exact_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeConnection([FakeResult(None)])
    repository = SqlTemplateRepository()
    monkeypatch.setattr(repository, "_engine", lambda: FakeEngine(connection))
    bindings: list[tuple[str, str]] = []

    async def bind_system(
        _connection: object, *, actor_name: str, action: str
    ) -> None:
        bindings.append((actor_name, action))

    monkeypatch.setattr(
        review_repository_module,
        "bind_connection_system_audit",
        bind_system,
    )

    applied = await repository.apply_states([(7, "21", 77, "rejected", "材料不足")])

    assert applied == 0
    update_sql = connection.calls[0][0]
    assert "('pending','approved','rejected')" in update_sql
    assert "vendor_template_id=s.vendor_id" in update_sql
    assert "xmin::text::bigint=s.version" in update_sql
    assert "vendor_state IS DISTINCT FROM s.state" in update_sql
    assert "vendor_reject_reason IS DISTINCT FROM s.reason" in update_sql
    assert isinstance(connection.calls[0][1], dict)
    assert connection.calls[0][1]["vendor_ids"] == ["21"]
    assert connection.calls[0][1]["versions"] == [77]
    assert bindings == []


@pytest.mark.asyncio
async def test_template_sync_drops_old_vendor_result_after_rebind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧厂商编号返回结果时，新编号已绑定则 CAS 不更新也不审计。"""

    connection = FakeConnection([FakeResult(None)])
    repository = SqlTemplateRepository()
    monkeypatch.setattr(repository, "_engine", lambda: FakeEngine(connection))
    bindings: list[tuple[str, str]] = []

    async def bind_system(
        _connection: object, *, actor_name: str, action: str
    ) -> None:
        bindings.append((actor_name, action))

    monkeypatch.setattr(
        review_repository_module,
        "bind_connection_system_audit",
        bind_system,
    )

    applied = await repository.apply_states([(7, "21", 77, "approved", None)])

    assert applied == 0
    update_sql, params = connection.calls[0]
    assert "vendor_template_id=s.vendor_id" in update_sql
    assert "xmin::text::bigint=s.version" in update_sql
    assert isinstance(params, dict)
    assert params["vendor_ids"] == ["21"]
    assert params["versions"] == [77]
    assert bindings == []


@pytest.mark.asyncio
async def test_sync_rejects_duplicate_local_ids_before_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeConnection()
    repository = SqlSignRepository()
    monkeypatch.setattr(repository, "_engine", lambda: FakeEngine(connection))
    with pytest.raises(ValueError, match="duplicate local"):
        await repository.apply_states([
            (7, "21", 77, "approved", None),
            (7, "21", 77, "rejected", "材料不足"),
        ])
    assert connection.calls == []


@pytest.mark.asyncio
async def test_rejected_sign_update_is_blocked_when_referenced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeConnection([FakeResult(None)])
    repository = SqlSignRepository()
    monkeypatch.setattr(repository, "_engine", lambda: FakeEngine(connection))

    updated = await repository.update(7, name="新签名", actor="admin01")

    assert updated is None
    update_sql = connection.calls[0][0]
    assert "FROM app a" in update_sql
    assert "a.default_sign IN (s.name,'【' || s.name || '】')" in update_sql
    assert "FROM sms_batch b" in update_sql


@pytest.mark.asyncio
async def test_rejected_sign_delete_matches_plain_and_formatted_app_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeConnection([FakeResult("青鸾"), FakeResult(None)])
    repository = SqlSignRepository()
    monkeypatch.setattr(repository, "_engine", lambda: FakeEngine(connection))

    assert await repository.delete(7, actor="admin01") is False

    delete_sql = connection.calls[1][0]
    assert "a.default_sign IN (s.name,'【' || s.name || '】')" in delete_sql


@pytest.mark.asyncio
async def test_template_binding_rejects_duplicate_vendor_id_before_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeConnection([FakeResult(), FakeResult(8)])
    repository = SqlTemplateRepository()
    monkeypatch.setattr(repository, "_engine", lambda: FakeEngine(connection))

    with pytest.raises(TemplateStateConflict, match="已关联"):
        await repository.apply_binding(7, "21")

    assert len(connection.calls) == 2
    assert "pg_advisory_xact_lock" in connection.calls[0][0]
    assert "SELECT id FROM sms_template" in connection.calls[1][0]


@pytest.mark.parametrize(
    ("repository", "object_type", "repository_module"),
    (
        (SqlTemplateRepository(), "template", template_repository_module),
        (SqlSignRepository(), "sign", sign_repository_module),
    ),
)
@pytest.mark.asyncio
async def test_vendor_binding_result_is_system_audited_without_vendor_id_in_payload(
    repository: SqlTemplateRepository | SqlSignRepository,
    object_type: str,
    repository_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeConnection(
        [FakeResult(), FakeResult(None), FakeResult(7), FakeResult()]
    )
    monkeypatch.setattr(repository, "_engine", lambda: FakeEngine(connection))
    bindings: list[tuple[str, str]] = []

    async def bind_system(
        _connection: object, *, actor_name: str, action: str
    ) -> None:
        bindings.append((actor_name, action))

    monkeypatch.setattr(repository_module, "bind_connection_system_audit", bind_system)

    applied = await repository.apply_binding(7, "private-vendor-reference")

    assert applied is True
    assert bindings == [("vendor-state-sync", f"{object_type}_sync")]
    assert "pg_advisory_xact_lock" in connection.calls[0][0]
    audit_sql, audit_params = connection.calls[3]
    assert "'vendor-state-sync','system','system'" in audit_sql
    assert audit_params == {"id": 7}
    assert "private-vendor-reference" not in audit_sql
    assert "private-vendor-reference" not in str(audit_params)


@pytest.mark.asyncio
async def test_existing_sign_adoption_is_cas_bound_and_system_audited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeConnection(
        [FakeResult(), FakeResult(None), FakeResult(7), FakeResult()]
    )
    repository = SqlSignRepository()
    monkeypatch.setattr(repository, "_engine", lambda: FakeEngine(connection))
    bindings: list[tuple[str, str]] = []

    async def bind_system(
        _connection: object, *, actor_name: str, action: str
    ) -> None:
        bindings.append((actor_name, action))

    monkeypatch.setattr(
        sign_repository_module,
        "bind_connection_system_audit",
        bind_system,
    )

    applied = await repository.adopt_existing(
        7,
        "112074",
        "approved",
        None,
    )

    assert applied is True
    assert bindings == [("vendor-state-sync", "sign_adopt")]
    assert "pg_advisory_xact_lock" in connection.calls[0][0]
    assert "vendor_sign_id=:vendor_sign_id" in connection.calls[2][0]
    assert "vendor_state='pending'" in connection.calls[2][0]
    audit_sql, audit_params = connection.calls[3]
    assert "'sign_adopt'" in audit_sql
    assert audit_params == {
        "id": 7,
        "vendor_state": "approved",
        "vendor_sign_id": "112074",
    }
    assert "vendor_sign_id" in audit_sql


@pytest.mark.asyncio
async def test_existing_vendor_sign_id_cannot_be_adopted_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeConnection([FakeResult(), FakeResult(8)])
    repository = SqlSignRepository()
    monkeypatch.setattr(repository, "_engine", lambda: FakeEngine(connection))

    with pytest.raises(SignStateConflict, match="其他本地签名"):
        await repository.adopt_existing(7, "112074", "approved", None)

    assert len(connection.calls) == 2


@pytest.mark.parametrize(
    ("repository", "action"),
    (
        (SqlTemplateRepository(), "template_sync"),
        (SqlSignRepository(), "sign_sync"),
    ),
)
@pytest.mark.asyncio
async def test_manual_approval_sync_uses_stable_human_attribution(
    repository: SqlTemplateRepository | SqlSignRepository,
    action: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeConnection(
        [FakeResult(row={"id": 9, "vendor_state": "rejected"}), FakeResult()]
    )
    monkeypatch.setattr(repository, "_engine", lambda: FakeEngine(connection))
    principal = SecurityPrincipal(3, 4, "admin01", "平台部", "admin")

    with audit_principal_scope(principal), correlation_scope():
        states: list[VendorStateUpdate] = (
            [(9, "21", 90, "rejected", "材料不足")]
            if action == "template_sync"
            else [(9, "31", 90, "rejected", "材料不足")]
        )
        applied = await repository.apply_states(states)

    assert applied == 1
    audit_sql, audit_params = connection.calls[1]
    assert "INSERT INTO audit_log" in audit_sql
    assert isinstance(audit_params, dict)
    assert audit_params["subject_kind"] == "human"
    assert audit_params["account_id"] == 3
    assert audit_params["identity_id"] == 4
    assert audit_params["action"] == action
    assert audit_params["after"] == '{"vendor_state": "rejected"}'
    assert "材料不足" not in str(audit_params)
