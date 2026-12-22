"""专用 G2 的回环入口。三个固定目标仅由宿主向无默认路由的 Mock 网络发起连接。"""

from __future__ import annotations

import contextlib
import ipaddress
import itertools
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO

HEADER = struct.Struct("!IIB")
CHUNK = 32768
TARGETS = (("api", 8000), ("web", 8080), ("mock-vendor", 9028))
PORTS = ("API_PORT", "WEB_PORT", "MOCK_VENDOR_PORT")
CLOSE, DATA, OPEN = 0, 1, 2


class Pipe:
    """Docker 标准输入输出承载并发连接，只传字节，禁止写入请求日志或磁盘。"""

    def __init__(self, output: IO[bytes]) -> None:
        self.output = output
        self.lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.connections: dict[int, socket.socket] = {}

    def emit(self, key: int, op: int, data: bytes = b"") -> None:
        with self.write_lock:
            self.output.write(HEADER.pack(key, len(data), op) + data)
            self.output.flush()

    def close(self, key: int) -> None:
        with self.lock:
            conn = self.connections.pop(key, None)
        if conn:
            with contextlib.suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
            conn.close()

    def attach(self, key: int, conn: socket.socket, endpoint: int | None = None) -> None:
        with self.lock:
            if key in self.connections or len(self.connections) >= 256:
                conn.close()
                raise ValueError("invalid isolated connection")
            self.connections[key] = conn
        conn.settimeout(90)

        def pump() -> None:
            try:
                if endpoint is not None:
                    self.emit(key, OPEN + endpoint)
                while data := conn.recv(CHUNK):
                    self.emit(key, DATA, data)
            except (OSError, ValueError):
                pass
            finally:
                self.close(key)
                with contextlib.suppress(OSError, ValueError):
                    self.emit(key, CLOSE)

        threading.Thread(target=pump, daemon=True).start()

    def receive(self, source: IO[bytes], *, remote: bool) -> None:
        while header := source.read(HEADER.size):
            if len(header) != HEADER.size:
                raise EOFError("incomplete frame header")
            key, size, op = HEADER.unpack(header)
            if size > CHUNK or (op != DATA and size):
                raise ValueError("invalid frame")
            data = source.read(size)
            if len(data) != size:
                raise EOFError("incomplete frame")
            if op == CLOSE:
                self.close(key)
            elif op == DATA:
                with self.lock:
                    conn = self.connections.get(key)
                if conn:
                    try:
                        conn.sendall(data)
                    except OSError:
                        self.close(key)
            elif remote and OPEN <= op < OPEN + len(TARGETS):
                try:
                    self.attach(key, socket.create_connection(TARGETS[op - OPEN], timeout=3))
                except OSError:
                    self.emit(key, CLOSE)
            else:
                raise ValueError("unexpected endpoint")


def _docker(*args: str) -> str:
    return subprocess.check_output(["docker", *args], text=True, timeout=30).strip()


def ingress_address(project: str, *, second: bool = False) -> str:
    """TLS 终结实验只信任本轮测试转发器的精确入口地址。"""
    from g2_scope import check_environment, usable_host

    expected, run = check_environment(os.environ)
    if project != expected:
        raise ValueError("wrong project")
    fmt = (
        '{{index .Config.Labels "org.sms.g2.run"}} '
        '{{(index .NetworkSettings.Networks "' + project + '_ingress").IPAddress}}'
    )
    owner, ip = _docker(
        "container",
        "inspect",
        "--format",
        fmt,
        project + ("-g2-origin" if second else "-g2-link"),
    ).split()
    network = ipaddress.IPv4Network(os.environ["SMS_INGRESS_SUBNET"])
    reserved = {os.environ[f"SMS_{svc}_INGRESS_IPV4"] for svc in ("API", "WEB")}
    if owner != run or ip in reserved or not usable_host(network, ipaddress.IPv4Address(ip)):
        raise ValueError("unowned link")
    return ip


def _command(*, second: bool = False) -> list[str]:
    from g2_scope import check_environment, verify

    verify("after", os.environ)
    project, run = check_environment(os.environ)
    networks = [f"{project}_{name}" for name in ("ingress", "default")]
    for network in networks:
        fmt = '{{.Internal}} {{index .Labels "org.sms.g2.run"}}'
        if _docker("network", "inspect", "--format", fmt, network) != f"true {run}":
            raise RuntimeError("network is not isolated")
    return [
        "docker",
        "run",
        "-i",
        "--name",
        project + ("-g2-origin" if second else "-g2-link"),
        "--rm",
        "--pull",
        "never",
        "--network",
        networks[0],
        "--network",
        networks[1],
        "--label",
        "org.sms.g2.run=" + run,
        "--read-only",
        "--user",
        "65534",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--entrypoint",
        "/usr/local/bin/python",
        os.environ["SMS_API_IMAGE"],
        "-B",
        "-I",
        "-c",
        Path(__file__).read_text(),
        "remote",
    ]


def host(directory: Path, *, second: bool = False) -> None:
    """在 Compose 启动成功后开启三个回环监听器；进程退出时关闭只属本轮的子进程。"""
    ready = directory / "ready"
    stop = directory / "stop"
    while not (directory / "start").exists():
        if stop.exists():
            return
        time.sleep(0.1)
    command = _command(second=second)
    keys = itertools.count(1)
    listeners = []
    for name in ("WEB_PORT",) if second else PORTS:
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0 if second else int(os.environ[name])))
        listener.listen(128)
        listeners.append(listener)
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        if proc.stdin is None or proc.stdout is None:
            raise RuntimeError("missing docker pipe")
        target = Pipe(proc.stdin)

        def monitor() -> None:
            while proc.poll() is None:
                if stop.exists():
                    os.kill(os.getpid(), signal.SIGTERM)
                    return
                time.sleep(0.2)

        def serve(server: socket.socket, idx: int) -> None:
            while True:
                try:
                    conn, _ = server.accept()
                except OSError:
                    if server.fileno() == -1:
                        return
                    raise
                target.attach(next(keys), conn, idx)

        try:
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
            threading.Thread(target=monitor, daemon=True).start()
            if proc.stdout.read(2) != b"OK":
                raise RuntimeError("isolated endpoint unavailable")
            project = os.environ["COMPOSE_PROJECT_NAME"]
            if second:
                if ingress_address(project, second=True) == ingress_address(project):
                    raise RuntimeError("distinct network sources required")
                (directory / "port").write_text(str(listeners[0].getsockname()[1]))
            else:
                ingress_address(project)
            for idx, sock in enumerate(listeners, start=1 if second else 0):
                threading.Thread(target=serve, args=(sock, idx), daemon=True).start()
            ready.touch()
            target.receive(proc.stdout, remote=False)
            if not stop.exists():
                raise RuntimeError("isolated endpoint closed")
        finally:
            for sock in listeners:
                sock.close()
            ready.unlink(missing_ok=True)
            proc.stdin.close()
            proc.wait(timeout=15)


if __name__ == "__main__":
    if sys.argv[1:] == ["remote"]:
        routes = Path("/proc/net/route").read_text().splitlines()[1:]
        if any(line.split()[1] == "00000000" for line in routes):
            raise SystemExit("unexpected default route")
        sys.stdout.buffer.write(b"OK")
        sys.stdout.buffer.flush()
        Pipe(sys.stdout.buffer).receive(sys.stdin.buffer, remote=True)
    elif len(sys.argv) == 3 and sys.argv[1] in {"host", "origin"}:
        host(Path(sys.argv[2]), second=sys.argv[1] == "origin")
    else:
        raise SystemExit("managed by verify_all.sh")
