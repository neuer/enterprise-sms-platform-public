"""短信直接受理时在同一协程内短期复用已借出的连接。每个业务事务仍独立提交。"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from threading import BoundedSemaphore
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncConnection

if TYPE_CHECKING:
    from app.core.runtime_resources import ManagedAsyncEngine

# 不占满 API 每个进程的 8+2 预算，其余请求、并发子任务和非受理角色继续走普通池。
_slots = BoundedSemaphore(2)
_local: ContextVar[_Scope | None] = ContextVar("sms_accept_checkout", default=None)


class _Scope:
    def __init__(self, owner: asyncio.Task[object]) -> None:
        self.owner = weakref.ref(owner)
        self.stack = AsyncExitStack()
        self.bound: ManagedAsyncEngine | None = None
        self.conn: AsyncConnection | None = None
        self.free = True
        self.live = True

    @asynccontextmanager
    async def lend(self, engine: ManagedAsyncEngine, write: bool) -> AsyncIterator[AsyncConnection]:
        """禁止重叠使用同一连接。退出只读段时也必须回滚所有未提交状态。"""
        if (
            not self.live
            or not self.free
            or self.owner() is not asyncio.current_task()
            or (self.bound is not None and self.bound is not engine)
        ):
            async with engine.checkout(write) as other:
                yield other
            return
        self.free = False
        finished = False
        try:
            if self.conn is None:
                self.conn = await self.stack.enter_async_context(engine.checkout(False))
                self.bound = engine
            conn = self.conn
            if write:
                async with conn.begin():
                    yield conn
            else:
                try:
                    yield conn
                finally:
                    if not conn.closed and conn.in_transaction():
                        await conn.rollback()
            finished = not conn.closed and not conn.invalidated and not conn.in_transaction()
        finally:
            self.free = True
            if not finished:
                # 取消、显式关闭、提交失败与断连后只允许重新从原池获取。
                await self.close()

    async def close(self) -> None:
        self.live = False
        self.conn = None
        self.bound = None
        await self.stack.aclose()


@asynccontextmanager
async def accept_checkout() -> AsyncIterator[None]:
    """只包裹一次原生 API 受理。没有立即空闲的名额时照常逐段借还。"""
    task = asyncio.current_task()
    if task is None or _local.get() is not None or not _slots.acquire(blocking=False):
        yield
        return
    scope = _Scope(task)
    token = _local.set(scope)
    try:
        yield
    finally:
        _local.reset(token)
        try:
            await scope.close()
        finally:
            _slots.release()


def borrow(engine: ManagedAsyncEngine, write: bool) -> AbstractAsyncContextManager[AsyncConnection]:
    """与相同实例绑定。v2、工作进程、认证、异步子任务和嵌套事务均不复用。"""
    scope = _local.get()
    if (
        scope is not None
        and scope.live
        and scope.free
        and engine.component == "api"
        and engine.budget.pool_size >= 4
        and scope.owner() is asyncio.current_task()
        and (scope.bound is None or scope.bound is engine)
        and engine.accept_role
    ):
        return scope.lend(engine, write)
    return engine.checkout(write)
