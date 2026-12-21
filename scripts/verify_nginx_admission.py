#!/usr/bin/env python3
"""真实 Nginx 并发/代理头回归；独立无外网容器、无宿主发布端口、仅合成 HTTP。"""

from __future__ import annotations

import json
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPResponse
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


def client(mode: str) -> None:
    """慢请求体占槽后检查另一来源、共享 NAT、全局和请求体预算。"""
    held: list[socket.socket] = []

    def connect(ip: str) -> socket.socket:
        connection = socket.socket()
        connection.settimeout(2)
        connection.bind((ip, 0))
        connection.connect(("127.0.0.1", 8080))
        return connection

    def reuse(connection: socket.socket) -> str:
        """固定原始 socket，不允许客户端重连或重试掩盖旧 worker 提前关闭。"""
        connection.sendall(b"GET /api/probe HTTP/1.1\r\nHost: test\r\n\r\n")
        with HTTPResponse(connection) as response:
            response.begin()
            assert response.status == 200
            return response.read().decode()

    def hold(
        ip: str, forwarded: str = "", path: str = "/api/probe", length: int = 10_000
    ) -> int:
        connection = connect(ip)
        connection.sendall(
            (
                f"POST {path} HTTP/1.1\r\nHost: test\r\nContent-Length: {length}\r\n"
                f"X-Forwarded-For: {forwarded}\r\n\r\nx"
            ).encode()
        )
        # 兼容跨架构容器调度延迟，16 个慢请求的总探测时间仍低于 15s 读超时。
        connection.settimeout(0.25)
        try:
            data = connection.recv(100)
            connection.close()
            return int(data.split()[1]) if data else 444
        except TimeoutError:
            held.append(connection)
            return 0

    def get(ip: str, forwarded: str = "", path: str = "/api/probe") -> tuple[int, str]:
        with connect(ip) as connection:
            connection.sendall(
                (
                    f"GET {path} HTTP/1.1\r\nHost: test\r\n"
                    f"X-Forwarded-For: {forwarded}\r\nX-Forwarded-Proto: https\r\n"
                    "Connection: close\r\n\r\n"
                ).encode()
            )
            output = b""
            while data := connection.recv(2048):
                output += data
            return (int(output.split()[1]), output.decode()) if output else (444, "")

    def occupy(ip: str, path: str, count: int, accepted: int, real: str = "") -> None:
        """发送未完正文，读取所有限流响应；剩余连接最终必须实收 200。"""
        group: list[socket.socket] = []
        for idx in range(count):
            c = connect(ip)
            c.sendall(
                (
                    f"POST {path} HTTP/1.1\r\nHost: test\r\nContent-Length: 2\r\n"
                    f"X-Forwarded-For: {real or '192.0.2.' + str(idx + 1)}\r\n"
                    "Connection: close\r\n\r\nx"
                ).encode()
            )
            group.append(c)
        deadline = time.monotonic() + 6
        while len(group) > accepted:
            ready = select.select(group, [], [], max(0, deadline - time.monotonic()))[0]
            assert ready, (path, len(group))
            for c in ready:
                with c:
                    assert c.makefile("rb").readline().split()[1] == b"503"
                group.remove(c)
        assert len(group) == accepted
        held.extend(group)

    def complete() -> None:
        for c in held:
            c.sendall(b"y")
        for c in held:
            with c:
                assert c.makefile("rb").readline().split()[1] == b"200"
        held.clear()

    def exact_body(path: str, length: int, expected: int) -> None:
        with connect("127.0.0.2") as c:
            c.sendall(
                (
                    f"POST {path} HTTP/1.1\r\nHost: test\r\nContent-Length: {length}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode()
            )
            if expected == 200:
                c.sendall(b"x" * length)
            assert int(c.makefile("rb").readline().split()[1]) == expected

    def clear() -> None:
        for connection in held:
            connection.close()
        held.clear()
        time.sleep(0.15)

    deadline = time.monotonic() + 10
    while True:
        try:
            with connect("127.0.0.2"):
                break
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)
    results: dict[str, str] = {}
    try:
        if mode == "switch":
            timeline: list[str] = []
            requests = reused = 0
            parked: socket.socket | None = None
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                status, body = get(
                    "127.0.0.2", path="/readyz" if requests % 2 else "/api/probe"
                )
                assert status == 200
                slot = next(k for k in ("primary", "candidate") if k in body)
                if not timeline or timeline[-1] != slot:
                    if timeline:
                        assert parked is not None
                        with parked:
                            assert timeline[-1] in reuse(parked)
                        parked = None
                        reused += 1
                    timeline.append(slot)
                if len(timeline) < 3:
                    new = connect("127.0.0.2")
                    if slot in reuse(new):
                        if parked:
                            parked.close()
                        parked = new
                        Path(f"/status/{len(timeline)}").touch(exist_ok=True)
                    else:
                        new.close()
                requests += 1
                if len(timeline) == 3:
                    break
                time.sleep(0.05)
            assert timeline == ["primary", "candidate", "primary"], timeline
            assert reused == 2
            print(
                json.dumps(
                    {
                        "timeline": timeline,
                        "responses": requests,
                        "errors": 0,
                        "reused": reused,
                    }
                )
            )
            return
        if mode == "direct":
            occupy("127.0.0.2", "/api/probe", 16, 8)
            assert get("127.0.0.3")[0] == 200
            assert get("127.0.0.2")[0] == 503
            results["single_source_and_nat"] = "8 held, other source 200, same NAT 503"
            complete()
            for ip in ("127.0.0.2", "127.0.0.3"):
                assert [hold(ip) for _ in range(8)] == [0] * 8
            assert get("127.0.0.4")[0] == 503
            results["global"] = "16 held, third source 503"
            clear()
            for path in ("/api/v1/web/messages/import", "/api/v1/web/messages/send"):
                assert hold("127.0.0.2", path=path, length=1024 * 1024 + 1) == 413
                assert hold("127.0.0.2", path=path, length=1024 * 1024) == 0
            results["body_limit"] = "1 MiB holds, larger bodies rejected on both paths"
            clear()
            status, body = get("127.0.0.2", "192.0.2.100")
            assert status == 200 and "127.0.0.2|http" in body, body
            results["untrusted_headers"] = "ignored"
            for path in (
                "/mcp/",
                "/mcp?x=1",
                "/mcp?",
                "/mcp/extra",
                "/mcp%2f",
                "/%6dcp",
                "/metrics",
            ):
                assert get("127.0.0.2", path=path)[0] == 404, path
            assert "primary" not in get("127.0.0.2", path="/")[1]
            assert get("127.0.0.2", path="/assets/absent.js")[0] == 404
            for path in ("/api/v2/notify/preview", "/mcp"):
                exact_body(path, 65536, 200)
                exact_body(path, 65537, 413)
                occupy("127.0.0.2", path, 8, 4)
                assert get("127.0.0.2", path=path)[0] == 503
                occupy("127.0.0.3", path, 5, 4)
                assert get("127.0.0.4", path=path)[0] == 503
            for path in ("/api/probe", "/livez", "/readyz", "/healthz"):
                assert get("127.0.0.2", path=path)[0] == 200
            assert len(held) == 16
            complete()
            results["v2"] = (
                "8/4 each simultaneous, 16 completed, v1 and health 200, 65537 rejected"
            )
        else:
            occupy("127.0.0.2", "/api/probe", 16, 8, "192.0.2.1")
            status, body = get("127.0.0.2", "192.0.2.2")
            assert status == 200 and "192.0.2.2|https" in body, body
            assert get("127.0.0.3", "192.0.2.3")[0] == 444
            complete()
            results["trusted_proxy"] = (
                "client budgets independent, HTTPS retained, untrusted 444"
            )
        print(json.dumps({"mode": mode, "results": results}), flush=True)
    finally:
        clear()


