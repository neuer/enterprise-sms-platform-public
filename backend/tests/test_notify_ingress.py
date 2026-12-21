"""在冻结的 v1 全量枚举外，验证生产防线与实际 Uvicorn 装配的顶层认证。"""

from __future__ import annotations

from itertools import product
from pathlib import Path

import httpx
import pytest
from starlette.routing import Mount

from app.api.auth import bearer_scheme
from app.api.notify import scheme
from app.main import create_app, get_settings, wrap_fastapi_with_exact_mcp
from app.notify.release import disabled_flags
from tests.test_route_auth_contract import (
    AUTHENTICATORS,
    PUBLIC_DOCS_ROUTES,
    PUBLIC_SYSTEM_ROUTES,
    PUBLIC_WEB_ROUTES,
    _api_routes,
    _dependency_calls,
)


def check_boundary(app) -> None:
    assert not any(isinstance(route, Mount) for route in app.routes)
    for route in _api_routes(app):
        path = route.path
        if path in PUBLIC_SYSTEM_ROUTES | PUBLIC_WEB_ROUTES | PUBLIC_DOCS_ROUTES or path.startswith(
            "/docs"
        ):
            continue
        guards = _dependency_calls(route.dependant)
        if path.startswith("/api/v2/web/"):
            assert bearer_scheme in guards and scheme not in guards, path
        elif path.startswith("/api/v2/notify/"):
            assert scheme in guards and bearer_scheme not in guards, path
        else:
            assert guards & AUTHENTICATORS, path


@pytest.mark.asyncio
@pytest.mark.parametrize(("rest", "review", "mcp"), list(product((False, True), repeat=3)))
async def test_switch_matrix_routes_and_top_level_auth(rest: bool, review: bool, mcp: bool) -> None:
    flags = disabled_flags()
    flags.update(rest_v2=rest, approval=review, mcp=mcp)
    cfg = get_settings().model_copy(
        update={
            "notify_flags": flags,
            "notify_approved_flags": frozenset(k for k, v in flags.items() if v),
            "notify_mcp_hosts": "testserver",
            "trusted_hosts": "testserver",
        }
    )
    app = create_app(cfg)
    entry = wrap_fastapi_with_exact_mcp(app)
    assert (entry is not app) == mcp
    check_boundary(app)
    paths = [r.path for r in _api_routes(app)]
    assert sum(p.startswith("/api/v2/web/") for p in paths) == 2 * int(review)
    assert sum(p.startswith("/api/v2/notify/") for p in paths) == 6 * int(rest)
    assert not any(p.startswith("/mcp") for p in paths)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=entry), base_url="http://testserver"
    ) as c:
        assert (await c.post("/mcp")).status_code == (401 if mcp else 404)
        for wrong in ("/mcp/", "/mcp?q=1", "/mcp/notify", "/mcp-other"):
            assert (await c.post(wrong)).status_code == 404
        assert (await c.get("/livez")).status_code == 200
        assert "/api/v1/web/batches" in paths
    app.add_api_route("/api/v2/notify/unsafe", lambda: None)
    with pytest.raises(AssertionError):
        check_boundary(app)
    app.router.routes.pop()
    app.mount("/mcp", create_app(cfg))
    with pytest.raises(AssertionError):
        check_boundary(app)


def test_container_entry_and_closed_schemas_match_manifest() -> None:
    import json

    from app.mcp.wire import TOOLS

    root = Path(__file__).resolve().parents[2]
    assert "app.main:gateway" in (root / "backend/Dockerfile").read_text()
    assert "app.main:gateway" in (root / "deploy/docker-compose.yml").read_text()
    canonical = json.loads((root / "docs/d132/original/mcp/tools.json").read_text())
    assert canonical == TOOLS and len(TOOLS) == 5
    for spec in TOOLS.values():
        for name in ("inputSchema", "outputSchema"):
            schema = spec[name]
            branches = [schema] if "additionalProperties" in schema else schema["oneOf"]
            assert branches and all(branch["additionalProperties"] is False for branch in branches)
