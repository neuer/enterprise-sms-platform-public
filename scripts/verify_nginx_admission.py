#!/usr/bin/env python3
"""真实 Nginx 并发/代理头回归；独立无外网容器、无宿主发布端口、仅合成 HTTP。"""

from __future__ import annotations

import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from functools import partial
from http.client import HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


# 只在隔离代理内执行。先等 Docker 完成进程启动，再让客户端固定原连接。
RELOAD_WHEN_ARMED = (
    'cd /status; case "$1" in 1|2) ;; *) exit 1;; esac; '
    'test ! -e "ready-$1"; test ! -e "armed-$1"; test ! -e "reload-$1"; '
    'test -s "workers-$1"; touch "ready-$1"; '
    'while ! test -f "armed-$1"; do test ! -e abort; sleep .02; done; '
    'test ! -e abort; touch "reload-$1"; exec nginx -s reload'
)


def wait_for_marker(
    marker: Path, work: Future[subprocess.CompletedProcess[str]]
) -> None:
    """客户端提前退出时保留原始失败，不用新的连接重新采样。"""
    deadline = time.monotonic() + 45
    while not marker.exists():
        if work.done():
            work.result()
            raise RuntimeError("probe exited early")
        if time.monotonic() >= deadline:
            raise RuntimeError("switch timeout")
        time.sleep(0.05)


def reuse(connection: socket.socket, *, reserve: bool = False) -> str:
    """每代仅固定一条可复用的连接。禁止将排空时明确 close 的响应当作长连接。"""
    connection.sendall(b"GET /api/probe HTTP/1.1\r\nHost: test\r\n\r\n")
    with HTTPResponse(connection) as response:
        response.begin()
        assert response.status == 200
        if reserve and response.will_close:
            raise RuntimeError("switch probe requires a persistent connection")
        return response.read().decode()


def expect_continue(connection: socket.socket) -> None:
    """确认真实 100 Continue，仅消费这条中间响应，最终响应必须另验。"""
    expected = b"HTTP/1.1 100 Continue\r\n\r\n"
    received = bytearray()
    while len(received) < len(expected):
        data = connection.recv(len(expected) - len(received))
        if not data or not expected.startswith(received + data):
            raise RuntimeError("missing HTTP 100 before body")
        received.extend(data)


def finish_response(connection: socket.socket, expected: int) -> None:
    """读完响应后再计数。已完整发送且要求关闭的请求，还须确认连接已结束。"""
    with HTTPResponse(connection) as response:
        response.begin()
        assert response.status == expected, (response.status, expected)
        body = response.read()
        if expected == 200:
            assert body.startswith(b"primary|"), "unexpected probe upstream"
            assert response.will_close and not connection.recv(1), "probe did not close"


def origin(response: str) -> tuple[str, str]:
    """仅解析隔离上游生成的正文，不能把响应头里出现的名称当成路由证据。"""
    body = response.rpartition("\r\n\r\n")[2]
    slot, _, _, pid = body.split("|")
    if slot not in ("primary", "candidate") or not re.fullmatch(r"[1-9][0-9]*", pid):
        raise RuntimeError("unknown worker or upstream")
    return slot, pid