def image_ref(path: str, name: str) -> str:
    """使用候选 Dockerfile 的固定摘要，禁止测试浮动 tag。"""
    source = (ROOT / path).read_text()
    match = re.search(rf"^FROM ({name}:[^\s@]+@sha256:[0-9a-f]{{64}})", source, re.M)
    if match is None:
        raise RuntimeError("candidate pinned image missing")
    return match[1]


def main() -> None:
    sys.path.insert(0, str(ROOT / "deploy/scripts"))
    from api_upstream import bootstrap, replace_checked
    from render_trusted_proxy_conf import render

    def docker(*arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [str(ROOT / "scripts/docker_public.sh"), "run", "--", "docker", *arguments],
            check=False,
            text=True,
            capture_output=True,
        )
        if check and result.returncode:
            raise RuntimeError(f"isolated Nginx probe failed: {result.stderr[-4000:]}")
        return result

    nginx = image_ref("frontend/Dockerfile", "nginx")
    python = image_ref("backend/Dockerfile", "python")
    with tempfile.TemporaryDirectory(prefix="sms-nginx-admission-") as directory:
        workspace = Path(directory).resolve()
        source = (ROOT / "deploy/nginx.conf").read_text()
        directory_path = workspace / "runtime-upstreams"
        assert bootstrap(directory_path) == "api"
        source = source.replace(
            "    server {",
            (
                "    server { listen 127.0.0.101:8000; location / { return 200 "
                '"primary|$http_x_real_ip|$http_x_forwarded_proto"; } }\n'
                "    server { listen 127.0.0.102:8000; location / { return 200 "
                '"candidate|$http_x_real_ip|$http_x_forwarded_proto"; } }\n    server {'
            ),
            1,
        )
        status_dir = workspace / "status"
        status_dir.mkdir()
        (workspace / "invalid.conf").write_text("invalid_nginx_directive;\n")
        (workspace / "nginx.conf").write_text(source)
        shutil.copyfile(__file__, workspace / "probe.py")
        shutil.copyfile(
            ROOT / "deploy/nginx-security-headers.conf", workspace / "headers.conf"
        )
        for mode in ("direct", "external"):
            (workspace / "trusted.conf").write_text(
                render(
                    "0" if mode == "direct" else "1",
                    "" if mode == "direct" else "127.0.0.2/32",
                )
            )
            name = f"sms-nginx-probe-{uuid4().hex}"
            try:
                docker(
                    "run",
                    "--rm",
                    "--detach",
                    "--platform",
                    "linux/amd64",
                    "--name",
                    name,
                    "--network",
                    "none",
                    "--add-host",
                    "api:127.0.0.101",
                    "--add-host",
                    "api-next:127.0.0.102",
                    "--volume",
                    f"{directory_path}:/etc/nginx/runtime-upstreams:ro",
                    "--volume",
                    f"{workspace}/invalid.conf:/tmp/invalid.conf:ro",
                    "--volume",
                    f"{workspace}/nginx.conf:/etc/nginx/nginx.conf:ro",
                    "--volume",
                    f"{workspace}/trusted.conf:/etc/nginx/trusted-proxies.conf:ro",
                    "--volume",
                    f"{workspace}/headers.conf:/etc/nginx/browser-security-headers.conf:ro",
                    nginx,
                )
                result = docker(
                    "run",
                    "--rm",
                    "--platform",
                    "linux/amd64",
                    "--network",
                    f"container:{name}",
                    "--volume",
                    f"{workspace}:/probe:ro",
                    python,
                    "python",
                    "/probe/probe.py",
                    "--client",
                    mode,
                )
                print(result.stdout.strip(), flush=True)
                if mode != "direct":
                    continue

                def check(name: str = name) -> None:
                    docker("exec", name, "nginx", "-t")

                def bad_config(name: str = name) -> None:
                    docker("exec", name, "nginx", "-t", "-c", "/tmp/invalid.conf")

                try:
                    replace_checked(directory_path, "api-next", bad_config)
                except RuntimeError:
                    assert bootstrap(directory_path) == "api"
                else:
                    raise AssertionError("invalid config passed")
                with ThreadPoolExecutor(1) as pool:
                    work = pool.submit(
                        docker,
                        "run",
                        "--rm",
                        "--platform",
                        "linux/amd64",
                        "--network",
                        f"container:{name}",
                        "--volume",
                        f"{workspace}:/probe:ro",
                        "--volume",
                        f"{status_dir}:/status",
                        python,
                        "python",
                        "/probe/probe.py",
                        "--client",
                        "switch",
                    )
                    for marker, slot in enumerate(("api-next", "api"), 1):
                        deadline = time.monotonic() + 45
                        while not (status_dir / str(marker)).exists():
                            if work.done():
                                work.result()
                                raise RuntimeError("probe exited early")
                            if time.monotonic() >= deadline:
                                raise RuntimeError("switch timeout")
                            time.sleep(0.05)
                        replace_checked(directory_path, slot, check)
                        docker("exec", name, "nginx", "-s", "reload")
                    print(work.result().stdout.strip(), flush=True)
            finally:
                docker("rm", "--force", name, check=False)


if __name__ == "__main__":
    if (
        len(sys.argv) == 3
        and sys.argv[1] == "--client"
        and sys.argv[2] in {"direct", "external", "switch"}
    ):
        client(sys.argv[2])
    elif len(sys.argv) == 1:
        main()
    else:
        raise SystemExit("usage: python scripts/verify_nginx_admission.py")
