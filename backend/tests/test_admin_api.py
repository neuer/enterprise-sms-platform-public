from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import admin as admin_api
from app.api.admin_step_up import get_admin_step_up_service
from app.core.auth.accounts import SecurityPrincipal
from app.core.auth.admin_authorization import AdminAuthorization
from app.core.auth.jwt import JwtClaims
from app.core.auth.roles import Role
from app.core.auth.runtime import get_auth_facade
from app.core.errors import ApiError, api_error_handler
from app.services.admin import AuditQuery, AuditRecord, ConfigItem, ConfigUpdate

NOW = datetime(2026, 7, 12, 8, tzinfo=UTC)
CORRELATION_ID = UUID("30000000-0000-4000-8000-000000000009")


class FakeFacade:
    def __init__(self, role: Role = "admin") -> None:
        self.role: Role = role

    async def verify(self, token: str) -> JwtClaims:
        return JwtClaims(1, 10, "local", "admin01", "管理员", "平台部", self.role)


class FakeService:
    def __init__(self) -> None:
        self.updates: list[tuple[tuple[ConfigUpdate, ...], SecurityPrincipal, str]] = []
        self.queries: list[AuditQuery] = []

    async def list_audits(self, query: AuditQuery) -> tuple[tuple[AuditRecord, ...], int]:
        self.queries.append(query)
        return (
            (
                AuditRecord(
                    1,
                    "admin01",
                    "admin",
                    "10.0.0.8",
                    "config_update",
                    "sys_config",
                    "vendor_qps",
                    {"value": "5"},
                    {"value": "8"},
                    NOW,
                    correlation_id=CORRELATION_ID,
                ),
            ),
            1,
        )

    async def list_audit_actions(self) -> tuple[str, ...]:
        return ("config_update", "user_create")

    async def list_configs(self) -> tuple[ConfigItem, ...]:
        return (
            ConfigItem(
                "vendor_qps",
                "5",
                "int",
                "厂商 QPS",
                "运行调度",
                False,
                True,
                False,
                None,
                NOW,
                "5",
                None,
                1_000,
            ),
        )

    async def update_configs(
        self,
        updates: tuple[ConfigUpdate, ...],
        *,
        authorization: AdminAuthorization,
        principal: SecurityPrincipal,
        ip: str,
    ) -> tuple[ConfigItem, ...]:
        self.updates.append((updates, principal, ip))
        return await self.list_configs()


class FakeStepUp:
    def __init__(self) -> None:
        self.consumed = 0

    async def consume(self, token, *, claims, intent, **kwargs):
        self.consumed += 1
        if token != "synthetic-config-grant":
            raise ApiError(401, "STEP_UP_REQUIRED", "需要二次认证", None)
        return AdminAuthorization.from_claims(claims, intent)


def client(role: Role = "admin") -> tuple[TestClient, FakeService]:
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)  # type: ignore[arg-type]
    app.include_router(admin_api.router)
    app.dependency_overrides[get_admin_step_up_service] = lambda: FakeStepUp()
    service = FakeService()
    app.dependency_overrides[admin_api.get_admin_service] = lambda: service
    app.dependency_overrides[get_auth_facade] = lambda: FakeFacade(role)
    return TestClient(app, headers={"X-Admin-Step-Up": "synthetic-config-grant"}), service


def test_audit_query_supports_exclude_action() -> None:
    http, service = client()
    headers = {"Authorization": "Bearer test"}

    response = http.get(
        "/api/v1/web/admin/audit-logs?exclude_action=session_refresh&page=1&page_size=20",
        headers=headers,
    )

    assert response.status_code == 200
    assert service.queries[0].exclude_action == "session_refresh"


