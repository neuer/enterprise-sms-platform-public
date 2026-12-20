from __future__ import annotations

from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

import app.api.replies as api
from app.core.auth.jwt import JwtClaims
from app.core.auth.runtime import get_auth_facade
from app.core.errors import (
    ApiError,
    api_error_handler,
    validation_error_handler,
)
from app.core.query_bounds import PAGE_MAX, SIGNED_BIGINT_MAX
from app.services.reply_query import ReplyItem, ReplyNotFound, ReplyPage


class FakeFacade:
    def __init__(self, role: str) -> None:
        self.role = role

    async def verify(self, token: str) -> JwtClaims:
        assert token == "jwt"
        return JwtClaims(
            account_id=2,
            identity_id=12,
            provider_code="local",
            login_name="operator01",
            display_name="操作员",
            dept="研发部",
            role=self.role,  # type: ignore[arg-type]
        )


class FakeService:
    def __init__(self, *, missing: bool = False) -> None:
        self.missing = missing
        self.list_calls: list[dict[str, object]] = []
        self.optout_calls: list[dict[str, object]] = []

    async def list_page(self, **values: object) -> ReplyPage:
        self.list_calls.append(values)
        return ReplyPage(
            1,
            (
                ReplyItem(
                    5,
                    "138****8000",
                    "TD",
                    "BATCH-1",
                    datetime.fromisoformat("2026-07-12T08:00:00+08:00"),
                    False,
                ),
            ),
        )

    async def optout(self, reply_id: int, **values: object) -> None:
        self.optout_calls.append({"reply_id": reply_id, **values})
        if self.missing:
            raise ReplyNotFound("回复不存在")


class FakeAuditor:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def record(self, **values: object) -> None:
        self.calls.append(values)


def client(
    service: FakeService,
    role: str,
    auditor: FakeAuditor | None = None,
) -> TestClient:
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, validation_error_handler)  # type: ignore[arg-type]
    app.include_router(api.router)
    app.dependency_overrides[get_auth_facade] = lambda: FakeFacade(role)
    app.dependency_overrides[api.get_reply_service] = lambda: service
    app.dependency_overrides[api.get_sensitive_read_auditor] = lambda: auditor or FakeAuditor()
    return TestClient(app)


def test_viewer_plus_lists_only_masked_reply_fields_with_department_scope() -> None:
    service = FakeService()
    auditor = FakeAuditor()
    response = client(service, "viewer", auditor).post(
        "/api/v1/web/replies",
        headers={"Authorization": "Bearer jwt"},
        json={"phone": "13800138000", "page": 1},
    )

    assert response.status_code == 200
    assert response.json() == {
        "total": 1,
        "items": [
            {
                "id": 5,
                "phone": "138****8000",
                "content": "TD",
                "batch_no": "BATCH-1",
                "reply_time": "2026-07-12T08:00:00+08:00",
                "blacklisted": False,
            }
        ],
    }
    assert service.list_calls[0]["dept"] == "研发部"
    assert service.list_calls[0]["phone"] == "13800138000"
    assert service.list_calls[0]["disposition"] == "all"
    assert auditor.calls[0]["action"] == "reply_content_read"
    assert auditor.calls[0]["count"] == 1


def test_list_forwards_disposition_and_rejects_unknown_value() -> None:
    service = FakeService()
    response = client(service, "operator").post(
        "/api/v1/web/replies",
        headers={"Authorization": "Bearer jwt"},
        json={"disposition": "pending_optout", "page": 1},
    )

    assert response.status_code == 200
    assert service.list_calls[0]["disposition"] == "pending_optout"

    bad = client(FakeService(), "operator").post(
        "/api/v1/web/replies",
        headers={"Authorization": "Bearer jwt"},
        json={"disposition": "archived"},
    )
    assert bad.status_code == 400
    assert bad.json()["code"] == "INVALID_PARAM"


def test_operator_can_optout_but_viewer_is_forbidden() -> None:
    service = FakeService()
    headers = {"Authorization": "Bearer jwt"}

    assert (
        client(service, "operator")
        .post("/api/v1/web/replies/5/blacklist", headers=headers)
        .status_code
        == 200
    )
    call = service.optout_calls[0]
    assert call["reply_id"] == 5 and call["dept"] == "研发部"
    assert call["principal"].login_name == "operator01"  # type: ignore[union-attr]
    assert call["ip"] == "0.0.0.0"
    assert (
        client(FakeService(), "viewer")
        .post("/api/v1/web/replies/5/blacklist", headers=headers)
        .status_code
        == 403
    )


def test_optout_missing_reply_returns_not_found() -> None:
    response = client(FakeService(missing=True), "admin").post(
        "/api/v1/web/replies/404/blacklist",
        headers={"Authorization": "Bearer jwt"},
    )
    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"


@pytest.mark.parametrize("page", [PAGE_MAX + 1, 2**63])
def test_reply_page_bounds_reject_before_read_or_audit(page: int) -> None:
    service = FakeService()
    auditor = FakeAuditor()
    response = client(service, "admin", auditor).post(
        "/api/v1/web/replies", headers={"Authorization": "Bearer jwt"}, json={"page": page}
    )
    assert response.status_code == 400
    assert response.json()["code"] == "INVALID_PARAM"
    assert service.list_calls == auditor.calls == []


def test_reply_id_and_page_allow_database_limits_but_reject_overflow() -> None:
    service = FakeService()
    http = client(service, "operator")
    headers = {"Authorization": "Bearer jwt"}
    path = "/api/v1/web/replies"
    assert http.post(path, headers=headers, json={"page": PAGE_MAX}).status_code == 200
    for value in (0, -1, SIGNED_BIGINT_MAX + 1):
        response = http.post(f"{path}/{value}/blacklist", headers=headers)
        assert response.status_code == 400
        assert response.json()["code"] == "INVALID_PARAM"
    assert not service.optout_calls
    response = http.post(f"{path}/{SIGNED_BIGINT_MAX}/blacklist", headers=headers)
    assert response.status_code == 200
    assert service.optout_calls[0]["reply_id"] == SIGNED_BIGINT_MAX


def test_blacklist_endpoint_is_audited() -> None:
    assert vars(api.blacklist_reply)["__audited_action__"] == "reply_optout"
