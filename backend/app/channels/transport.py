"""所有通道 HTTP 请求的唯一出口。目标按类型构造，HTTP 错误不携带地址和原文。"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import socket
import ssl
from contextlib import suppress
from dataclasses import dataclass, field
from threading import Lock
from time import monotonic
from typing import Literal
from urllib.parse import urlencode

import httpx

from app.channels.invocation import Invocation, PolicyError, Unconfirmed
from app.core.sensitive_http import sensitive_http_request
from app.notify.plan import encode
from app.settings import Settings

WECOM = "qyapi.weixin.qq.com"
MAX_RESPONSE = 65536
type WeCom = Literal["token", "application", "robot"]
type Operation = Literal["token", "application", "robot", "webhook"]
_ROUTES: dict[WeCom, tuple[str, str, tuple[str, ...]]] = {
    "token": ("GET", "/cgi-bin/gettoken", ("corpid", "corpsecret")),
    "robot": ("POST", "/cgi-bin/webhook/send", ("key",)),
    "application": ("POST", "/cgi-bin/message/send", ("access_token",)),
}


@dataclass(slots=True, repr=False)
class MockReply:
    status: int = 200
    body: bytes = b'{"errcode":0,"msgid":"synthetic"}'
    encoding: str = "identity"
    declared: int | None = None


@dataclass(slots=True, repr=False)
class MockWire:
    """与真传输共用目标、长度和协议判断。只记录操作名，永远不解析真实 DNS。"""

    replies: list[MockReply] = field(default_factory=list)
    addresses: tuple[str, ...] = ("2000::1",)
    operations: list[str] = field(default_factory=list)

    def response(self, operation: Operation) -> httpx.Response:
        self.operations.append(operation)
        if self.replies:
            reply = self.replies.pop(0)
        elif operation == "webhook":
            reply = MockReply(body=encode({"accepted": True}))
        elif operation == "robot":
            reply = MockReply(body=encode({"errcode": 0, "errmsg": "ok"}))
        elif operation == "token":
            reply = MockReply(
                body=encode(
                    {"errcode": 0, "access_token": "synthetic-app-token", "expires_in": 7200}
                )
            )
        else:
            reply = MockReply()
        headers = {"Content-Encoding": reply.encoding}
        if reply.declared is not None:
            headers["Content-Length"] = str(reply.declared)
        return httpx.Response(reply.status, headers=headers, stream=httpx.ByteStream(reply.body))


def vetted_ips(addresses: tuple[str, ...]) -> tuple[str, ...]:
    """任一解析结果不安全即整组拒绝。只将已验证 IP 交给连接层。"""
    accepted: list[str] = []
    if not addresses or len(addresses) > 128:
        raise PolicyError("missing or excessive resolution")
    for raw in addresses:
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            raise PolicyError("invalid address") from None
        if (
            not ip.is_global
            or ip.is_loopback
            or ip.is_multicast
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_unspecified
            or ip.is_private
            or "%" in raw
            or isinstance(ip, ipaddress.IPv6Address)
            and (
                ip.ipv4_mapped is not None
                or ip.sixtofour is not None
                or ip.teredo is not None
                or ip in ipaddress.ip_network("64:ff9b::/96")
            )
        ):
            raise PolicyError("disallowed resolution")
        if str(ip) not in accepted:
            accepted.append(str(ip))
    return tuple(accepted)


async def _resolve(host: str) -> tuple[str, ...]:
    rows = await asyncio.get_running_loop().getaddrinfo(
        host, 443, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    return tuple(str(address[0]) for _, _, _, _, address in rows)


def validate_network(settings: Settings, mock: MockWire | None) -> None:
    """测试和开发只能使用无网络替身，正式配置不得降级到模拟成功。"""
    if (
        settings.sms_component != "channel"
        or settings.db_runtime_role != "channel"
        or settings.redis_broker_role != "channel"
        or settings.notify_flags.get("channel") is not True
    ):
        raise PolicyError("channel disabled")
    if settings.environment in ("development", "test"):
        if settings.channel_mock is not True or type(mock) is not MockWire:
            raise PolicyError("mock is required")
    elif (
        settings.environment != "production"
        or settings.channel_mock is not False
        or mock is not None
        or any(
            v
            for k, v in os.environ.items()
            if k.lower() in {"http_proxy", "https_proxy", "all_proxy"}
        )
    ):
        raise PolicyError("direct channel only")


async def _bounded(response: httpx.Response) -> bytes:
    """只读未压缩的原始响应，声明长度与实际长度均受约束。"""
    try:
        headers = response.headers
        size = headers.get("content-length")
        if (
            response.status_code != 200
            or sum(len(k) + len(v) + 4 for k, v in headers.raw) > 16384
            or headers.get("content-encoding", "identity").lower() != "identity"
            or size is not None
            and (
                not re.fullmatch("[0-9]{1,5}", size)
                or int(size) > MAX_RESPONSE
                or "transfer-encoding" in headers
            )
        ):
            raise Unconfirmed()
        buf = bytearray()
        async for chunk in response.aiter_raw():
            if len(buf) + len(chunk) > MAX_RESPONSE:
                raise Unconfirmed()
            buf.extend(chunk)
        if size is not None and len(buf) != int(size):
            raise Unconfirmed()
        return bytes(buf)
    finally:
        await response.aclose()


async def _direct(settings: Settings, permit: Invocation, request: httpx.Request) -> bytes:
    """只连选好的 IP。不会尝试其他 IP、读取环境代理或跟随重定向。"""
    validate_network(settings, None)
    timeout = permit.remaining()
    request.extensions["timeout"] = dict.fromkeys(("read", "write", "connect", "pool"), timeout)
    with sensitive_http_request():
        transport = httpx.AsyncHTTPTransport(
            verify=True,
            trust_env=False,
            retries=0,
            http2=False,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
        )
        async with httpx.AsyncClient(
            transport=transport, follow_redirects=False, trust_env=False, timeout=timeout
        ) as client:
            permit.remaining()
            response = await client.send(request, stream=True, follow_redirects=False)
            return await _bounded(response)


async def exchange(
    settings: Settings,
    permit: Invocation,
    operation: WeCom,
    query: dict[str, str],
    body: bytes,
    wire: MockWire | None,
) -> bytes:
    """固定企微方法、主机、443 端口和路径。每个授权只消费一次。"""
    validate_network(settings, wire)
    if operation not in _ROUTES or type(permit) is not Invocation:
        raise PolicyError("unknown operation")
    method, path, fields = _ROUTES[operation]
    if (
        set(query) != set(fields)
        or any(not re.fullmatch(r"[A-Za-z0-9._~-]{1,2048}", v) for v in query.values())
        or bool(body) != (method == "POST")
        or len(body) > 65536
    ):
        raise PolicyError("invalid request")
    permit.consume("wecom_bot" if operation == "robot" else "wecom_app", token=operation == "token")
    try:
        async with asyncio.timeout(permit.remaining()):
            addresses = wire.addresses if wire is not None else await _resolve(WECOM)
            pin = vetted_ips(addresses)[0]
            url = httpx.URL(
                scheme="https", host=pin, port=443, path=path, query=urlencode(query).encode()
            )
            request = httpx.Request(
                method,
                url,
                headers={
                    "Host": WECOM,
                    "Accept-Encoding": "identity",
                    "Content-Type": "application/json",
                    "Connection": "close",
                },
                content=body,
                extensions={"sni_hostname": WECOM},
            )
            permit.remaining()
            if wire is not None:
                return await _bounded(wire.response(operation))
            return await _direct(settings, permit, request)
    except (httpx.HTTPError, OSError, TimeoutError, ValueError, RuntimeError):
        raise Unconfirmed() from None


async def webhook(
    settings: Settings,
    permit: Invocation,
    aid: int,
    binding: str,
    body: bytes,
    wire: MockWire | None,
) -> bytes:
    """只连预登记目标。每次重核整个别名版本和全部地址，禁止客户端传路径或请求头。"""
    from app.channels.targets import match

    validate_network(settings, wire)
    approved = match(settings, aid, "webhook", binding=binding)
    if permit.bucket != "webhook-" + approved.account or not 0 < len(body) <= 65536:
        raise PolicyError()
    permit.consume("webhook")
    host = approved.host
    try:
        async with asyncio.timeout(permit.remaining()):
            answers = wire.addresses if wire is not None else await _resolve(host)
            pin = vetted_ips(answers)[0]
            request = httpx.Request(
                "POST",
                httpx.URL(scheme="https", host=pin, port=443, path=approved.path),
                content=body,
                headers={
                    "Host": host,
                    "Accept-Encoding": "identity",
                    "Connection": "close",
                    "Content-Type": "application/json",
                },
                extensions={"sni_hostname": host},
            )
            permit.remaining()
            if wire is not None:
                return await _bounded(wire.response("webhook"))
            return await _direct(settings, permit, request)
    except PolicyError:
        raise
    except (httpx.HTTPError, OSError, TimeoutError, ValueError, RuntimeError):
        raise Unconfirmed() from None


def mail_tls_context() -> ssl.SSLContext:
    """沿用系统信任链。最低版本为 TLS 1.2，保留系统更严格的版本限制。"""
    context = ssl.create_default_context()
    if context.minimum_version <= ssl.TLSVersion.TLSv1_2:
        context.minimum_version = ssl.TLSVersion.TLSv1_2
    elif context.minimum_version == ssl.TLSVersion.TLSv1_3:
        context.minimum_version = ssl.TLSVersion.TLSv1_3
    else:
        raise PolicyError()
    maximum = context.maximum_version
    if maximum != ssl.TLSVersion.MAXIMUM_SUPPORTED and maximum < context.minimum_version:
        raise PolicyError()
    return context


class MailSocket:
    """记录当前连接，允许监控线程在总截止到达时中断连接和 TLS 握手。"""

    def __init__(self, deadline: float) -> None:
        self.deadline = deadline
        self._lock = Lock()
        self._closed = False
        self._socket: socket.socket | None = None

    def timeout(self) -> float:
        delay = self.deadline - monotonic()
        if not 0 < delay <= 10.0:
            raise TimeoutError
        return delay

    def _set(self, sock: socket.socket) -> None:
        if self._closed:
            sock.close()
            raise TimeoutError
        self._socket = sock

    def secure(self, sock: socket.socket, ctx: ssl.SSLContext, name: str) -> ssl.SSLSocket:
        """登记套接字后再握手。拒绝低于 TLS 1.2 或关闭证书、名称校验的上下文。"""
        with self._lock:
            self._set(sock)
            if (
                ctx.minimum_version < ssl.TLSVersion.TLSv1_2
                or not ctx.check_hostname
                or ctx.verify_mode != ssl.CERT_REQUIRED
            ):
                raise PolicyError()
            channel = ctx.wrap_socket(sock, server_hostname=name, do_handshake_on_connect=False)
            self._set(channel)
        channel.settimeout(self.timeout())
        channel.do_handshake()
        channel.settimeout(self.timeout())
        return channel

    def connect(self, name: str) -> ssl.SSLSocket:
        """只接受部署文件中的 TLS Relay。开发与测试进程在 DNS 解析之前拦截。"""
        from app.settings import get_settings

        validate_network(get_settings(), None)
        self.timeout()
        rows = socket.getaddrinfo(name, 465, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        target = vetted_ips(tuple(str(r[4][0]) for r in rows))[0]
        family = socket.AF_INET6 if ":" in target else socket.AF_INET
        raw = socket.socket(family, socket.SOCK_STREAM)
        with self._lock:
            self._set(raw)
        raw.settimeout(self.timeout())
        raw.connect((target, 465))
        return self.secure(raw, mail_tls_context(), name)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            active, self._socket = self._socket, None
        if active is not None:
            with suppress(OSError):
                active.shutdown(socket.SHUT_RDWR)
            with suppress(OSError):
                active.close()
