"""隐式 TLS 下的单收件人事务。仅 DATA 后可信的最终 250 计为已受理。"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app.channels.invocation import PolicyError, Unconfirmed
from app.channels.mail import address, domain, mime
from app.channels.transport import MailSocket
from app.notify.plan import decode
from app.settings import read_secret_file

_CREDENTIALS = Path("/run/secrets/channel_smtp_credentials")
_LIMIT = 4096
_LINE = re.compile(rb"([2-5][0-9]{2})([- ])([\x20-\x7e]*)\r\n")


@dataclass(frozen=True, slots=True, repr=False)
class Relay:
    host: str
    sender: str
    login: str
    password: str

    @classmethod
    def load(cls, mock: bool) -> Relay:
        raw = decode(read_secret_file(_CREDENTIALS).encode(), 65536)
        if mock:
            if not isinstance(raw, dict) or set(raw) != {"mock"} or raw["mock"] is not True:
                raise PolicyError()
            return cls("relay.invalid", "notify@relay.invalid", "synthetic", "mock")
        if not isinstance(raw, dict) or set(raw) != {"host", "sender", "login", "password"}:
            raise PolicyError()
        if any(
            not isinstance(v, str) or not 0 < len(v) <= 254 or not v.isprintable()
            for v in raw.values()
        ):
            raise PolicyError()
        return cls(domain(raw["host"]), address(raw["sender"]), raw["login"], raw["password"])


class Stream(Protocol):
    def recv(self, amount: int, /) -> bytes: ...
    def sendall(self, body: bytes, /) -> None: ...
    def settimeout(self, seconds: float, /) -> None: ...


class Synthetic:
    """无网络响应序列。使用相同帧解析和 MIME 逻辑，不保留地址或报文。"""

    def __init__(self) -> None:
        self._replies = iter(
            (
                b"220 ready",
                b"250-local",
                b"250 AUTH PLAIN",
                b"235 ok",
                b"250 ok",
                b"250 ok",
                b"354 go",
                b"250 accepted",
            )
        )

    def recv(self, amount: int) -> bytes:
        return next(self._replies) + b"\r\n"

    def sendall(self, body: bytes) -> None:
        pass

    def settimeout(self, seconds: float) -> None:
        pass


def _reply(stream: Stream, clock: MailSocket, expected: int) -> list[bytes]:
    """限制单行和整个答复。禁用 SMTP pipelining，额外答复不能跨命令复用。"""
    lines = []
    buf = b""
    total = 0
    while True:
        if b"\n" not in buf:
            if len(buf) >= _LIMIT:
                raise Unconfirmed()
            stream.settimeout(clock.timeout())
            part = stream.recv(_LIMIT - len(buf))
            if not part:
                raise Unconfirmed()
            total += len(part)
            if total > 65536:
                raise Unconfirmed()
            buf += part
            continue
        line, _, buf = buf.partition(b"\n")
        match = _LINE.fullmatch(line + b"\n")
        if not match or len(line) + 1 > _LIMIT or int(match[1]) != expected:
            raise Unconfirmed()
        lines.append(match[3])
        if match[2] == b" ":
            if buf:
                raise Unconfirmed()
            return lines


def transaction(stream: Stream, clock: MailSocket, relay: Relay, recipient: str, body: str) -> None:
    """不接受任意信封参数。失败后不再次连接、换地址或重发。"""
    raw = mime(recipient, relay.sender, body)

    def send(frame: bytes, code: int) -> list[bytes]:
        stream.settimeout(clock.timeout())
        stream.sendall(frame + b"\r\n")
        return _reply(stream, clock, code)

    _reply(stream, clock, 220)
    capabilities = send(b"EHLO notify.invalid", 250)
    if not any(
        line.upper().split()[:1] == [b"AUTH"] and b"PLAIN" in line.upper().split()[1:]
        for line in capabilities[1:]
    ):
        raise Unconfirmed()
    token = base64.b64encode(b"\0" + relay.login.encode() + b"\0" + relay.password.encode())
    send(b"AUTH PLAIN " + token, 235)
    send(b"MAIL FROM:<" + relay.sender.encode("ascii") + b">", 250)
    send(b"RCPT TO:<" + recipient.encode("ascii") + b">", 250)
    send(b"DATA", 354)
    if not raw.endswith(b"\r\n"):
        raise PolicyError()
    send(raw.replace(b"\r\n.", b"\r\n..") + b".", 250)
    clock.timeout()


def run(clock: MailSocket, recipient: str, body: str, mock: bool) -> str:
    """线程任务只返回封闭结果。任何不确定答复都交由数据库收敛。"""
    try:
        relay = Relay.load(mock)
        mime(recipient, relay.sender, body)
    except (PolicyError, ValueError, RuntimeError, OSError):
        return "policy"
    try:
        stream: Stream = Synthetic() if mock else clock.connect(relay.host)
        transaction(stream, clock, relay, recipient, body)
        return "accepted"
    except (Unconfirmed, OSError, RuntimeError, ValueError):
        return "unknown"
    finally:
        clock.close()