def test_admin_can_query_audits_and_update_configs() -> None:
    http, service = client()
    headers = {"Authorization": "Bearer test"}

    audits = http.get(
        "/api/v1/web/admin/audit-logs?action=config_update&object_id=vendor_qps"
        f"&correlation_id={CORRELATION_ID}&page=1&page_size=20",
        headers=headers,
    )
    configs = http.get("/api/v1/web/admin/configs", headers=headers)
    updated = http.put(
        "/api/v1/web/admin/configs",
        headers=headers,
        json={
            "items": [{"key": "vendor_qps", "value": "8", "expected_updated_at": NOW.isoformat()}]
        },
    )

    assert audits.status_code == 200 and audits.json()["total"] == 1
    assert audits.json()["items"][0]["after_val"] == {"value": "8"}
    assert audits.json()["items"][0]["correlation_id"] == str(CORRELATION_ID)
    assert service.queries[0].object_id == "vendor_qps"
    assert service.queries[0].correlation_id == CORRELATION_ID
    assert service.queries[0].action == "config_update"
    assert configs.status_code == 200 and configs.json()[0]["group"] == "运行调度"
    assert configs.json()[0]["default"] == "5"
    assert configs.json()[0]["min_value"] is None
    assert configs.json()[0]["max_value"] == 1_000
    assert updated.status_code == 200
    assert service.updates[0][1].login_name == "admin01"
    assert vars(admin_api.update_configs)["__audited_action__"] == "config_update"


def test_admin_can_list_audit_actions_for_filter_dropdown() -> None:
    http, _ = client()
    headers = {"Authorization": "Bearer test"}

    response = http.get("/api/v1/web/admin/audit-logs/actions", headers=headers)

    assert response.status_code == 200
    assert response.json() == ["config_update", "user_create"]


def test_non_admin_is_denied_without_calling_service() -> None:
    http, service = client("viewer")
    headers = {"Authorization": "Bearer test"}

    response = http.get("/api/v1/web/admin/audit-logs", headers=headers)
    actions = http.get("/api/v1/web/admin/audit-logs/actions", headers=headers)

    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"
    assert actions.status_code == 403
    assert actions.json()["code"] == "FORBIDDEN"
    assert service.updates == []


def test_config_write_without_step_up_cannot_reach_service() -> None:
    http, service = client()
    http.headers.pop("X-Admin-Step-Up")
    response = http.put(
        "/api/v1/web/admin/configs",
        headers={"Authorization": "Bearer test"},
        json={
            "items": [{"key": "vendor_qps", "value": "8", "expected_updated_at": NOW.isoformat()}]
        },
    )
    assert response.status_code == 401
    assert response.json()["code"] == "STEP_UP_REQUIRED"
    assert service.updates == []


def test_config_write_rejects_phone_number_before_consuming_step_up_token() -> None:
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)  # type: ignore[arg-type]
    app.include_router(admin_api.router)
    step_up = FakeStepUp()
    service = FakeService()
    app.dependency_overrides[get_admin_step_up_service] = lambda: step_up
    app.dependency_overrides[admin_api.get_admin_service] = lambda: service
    app.dependency_overrides[get_auth_facade] = lambda: FakeFacade("admin")
    http = TestClient(app, headers={"X-Admin-Step-Up": "synthetic-config-grant"})

    rejected = http.put(
        "/api/v1/web/admin/configs",
        headers={"Authorization": "Bearer test"},
        json={
            "items": [
                {
                    "key": "alert_mail_to",
                    "value": "ops-13800138000@example.com",
                    "expected_updated_at": NOW.isoformat(),
                }
            ]
        },
    )

    assert rejected.status_code == 400
    assert rejected.json()["code"] == "INVALID_PARAM"
    assert step_up.consumed == 0
    assert service.updates == []

    # 敏感凭据字段仅审计布尔 configured，不因随机数字片段误拒。
    allowed_secret = http.put(
        "/api/v1/web/admin/configs",
        headers={"Authorization": "Bearer test"},
        json={
            "items": [
                {
                    "key": "alert_wecom_webhook",
                    "value": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k13800138000",
                    "expected_updated_at": NOW.isoformat(),
                }
            ]
        },
    )
    assert allowed_secret.status_code == 200
    assert step_up.consumed == 1
