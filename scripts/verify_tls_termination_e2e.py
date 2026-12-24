#!/usr/bin/env python3
"""真实 TLS 终结拓扑 E2E：HTTPS 反向代理 → Web Nginx → Uvicorn。

只使用标准库与临时自签名证书，不发送真实凭据或公网地址。验证：
1. 受信 TLS 终结器后的真实客户端 IP 恢复（Nginx access log 的 $remote_addr）；
2. 外部 HTTPS canonical origin 下 login/refresh/logout 成功，Refresh Cookie 带 Secure；
3. 结束时恢复直连模式并重启 Web，不遗留受信代理配置。
"""

from __future__ import annotations

import argparse
import http.client
import http.server
import ipaddress
import json
import os
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy" / "scripts"))

from render_trusted_proxy_conf import ensure_output_parent, render  # noqa: E402

SIMULATED_CLIENTS = ("203.0.113.7", "203.0.113.8")
TAB_ID = "00000000000000000000000000000001"


class TlsProxyHandler(http.server.BaseHTTPRequestHandler):
    """把 HTTPS 请求转发到 Web Nginx，模拟可信 TLS 终结器。"""

    web_port = 18080

    def _forward(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        connection = http.client.HTTPConnection("127.0.0.1", self.web_port, timeout=15)
        headers = {
            key: value
            for key, value in self.headers.items()
            if key.casefold()
            not in {"connection", "proxy-connection", "transfer-encoding", "content-length"}
        }
        headers["X-Forwarded-For"] = self.headers.get("X-Simulated-Client", "203.0.113.7")
        headers["X-Forwarded-Proto"] = "https"
        try:
            connection.request(
                self.command,
                self.path,
                body=body,
                headers=headers,
            )
            response = connection.getresponse()
            payload = response.read()
            self.send_response(response.status)
            for name, value in response.getheaders():
                if name.casefold() not in {"connection", "transfer-encoding"}:
                    self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        finally:
            connection.close()

    do_GET = _forward
    do_POST = _forward

    def log_message(self, _format: str, *args: object) -> None:
        return


def _start_proxy(web_port: int) -> tuple[http.server.ThreadingHTTPServer, int]:
    TlsProxyHandler.web_port = web_port
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    with tempfile.TemporaryDirectory() as directory:
        cert = Path(directory) / "cert.pem"
        key = Path(directory) / "key.pem"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(key),
                "-out",
                str(cert),
                "-days",
                "1",
                "-subj",
                "/CN=smslocal",
                "-addext",
                "subjectAltName=DNS:smslocal,IP:127.0.0.1",
            ],
            check=True,
            capture_output=True,
        )
        context.load_cert_chain(str(cert), str(key))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TlsProxyHandler)
    try:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
    except Exception:
        server.server_close()
        raise
    return server, server.server_port


def _https_request(
    port: int,
    method: str,
    path: str,
    *,
    body: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    context = ssl._create_unverified_context()
    connection = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=15)
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    request_headers = {
        "Host": f"smslocal:{port}",
        "Content-Type": "application/json",
    }
    request_headers.update(headers or {})
    try:
        connection.request(method, path, body=payload, headers=request_headers)
        response = connection.getresponse()
        data = response.read()
        result_headers = {name.casefold(): value for name, value in response.getheaders()}
        return response.status, result_headers, data
    finally:
        connection.close()


def _gateway(project: str) -> str:
    """读取 web 容器默认路由网关（宿主→容器发布端口的实际源地址）。"""

    if os.environ.get("G2_DISPOSABLE_RUN"):
        from g2_loopback import ingress_address

        return ingress_address(project)

    output = subprocess.check_output(
        ["docker", "exec", f"{project}-web-1", "cat", "/proc/net/route"],
        text=True,
    )
    for line in output.splitlines()[1:]:
        fields = line.split()
        if len(fields) >= 3 and fields[1] == "00000000":
            return socket.inet_ntoa(struct.pack("<L", int(fields[2], 16)))
    raise RuntimeError("TLS E2E cannot resolve web default route gateway")


