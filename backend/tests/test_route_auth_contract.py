from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from fastapi.routing import APIRoute

from app.api.auth import bearer_scheme
from app.api.authorization import require_web_actor
from app.api.messages import require_batch_actor
from app.api.metrics import authorize_metrics
from app.core.apikey import optional_api_app, require_api_app
from app.main import app

PUBLIC_WEB_ROUTES = frozenset(
    {
        "/api/v1/web/auth/providers",
        "/api/v1/web/auth/password-policy",
        "/api/v1/web/auth/login",
        "/api/v1/web/auth/refresh",
        "/api/v1/web/auth/password/initial",
    }
)
PUBLIC_SYSTEM_ROUTES = frozenset({"/livez", "/healthz", "/readyz"})
PUBLIC_DOCS_ROUTES = frozenset({"/docs", "/redoc", "/openapi.json"})
AUTHENTICATORS = frozenset(
    {bearer_scheme, require_api_app, optional_api_app, authorize_metrics}
)


def _api_routes(container: Any) -> Iterator[APIRoute]:
    for route in container.routes:
        if isinstance(route, APIRoute):
            yield route
        elif hasattr(route, "original_router"):
            yield from _api_routes(route.original_router)


def _dependency_calls(dependant: Any) -> set[Any]:
    calls = {dependant.call}
    for child in dependant.dependencies:
        calls.update(_dependency_calls(child))
    return calls


def test_every_protected_route_declares_its_authentication_dependency() -> None:
    """新增路由若遗漏认证 dependency，本测试必须阻断合并。"""

    for route in _api_routes(app):
        calls = _dependency_calls(route.dependant)
        if route.path in PUBLIC_WEB_ROUTES or route.path in PUBLIC_SYSTEM_ROUTES:
            assert bearer_scheme not in calls
            assert authorize_metrics not in calls
            continue
        if route.path in PUBLIC_DOCS_ROUTES or route.path.startswith("/docs"):
            continue
        if route.path == "/metrics":
            assert authorize_metrics in calls, route.path
            continue
        assert calls & AUTHENTICATORS, route.path
        if route.path.startswith("/api/v1/web/"):
            assert bearer_scheme in calls, route.path
        elif route.path in {
            "/api/v1/messages/send",
            "/api/v1/messages/uat-send",
        }:
            assert require_api_app in calls, route.path
        elif route.path.startswith("/api/v1/messages/batches/"):
            assert optional_api_app in calls, route.path
            assert bearer_scheme in calls, route.path


def test_api_key_authentication_is_not_installed_as_path_guessing_middleware() -> None:
    middleware_names = {
        item.cls.__name__
        for item in app.user_middleware
    }

    assert "ApiKeyMiddleware" not in middleware_names


def test_business_factories_depend_on_a_verified_actor() -> None:
    """检查实际依赖子图；仅解析 Bearer header 不算已认证主体。"""
    modules = {
        "app.api." + name
        for name in (
            "apps", "admin", "ops", "signs", "templates",
            "vendor_test", "web_messages", "replies", "reports", "messages",
        )
    }
    checked = set()

    def inspect(dependant: Any) -> None:
        call = dependant.call
        if (
            getattr(call, "__module__", None) in modules
            and getattr(call, "__name__", "").startswith("get_")
            and call.__name__ != "get_batch_auth_facade"
        ):
            calls = _dependency_calls(dependant) - {call}
            assert calls & {require_web_actor, require_batch_actor}, call.__name__
            checked.add(call)
        for child in dependant.dependencies:
            inspect(child)

    for route in _api_routes(app):
        for child in route.dependant.dependencies:
            inspect(child)
    assert len(checked) >= 33  # D131 移除了导入解析器与仓储依赖
    paths = {route.path for route in _api_routes(app)}
    assert not any(path.startswith("/api/v1/web/messages/import") for path in paths)


def test_security_daily_admin_routes_are_retired() -> None:
    paths = {route.path for route in _api_routes(app)}
    assert not any(path.startswith("/api/v1/web/admin/security-daily") for path in paths)
    assert {"/api/v1/web/admin/configs", "/api/v1/web/admin/audit-logs"} <= paths