def switch_probe(
    connect: Callable[[], socket.socket],
    fetch: Callable[[str], tuple[int, str]],
    directory: Path,
) -> dict[str, object]:
    """两次切流均按真实 worker 代次核验，排空后只允许目标节点。"""
    deadline = time.monotonic() + 90
    samples: list[tuple[str, str]] = []
    timeline = ["primary"]
    retired: set[str] = set()
    drains = []
    reused = 0

    def sample() -> tuple[str, str]:
        if (directory / "abort").exists() or time.monotonic() >= deadline:
            raise RuntimeError("switch aborted or timed out")
        status, response = fetch("/readyz" if len(samples) % 2 else "/api/probe")
        assert status == 200, f"switch status {status}"
        record = origin(response)
        assert record[1] not in retired, "retired worker returned"
        samples.append(record)
        return record

    if not __debug__:
        raise RuntimeError("switch probe requires assertions")
    assert sample()[0] == "primary"
    for marker, target in enumerate(("candidate", "primary"), 1):
        current = timeline[-1]
        (directory / str(marker)).touch(exist_ok=False)
        while not (directory / f"ready-{marker}").is_file():
            assert sample()[0] == current
            time.sleep(0.05)
        retiring = (directory / f"workers-{marker}").read_text().split()
        assert retiring and all(re.fullmatch(r"[1-9][0-9]*", p) for p in retiring)
        assert retired.isdisjoint(retiring)
        start = len(samples)
        with connect() as parked:
            pinned = origin(reuse(parked, reserve=True))
            assert pinned[0] == current and pinned[1] in retiring
            reserved_at = time.monotonic()
            (directory / f"armed-{marker}").touch(exist_ok=False)
            elapsed_ms: float | None = None
            while not (directory / f"drained-{marker}").is_file():
                slot, worker = sample()
                if worker in retiring:
                    assert slot == current, "retiring worker changed upstream"
                else:
                    assert slot == target, "new worker misrouted"
                    assert (directory / f"reload-{marker}").is_file(), (
                        "premature handoff"
                    )
                    if elapsed_ms is None:
                        elapsed_ms = (time.monotonic() - reserved_at) * 1000
                        assert origin(reuse(parked)) == pinned, (
                            "switched long connection"
                        )
                        parked.close()
                        reused += 1
                        (directory / f"observed-{marker}").touch(exist_ok=False)
                time.sleep(0.05)
            assert elapsed_ms is not None
        end = len(samples)
        retired.update(retiring)
        # 先确认旧进程已全部退出，再分别复验业务和健康路径。
        for _ in range(2):
            slot, worker = sample()
            assert slot == target and worker not in retiring
        timeline.append(target)
        drains.append(
            dict(
                retiring=retiring,
                pinned=pinned,
                start=start,
                end=end,
                park_to_new_ms=round(elapsed_ms, 3),
            )
        )
    assert timeline == ["primary", "candidate", "primary"] and reused == 2
    return dict(
        timeline=timeline,
        responses=len(samples),
        errors=0,
        reserved=len(drains),
        reused=reused,
        drains=drains,
        samples=samples,
    )


