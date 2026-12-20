from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pytest import MonkeyPatch

import app.api.web_messages as api
from app.core.auth.accounts import SecurityPrincipal
from app.core.auth.jwt import JwtClaims
from app.core.auth.runtime import get_auth_facade
from app.core.errors import ApiError, api_error_handler, validation_error_handler
from app.services.pipeline import BatchResponse, SendRequest


class FakeFacade:
    def __init__(self, role: str = "operator") -> None:
        self.role = role

    async def verify(self, token: str) -> JwtClaims:
        assert token == "jwt"
        return JwtClaims(
            11,
            101,
            "local",
            "operator01",
            "操作员",
            "业务一部",
            self.role,  # type: ignore[arg-type]
        )


def test_approver_read_scope_is_global_or_explicit_department() -> None:
    claims = JwtClaims(11, 101, "local", "approver01", "审批员", "业务一部", "approver")

    assert api._query_scope(claims) == api.BatchAccessScope(all_departments=True)
    assert api._query_scope(claims, "市场部") == api.BatchAccessScope(dept="市场部")


class FakePipeline:
    def __init__(self) -> None:
        self.request: object | None = None

    async def accept(self, app: object, request: object) -> BatchResponse:
        self.request = request
        return BatchResponse("batch-web", False, 1, 0, 0, 0, 1, 1, "queued", None, None)

class FakeConfigStore:
    def __init__(self, *, quota_usage: int = 3412, quota_fails: bool = False) -> None:
        self.quota_usage = quota_usage
        self.quota_fails = quota_fails

    async def load_config(self, dept: str) -> dict[str, str]:
        assert dept == "业务一部"
        return {
            "approval_threshold": "100",
        }

    async def read_dept_quota_usage(self, dept: str) -> int:
        assert dept == "业务一部"
        if self.quota_fails:
            raise RuntimeError("projection unavailable")
        return self.quota_usage


def make_client(
    *,
    role: str = "operator",
    store: FakeConfigStore | None = None,
) -> TestClient:
    application = FastAPI()
    application.add_exception_handler(ApiError, api_error_handler)  # type: ignore[arg-type]
    application.add_exception_handler(
        RequestValidationError,
        validation_error_handler,  # type: ignore[arg-type]
    )
    application.include_router(api.router)
    application.dependency_overrides[get_auth_facade] = lambda: FakeFacade(role)
    application.dependency_overrides[api.get_pipeline_store] = lambda: (
        store or FakeConfigStore()
    )
    return TestClient(application)


def test_import_upload_status_and_download_are_gone() -> None:
    client = make_client()
    path = "/api/v1/web/messages/import"
    reference = path + "/11111111-1111-4111-8111-111111111111"
    assert client.post(path, content=b"unused").status_code == 404
    assert client.get(reference).status_code == 404
    assert client.get(reference + "/invalid-file").status_code == 404


def test_preview_uses_server_billing_for_notice() -> None:
    response = make_client().post(
        "/api/v1/web/billing/preview",
        headers={"Authorization": "Bearer jwt"},
        json={"category": "notice", "content": "维护通知", "accepted_count": 2},
    )
    assert response.status_code == 200
    assert response.json()["quota_cost"] == 2
    assert response.json()["final_content"] == "维护通知"
    assert response.json()["quota"] == {"used": 3412, "limit": 0, "remaining": None}
    assert "unsubscribe_appended" not in response.json()
    assert "deferred_reason" not in response.json()


RETIRED_FIELDS = [
    {"category": "market"}, {"category": "verify"}, {"is_test": True}, {"is_test": False},
    {"is_test": "on"}, {"consent_confirmed": True}, {"consent_confirmed": False},
    {"import_id": "11111111-1111-4111-8111-111111111111"},
]


@pytest.mark.parametrize("invalid", [*RETIRED_FIELDS, {"accepted_count": True}])
def test_preview_will_not_coerce_send_controls(invalid: dict[str, object]) -> None:
    response = make_client().post(
        "/api/v1/web/billing/preview",
        headers={"Authorization": "Bearer jwt"},
        json={
            "category": "notice",
            "content": "维护通知",
            "accepted_count": 1,
            **invalid,
        },
    )
    assert response.status_code == 400
    assert response.json()["code"] == "INVALID_PARAM"


def test_preview_quota_summary_degrades_without_blocking() -> None:
    client = make_client(store=FakeConfigStore(quota_fails=True))
    response = client.post(
        "/api/v1/web/billing/preview",
        headers={"Authorization": "Bearer jwt"},
        json={"category": "notice", "content": "通知", "accepted_count": 1},
    )
    assert response.status_code == 200
    assert response.json()["quota"] is None
    assert response.json()["final_content"] == "通知"


def test_manual_send_preserves_identity_and_biz_id(
    monkeypatch: MonkeyPatch,
) -> None:
    pipeline = FakePipeline()

    @asynccontextmanager
    async def fake_pipeline(_: object) -> AsyncIterator[FakePipeline]:
        yield pipeline

    monkeypatch.setattr(api, "_pipeline_for", fake_pipeline)
    response = make_client().post(
        "/api/v1/web/messages/send",
        headers={"Authorization": "Bearer jwt"},
            json={
                "category": "notice",
                "mobiles": ["13800138000"],
                "content": "维护通知",
                "remark": "变更窗口",
                "biz_id": "biz-1",
            },
    )
    assert response.status_code == 200
    assert isinstance(pipeline.request, SendRequest)
    assert pipeline.request.mobiles == ["13800138000"]
    assert pipeline.request.biz_id == "biz-1"
    assert pipeline.request.actor == SecurityPrincipal(
        11, 101, "operator01", "业务一部", "operator"
    )
    assert "13800138000" not in response.text


@pytest.mark.parametrize(
    "bad_control", [*RETIRED_FIELDS, {"consent_typo": True}, {"mobiles": []}]
)
def test_web_send_rejects_invalid_controls(bad_control: dict[str, object]) -> None:
    response = make_client().post(
        "/api/v1/web/messages/send",
        headers={"Authorization": "Bearer jwt"},
        json={
            "category": "notice",
            "mobiles": ["13800138000"],
            "content": "维护通知",
            "biz_id": "validate-controls",
            **bad_control,
        },
    )
    assert response.status_code == 400
    assert response.json()["code"] == "INVALID_PARAM"


def test_viewer_cannot_write() -> None:
    response = make_client(role="viewer").post(
        "/api/v1/web/billing/preview",
        headers={"Authorization": "Bearer jwt"},
        json={"category": "notice", "content": "通知", "accepted_count": 1},
    )
    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"
