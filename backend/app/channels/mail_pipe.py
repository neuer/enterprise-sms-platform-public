"""父子进程私有的有界流。命令行、环境变量、日志与队列均不承载邮件内容。"""

from __future__ import annotations

import socket
import struct
import sys
from pathlib import Path
from time import monotonic

from app.notify.plan import decode, encode

MAX = 1048576
CLOSE = 2.0
GRACE = 5.0
PROBE = 5.0


def start_id(pid: int) -> str:
    """Linux 子进程由内核启动 tick 和握手 nonce 共同识别。"""
    if not sys.platform.startswith("linux"):
        return "portable"
    raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    _, separator, tail = raw.rpartition(")")
    fields = tail.split()
    if (
        not raw.startswith(f"{pid} (")
        or not separator
        or len(fields) <= 19
        or not fields[19].isdigit()
    ):
        raise ValueError("unverified process identity")
    return fields[19]


def delay(limit: float | None) -> float | None:
    if limit is None:
        return None
    left = limit - monotonic()
    if left <= 0:
        raise TimeoutError()
    return left


def write(sock: socket.socket, msg: list[object], until: float) -> None:
    body = encode(msg)
    if not 0 < len(body) <= MAX:
        raise ValueError()
    sock.settimeout(delay(until))
    sock.sendall(struct.pack(">I", len(body)) + body)


def read(sock: socket.socket, until: float | None) -> list[object]:
    def take(length: int) -> bytes:
        if not 0 < length <= MAX:
            raise ValueError()
        got = bytearray()
        while len(got) < length:
            sock.settimeout(delay(until))
            data = sock.recv(length - len(got))
            if not data:
                raise EOFError()
            got.extend(data)
        return bytes(got)

    size = int(struct.unpack(">I", take(4))[0])
    message = decode(take(size), MAX)
    if not isinstance(message, list):
        raise ValueError()
    return message
