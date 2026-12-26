"""首次引导、原子热切及限流域相互隔离。"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy/scripts"))


def test_atomic_upstream_rollback_and_no_untrusted_addresses(tmp_path: Path) -> None:
    m = importlib.import_module("api_upstream")
    folder = tmp_path / "upstreams"
    assert m.bootstrap(folder) == "api"
    path = folder / "active-api.conf"
    assert path.read_text() == "server api:8000;\n"
    seen = []
    with path.open() as previous:
        m.replace_checked(folder, "api-next", lambda: seen.append(path.read_text()))
        assert previous.read() == "server api:8000;\n"
    assert seen == ["server api-next:8000;\n"]
    assert m.bootstrap(folder) == "api-next"

    def invalid() -> None:
        assert path.read_text() == "server api:8000;\n"
        raise RuntimeError("invalid nginx config")

    with pytest.raises(RuntimeError, match="invalid nginx"):
        m.replace_checked(folder, "api", invalid)
    assert m.read_slot(folder) == "api-next"
    for slot in ("api;", "api.test", "localhost", "api:9000", ""):
        with pytest.raises(ValueError):
            m.replace_checked(folder, slot, lambda: None)
        assert m.read_slot(folder) == "api-next"
    path.write_text("server unknown:8000;\n")
    with pytest.raises(ValueError):
        m.bootstrap(folder)
    assert "unknown" in path.read_text()
    path.unlink()
    path.symlink_to(tmp_path / "unsafe")
    with pytest.raises((OSError, ValueError)):
        m.bootstrap(folder)
    assert not (tmp_path / "unsafe").exists()
    alt = tmp_path / "link"
    alt.symlink_to(folder)
    with pytest.raises((OSError, ValueError)):
        m.bootstrap(alt)


def test_nginx_and_asgi_admission_boundaries() -> None:
    from app.core.request_limits import body_limit_for

    for url in ("/api/v2/notify/messages", "/api/v2/notify/preview", "/mcp"):
        assert body_limit_for(url, "POST") == 65536
        assert body_limit_for(url, "GET") == 0
    for url in ("/api/v1/messages/send", "/api/v20/other"):
        assert body_limit_for(url, "POST") == 1048576
    config = (ROOT / "deploy/nginx.conf").read_text()
    assert config.count("client_max_body_size 64k;") == 2
    for loc, name in (("= /mcp", "mcp"), ("^~ /api/v2/", "rest_v2")):
        block = config.split("location " + loc + " {", 1)[1].split("\n        }", 1)[0]
        assert f"limit_conn {name}_global 8;" in block
        assert f"limit_conn {name}_client 4;" in block
        assert "proxy_pass http://sms_active;" in block
        assert "proxy_set_header X-Forwarded-For $remote_addr;" in block
        assert "client_max_body_size 64k" in block
    assert "location ^~ /mcp" in config and '$request_uri != "/mcp"' in config
    assert "include /etc/nginx/runtime-upstreams/active-api.conf;" in config
    active = config.split("upstream sms_active {", 1)[1].split("}", 1)[0]
    assert "keepalive_timeout 3s;" in active
    assert "proxy_next_upstream off;" in config
    assert "keepalive_min_timeout 2s;" in config
    assert "keepalive_time 10s;" in config
    assert ":/etc/nginx/runtime-upstreams:ro" in (ROOT / "deploy/docker-compose.yml").read_text()


def test_asgi_enforces_streamed_notification_body_before_handler() -> None:
    from fastapi.testclient import TestClient
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    from app.core.request_limits import RequestBodyLimitMiddleware

    seen = []

    async def consume(request: Request) -> JSONResponse:
        n = len(await request.body())
        seen.append(n)
        return JSONResponse({"size": n})

    path = "/api/v2/notify/messages"
    app = Starlette(routes=[Route(path, consume, methods=["POST"])])
    with TestClient(RequestBodyLimitMiddleware(app)) as client:
        assert client.post(path, content=b"a" * 65536).json() == {"size": 65536}
        for content in (b"a" * 65537, iter([b"a" * 65536, b"a"])):
            assert client.post(path, content=content).status_code == 413
    assert seen == [65536]


def test_isolated_stream_rejects_reverse_open_and_unknown_endpoint() -> None:
    from io import BytesIO

    sys.path.insert(0, str(ROOT / "scripts"))
    module = importlib.import_module("g2_loopback")
    for remote, op, size in [(False, 2, 0), (True, 5, 0), (True, 1, 65536), (True, 2, 1)]:
        with pytest.raises(ValueError):
            module.Pipe(BytesIO()).receive(BytesIO(module.HEADER.pack(1, size, op)), remote=remote)


def test_isolation_rejects_external_mount_or_missing_network_boundary(tmp_path: Path) -> None:
    import copy

    sys.path.insert(0, str(ROOT / "scripts"))
    g = importlib.import_module("g2_scope")
    run = "isolated-fixture"
    labels = {"org.sms.g2.run": run}
    ports = dict(WEB_PORT="18081", API_PORT="18082", MOCK_VENDOR_PORT="18083")
    root = tmp_path / run
    env = {"SMS_RUNTIME_ROOT": str(root / "runtime"), **ports}
    settings = {
        "VENDOR_MOCK": "1",
        "CHANNEL_MOCK": "1",
        "AUTH_MOCK": "1",
        "ENVIRONMENT": "development",
        "VENDOR_BASE_URL": "http://mock-vendor:9028",
        "DEBUG": "1",
    }
    plan = {
        "name": "isolated",
        "volumes": {"v": {"name": "isolated_v", "labels": labels}},
        "networks": {
            k: {"name": "isolated_" + k, "internal": True, "labels": labels}
            for k in ["ingress", "default"]
        },
        "services": {
            "api": {
                "image": "isolated-api:local",
                "labels": labels,
                "environment": settings,
                "ports": [{"host_ip": "127.0.0.1", "published": v} for v in ports.values()],
                "volumes": [{"type": "volume", "source": "v"}],
            }
        },
        "secrets": {"file": {"file": str(root / "runtime/current/secret")}},
    }
    g.validate_topology(plan, "isolated", run, env)
    for path, change in [
        (["volumes", "v"], {"external": True}),
        (["networks", "default"], {"internal": False}),
        (["services", "api"], {"image": "shared"}),
        (["services", "api"], {"volumes": [{"type": "bind", "source": str(tmp_path)}]}),
        (["services", "api", "environment"], {"VENDOR_MOCK": "0"}),
        (["secrets", "file"], {"file": str(tmp_path / "secret")}),
    ]:
        bad = copy.deepcopy(plan)
        node = bad
        for token in path:
            node = node[token]
        node.update(change)
        with pytest.raises(ValueError):
            g.validate_topology(bad, "isolated", run, env)
