"""单个 HTTP 请求内按需读取同一版本的服务间连接凭据。"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

# 仅覆盖 API 只读挂载的连接密码与签名上下文。不缓存用户凭据或加密密钥。
_PATHS = frozenset(
    Path("/run/secrets") / name
    for name in (
        "db_auth_password",
        "db_accept_password",
        "redis_control_password",
        "redis_auth_password",
        "audit_context_key",
    )
)
type _Values = dict[Path, str]
_request: ContextVar[tuple[weakref.ReferenceType[asyncio.Task[object]], _Values] | None] = (
    ContextVar("api_file_scope", default=None)
)


@contextmanager
def request_credentials() -> Iterator[None]:
    """只在当前异步任务有效。响应完成、异常和取消均清空。"""
    values: _Values = {}
    task = asyncio.current_task()
    if task is None:
        yield
        return
    token = _request.set((weakref.ref(task), values))
    try:
        yield
    finally:
        values.clear()
        _request.reset(token)


def connection_credentials(path: Path) -> _Values | None:
    """子任务、线程、后台进程及非标准文件不复用请求内容。"""
    item = _request.get()
    if item is None or path not in _PATHS:
        return None
    try:
        if (task := item[0]()) is not None and task is asyncio.current_task():
            return item[1]
    except RuntimeError:
        return None
    return None