def _restart_web(project: str, web_port: int, content: str) -> None:
    """切换代理配置后，经同一回环入口确认 Nginx 就绪。只轮询无凭据的静态页。"""
    target = Path(
        os.environ.get(
            "SMS_TRUSTED_PROXY_CONF",
            "/usr/local/share/sms-platform/trusted-proxies.conf",
        )
    )
    ensure_output_parent(target.parent)
    target.write_text(content, encoding="utf-8")
    subprocess.run(
        ["docker", "restart", f"{project}-web-1"],
        check=True,
        capture_output=True,
    )
    # G2 回环转发器在 Web 重启期间仍接受 TCP 连接，须读到真正的 HTTP 响应。
    deadline = time.monotonic() + 15
    while (remaining := deadline - time.monotonic()) > 0:
        connection = http.client.HTTPConnection("127.0.0.1", web_port, timeout=min(1, remaining))
        try:
            connection.request("HEAD", "/")
            status = connection.getresponse().status
        except (ConnectionError, TimeoutError):
            pass
        else:
            if status != 200:
                raise RuntimeError(f"TLS E2E Web readiness failed: {status}")
            return
        finally:
            connection.close()
        time.sleep(min(0.2, max(0, deadline - time.monotonic())))
    raise RuntimeError("TLS E2E Web readiness timeout")


def _access_log_tail(project: str, lines: int = 80) -> str:
    return subprocess.check_output(
        ["docker", "logs", "--tail", str(lines), f"{project}-web-1"],
        stderr=subprocess.PIPE,
        text=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", required=True)
    parser.add_argument("--web-port", type=int, required=True)
    parser.add_argument(
        "--mock-password-file",
        default=str(ROOT / "deploy/secrets/ldap_bind_password"),
    )
    arguments = parser.parse_args()
    web_port = arguments.web_port
    mock_password = Path(arguments.mock_password_file).read_text(encoding="utf-8").strip()
    # 本次转发器只能提供一个 IPv4 地址，不能传入 CIDR 列表或任意配置文本。
    gateway = ipaddress.IPv4Address(_gateway(arguments.project))
    proxy_config = render("1", f"{gateway}/32")
    canonical = subprocess.check_output(
        ["git", "show", "HEAD:deploy/trusted-proxies.conf"], text=True
    )
    proxy: http.server.ThreadingHTTPServer | None = None
    try:
        _restart_web(arguments.project, web_port, proxy_config)
        proxy, proxy_port = _start_proxy(web_port)
        login_headers = {
            "X-Simulated-Client": SIMULATED_CLIENTS[0],
            "Origin": f"https://smslocal:{proxy_port}",
        }
        status, headers, body = _https_request(
            proxy_port,
            "POST",
            "/api/v1/web/auth/login",
            body={
                "provider_code": "ad",
                "username": "operator01",
                "password": mock_password,
                "session_mode": "refresh",
                "tab_id": TAB_ID,
            },
            headers=login_headers,
        )
        if status != 200:
            raise RuntimeError(f"TLS E2E login failed: {status}")
        set_cookie = headers.get("set-cookie", "")
        if "Secure" not in set_cookie:
            raise RuntimeError("TLS E2E refresh cookie missing Secure")
        login_data = json.loads(body.decode("utf-8"))
        access_token = login_data.get("token")
        if not isinstance(access_token, str) or not access_token:
            raise RuntimeError("TLS E2E login omitted access token")

        refresh_headers = {
            "X-Simulated-Client": SIMULATED_CLIENTS[1],
            "Origin": f"https://smslocal:{proxy_port}",
            "Cookie": set_cookie.split(";", maxsplit=1)[0],
        }
        status, _headers, _body = _https_request(
            proxy_port,
            "POST",
            "/api/v1/web/auth/refresh",
            body={"tab_id": TAB_ID},
            headers=refresh_headers,
        )
        if status != 200:
            raise RuntimeError(f"TLS E2E refresh failed: {status}")

        status, _headers, _body = _https_request(
            proxy_port,
            "POST",
            "/api/v1/web/auth/logout",
            headers={
                "X-Simulated-Client": SIMULATED_CLIENTS[0],
                "Origin": f"https://smslocal:{proxy_port}",
                "Authorization": f"Bearer {access_token}",
            },
        )
        if status != 200:
            raise RuntimeError(f"TLS E2E logout failed: {status}")

        log_tail = _access_log_tail(arguments.project)
        for simulated in SIMULATED_CLIENTS:
            if simulated not in log_tail:
                raise RuntimeError(
                    f"TLS E2E real client IP not restored: missing {simulated} in nginx access log"
                )
    finally:
        try:
            if proxy is not None:
                proxy.shutdown()
                proxy.server_close()
        finally:
            _restart_web(arguments.project, web_port, canonical)
    print("TLS termination E2E passed: real client IP restored, https canonical origin ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
