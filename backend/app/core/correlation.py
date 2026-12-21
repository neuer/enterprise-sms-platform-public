"""HTTP、异步任务、Outbox 与外部回调共用的安全关联 ID。"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from uuid import UUID, uuid4

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.auth.principal_context import audit_principal_scope
from app.request_credentials import request_credentials

REQUEST_ID_HEADER = "X-Request-ID"
TASK_HEADER = "correlation_id"
_correlation_id: ContextVar[UUID | None] = ContextVar("correlation_id", default=None)


def parse_correlation_id(value: object) -> UUID | None:
    """只接受非 nil 的规范 UUID，拒绝任意日志字段注入。"""

    if not isinstance(value, (str, UUID)):
        return None
    try:
        parsed = value if isinstance(value, UUID) else UUID(value)
    except (ValueError, AttributeError):
        return None
    if parsed.int == 0:
        return None
    return parsed


def current_correlation_id(*, create: bool = True) -> UUID | None:
    """读取当前关联 ID；无上下文的生产者可获得新的安全 UUID。"""

    current = _correlation_id.get()
    if current is not None or not create:
        return current
    return uuid4()


@contextmanager
def correlation_scope(value: UUID | str | None = None) -> Generator[UUID, None, None]:
    """在当前执行上下文中绑定关联 ID，并保证离开时恢复原上下文。"""

    correlation_id = parse_correlation_id(value) or uuid4()
    token = _correlation_id.set(correlation_id)
    try:
        yield correlation_id
    finally:
        _correlation_id.reset(token)


def bind_correlation_id(value: object) -> tuple[UUID, Token[UUID | None]]:
    """供 Celery signal 在任务生命周期内绑定上下文。"""

    correlation_id = parse_correlation_id(value) or uuid4()
    return correlation_id, _correlation_id.set(correlation_id)


def reset_correlation_id(token: Token[UUID | None]) -> None:
    """恢复 Celery worker 的前一个上下文，避免 prefork 任务间串号。"""

    _correlation_id.reset(token)


def correlation_headers() -> dict[str, str]:
    """生成 Celery 消息头；不得包含请求正文、凭据或主体快照。"""

    correlation_id = current_correlation_id()
    assert correlation_id is not None
    return {TASK_HEADER: str(correlation_id)}


class CorrelationIdMiddleware:
    """在原 ASGI 任务内建立审计上下文，流式响应不复制消息或开子任务。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        requested = parse_correlation_id(request.headers.get(REQUEST_ID_HEADER))
        with (
            audit_principal_scope(),
            correlation_scope(requested) as correlation_id,
            request_credentials(),
        ):
            request.state.correlation_id = correlation_id

            async def respond(message: Message) -> None:
                if message["type"] == "http.response.start":
                    MutableHeaders(scope=message)[REQUEST_ID_HEADER] = str(correlation_id)
                await send(message)

            await self.app(scope, receive, respond)