class ProbeHandler(BaseHTTPRequestHandler):
    """仅运行在无外部网络的客户端容器。模拟端点不随被测代理重载。"""

    def do_GET(self) -> None:
        address = self.server.server_address
        if not isinstance(address, tuple):
            raise RuntimeError("probe must use loopback")
        host = address[0]
        name = {"127.0.0.101": "primary", "127.0.0.102": "candidate"}[host]
        forwarded = [
            self.headers.get(key, "")
            for key in ("X-Real-IP", "X-Forwarded-Proto", "X-Probe-Worker")
        ]
        body = "|".join([name, *forwarded]).encode()
        self.send_response_only(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= 2 * 1024 * 1024 or len(self.rfile.read(length)) != length:
            raise ValueError("incomplete test body")
        self.do_GET()


class ProbeServer(ThreadingHTTPServer):
    """上游队列须能接收全部探测并发，不承担被测准入逻辑。"""

    request_queue_size = 128


def isolated_client(mode: str) -> None:
    """两台上游仅监听共享网络命名空间内的环回地址。"""
    with ExitStack() as stack:
        for suffix in (101, 102):
            server = stack.enter_context(
                ProbeServer((f"127.0.0.{suffix}", 8000), ProbeHandler)
            )
            thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            thread.start()
            stack.callback(thread.join)
            stack.callback(server.shutdown)
        client(mode)


def client(mode: str) -> None:
    """慢请求体占槽后检查另一来源、共享 NAT、全局和请求体预算。"""
    held: list[socket.socket] = []

    def connect(ip: str) -> socket.socket:
        connection = socket.socket()
        connection.settimeout(2)
        connection.bind((ip, 0))
        connection.connect(("127.0.0.1", 8080))
        return connection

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
        """先逐条确认已允许读取请求体。保持正文未完，再核对所有超额请求。"""

        def start(idx: int, expect: bool) -> socket.socket:
            c = connect(ip)
            held.append(c)
            headers = (
                f"POST {path} HTTP/1.1\r\nHost: test\r\nContent-Length: 2\r\n"
                f"X-Forwarded-For: {real or '192.0.2.' + str(idx + 1)}\r\n"
                "Connection: close\r\n"
            )
            suffix = "Expect: 100-continue\r\n\r\n" if expect else "\r\nx"
            c.sendall((headers + suffix).encode())
            return c

        assert 0 < accepted < count
        admitted = [start(idx, True) for idx in range(accepted)]
        for c in admitted:
            expect_continue(c)
            c.sendall(b"x")
        rejected = [start(idx, False) for idx in range(accepted, count)]
        for c in rejected:
            with c:
                finish_response(c, 503)
            held.remove(c)
        # 拒绝响应数对上也不足以证明其余连接仍在占槽。
        assert not select.select(held, [], [], 0)[0], "held body returned early"

    def complete() -> None:
        for c in held:
            c.sendall(b"y")
        for c in held:
            with c:
                finish_response(c, 200)
        held.clear()

    def exact_body(path: str, length: int, expected: int) -> None:
        # 正文上限独立使用另一来源，不混入同源并发的计数样本。
        with connect("127.0.0.5") as c:
            c.sendall(
                (
                    f"POST {path} HTTP/1.1\r\nHost: test\r\nContent-Length: {length}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode()
            )
            if expected == 200:
                c.sendall(b"x" * length)
            finish_response(c, expected)

    def clear() -> None:
        for connection in held:
            connection.close()
        held.clear()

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
            summary = switch_probe(
                lambda: connect("127.0.0.2"),
                lambda path: get("127.0.0.2", path=path),
                Path("/status"),
            )
            print(json.dumps(summary), flush=True)
            return
        if mode == "direct":
            occupy("127.0.0.2", "/api/probe", 16, 8)
            assert get("127.0.0.3")[0] == 200
            assert get("127.0.0.2")[0] == 503
            results["single_source_and_nat"] = "8 held, other source 200, same NAT 503"
            complete()
            # 全局并发测试不复用上一轮 NAT 测试中正在释放的来源计数。
            for ip in ("127.0.0.6", "127.0.0.7"):
                occupy(ip, "/api/probe", 9, 8)
            assert get("127.0.0.4")[0] == 503
            assert len(held) == 16
            complete()
            results["global"] = "16 held and completed, third source 503"
            status, body = get("127.0.0.8", "192.0.2.100")
            assert status == 200 and "127.0.0.8|http" in body, body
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
                occupy("127.0.0.2", path, 8, 4)
                assert get("127.0.0.2", path=path)[0] == 503
                occupy("127.0.0.3", path, 5, 4)
                assert get("127.0.0.4", path=path)[0] == 503
            for path in ("/api/probe", "/livez", "/readyz", "/healthz"):
                assert get("127.0.0.2", path=path)[0] == 200
            assert len(held) == 16
            complete()
            for path in ("/api/v1/web/messages/import", "/api/v1/web/messages/send"):
                exact_body(path, 1024 * 1024, 200)
                exact_body(path, 1024 * 1024 + 1, 413)
            results["body_limit"] = (
                "1 MiB completed, larger bodies rejected on both paths"
            )
            for path in ("/api/v2/notify/preview", "/mcp"):
                exact_body(path, 65536, 200)
                exact_body(path, 65537, 413)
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
    from api_upstream import (
        DRAIN_WORKERS,
        READ_WORKERS,
        bootstrap,
        mount_probe,
        replace_checked,
    )
    from render_trusted_proxy_conf import render

    run_id = os.environ.get("G2_DISPOSABLE_RUN", "")
    if run_id and not re.fullmatch("[a-zA-Z0-9_-]{12,80}", run_id):
        raise RuntimeError("invalid disposable run")

    def docker(*arguments: str) -> subprocess.CompletedProcess[str]:
        if run_id and arguments[0] == "run":
            arguments = (
                "run",
                "--pull=never",
                "--label",
                f"org.sms.g2.run={run_id}",
                *arguments[1:],
            )
        result = subprocess.run(
            [str(ROOT / "scripts/docker_public.sh"), "run", "--", "docker", *arguments],
            check=False,
            text=True,
            capture_output=True,
        )
        if result.returncode:
            raise RuntimeError(f"isolated Nginx probe failed: {result.stderr[-4000:]}")
        return result

    nginx = image_ref("frontend/Dockerfile", "nginx")
    python = image_ref("backend/Dockerfile", "python")
    with tempfile.TemporaryDirectory(prefix="sms-nginx-admission-") as directory:
        workspace = Path(directory).resolve()
        source = (ROOT / "deploy/nginx.conf").read_text()
        directory_path = workspace / "runtime-upstreams"
        assert bootstrap(directory_path) == "api"
        # 仅隔离回环上游回显前置 worker 的 PID，生产配置不增加响应头。
        source = source.replace(
            "proxy_pass http://sms_active;",
            "proxy_pass http://sms_active; proxy_set_header X-Probe-Worker $pid;",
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
            # 名称仅用于排查。创建失败时没有清理权，后续只引用本次创建返回的完整 ID。
            started = docker(
                "run",
                "--rm",
                "--detach",
                "--platform",
                "linux/amd64",
                "--name",
                name,
                "--network",
                "none",
                *(["--volume", f"{status_dir}:/status"] if mode == "direct" else []),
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
            container_id = started.stdout.strip()
            if not re.fullmatch("[0-9a-f]{64}", container_id):
                raise RuntimeError("isolated Nginx probe ID missing")
            try:
                result = docker(
                    "run",
                    "--rm",
                    "--platform",
                    "linux/amd64",
                    "--network",
                    f"container:{container_id}",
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

                def check(slot: str, *args: str, name: str = container_id) -> None:
                    script, *expected = mount_probe(slot)
                    docker("exec", name, "sh", "-ec", script, "--", *expected)
                    docker("exec", name, "nginx", "-t", *args)

                def bad_config() -> None:
                    check("api-next", "-c", "/tmp/invalid.conf")

                try:
                    replace_checked(directory_path, "api-next", bad_config)
                except RuntimeError as exc:
                    if "invalid_nginx_directive" not in str(exc):
                        raise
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
                        f"container:{container_id}",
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

                    try:
                        for marker, slot in enumerate(("api-next", "api"), 1):
                            wait_for_marker(status_dir / str(marker), work)
                            replace_checked(directory_path, slot, partial(check, slot))
                            workers = docker(
                                "exec", container_id, "sh", "-ec", READ_WORKERS
                            ).stdout.split()
                            if not workers or any(
                                not re.fullmatch(r"[1-9][0-9]*", pid) for pid in workers
                            ):
                                raise RuntimeError("invalid retiring worker set")
                            (status_dir / f"workers-{marker}").write_text(
                                " ".join(workers)
                            )
                            docker(
                                "exec",
                                container_id,
                                "timeout",
                                "45",
                                "sh",
                                "-ec",
                                RELOAD_WHEN_ARMED,
                                "--",
                                str(marker),
                            )
                            wait_for_marker(status_dir / f"armed-{marker}", work)
                            wait_for_marker(status_dir / f"observed-{marker}", work)
                            docker(
                                "exec",
                                container_id,
                                "sh",
                                "-ec",
                                DRAIN_WORKERS,
                                "--",
                                *workers,
                            )
                            (status_dir / f"drained-{marker}").touch(exist_ok=False)
                        print(work.result().stdout.strip(), flush=True)
                    finally:
                        (status_dir / "abort").touch()
            finally:
                docker("rm", "--force", container_id)


if __name__ == "__main__":
    if (
        len(sys.argv) == 3
        and sys.argv[1] == "--client"
        and sys.argv[2] in {"direct", "external", "switch"}
    ):
        isolated_client(sys.argv[2])
    elif len(sys.argv) == 1:
        main()
    else:
        raise SystemExit("usage: python scripts/verify_nginx_admission.py")
