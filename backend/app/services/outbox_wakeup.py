"""只发送空的唤醒提示。断线、丢通知和单连接预算下均退回原有持久化轮询。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from typing import Protocol, cast

from app.core.runtime_resources import ManagedAsyncEngine

LOGGER = logging.getLogger(__name__)
_CHANNEL = "sms_outbox_ready"
type Hint = Callable[[object, int, str, str], None]


class Listener(Protocol):
    async def add_listener(self, channel: str, callback: Hint) -> None: ...
    async def remove_listener(self, channel: str, callback: Hint) -> None: ...
    def add_termination_listener(self, callback: Callable[[object], None]) -> None: ...
    def remove_termination_listener(self, callback: Callable[[object], None]) -> None: ...


async def listen(engine: ManagedAsyncEngine, wake: asyncio.Event, ready: asyncio.Event) -> None:
    """占用已有后台预算中的一个连接，不开启长事务。断线后尝试恢复。"""

    def hint(_connection: object, _pid: int, channel: str, payload: str) -> None:
        if channel == _CHANNEL and not payload:
            wake.set()

    while True:
        closed = asyncio.Event()

        def disconnected(_: object, ended: asyncio.Event = closed) -> None:
            ended.set()

        try:
            async with engine.connect() as db:
                raw = await db.get_raw_connection()
                pg = cast(Listener, raw.driver_connection)
                pg.add_termination_listener(disconnected)
                try:
                    await pg.add_listener(_CHANNEL, hint)
                    ready.set()
                    await closed.wait()
                finally:
                    ready.clear()
                    if not closed.is_set():
                        pg.remove_termination_listener(disconnected)
                        try:
                            async with asyncio.timeout(1):
                                await pg.remove_listener(_CHANNEL, hint)
                        except Exception:
                            await db.invalidate()
                            raise
        except Exception as exc:  # noqa: BLE001 - 提示离线不阻断权威轮询
            LOGGER.warning("outbox hint listener offline", extra={"error_type": type(exc).__name__})
        await asyncio.sleep(5)


@asynccontextmanager
async def wakeup(engine: ManagedAsyncEngine) -> AsyncIterator[asyncio.Event | None]:
    """监听提示不可替代领取、租约、审计或重试。单连接时留给调度器。"""
    if engine.budget.pool_size < 2:
        yield None
        return
    event = asyncio.Event()
    task = asyncio.create_task(listen(engine, event, asyncio.Event()))
    try:
        yield event
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def idle(stop: asyncio.Event, wake: asyncio.Event | None, interval: float) -> None:
    """只用提示打断空闲等待。故障退避永远忽略唤醒。"""
    if wake is None:
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval)
        return
    tasks = (asyncio.create_task(stop.wait()), asyncio.create_task(wake.wait()))
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED, timeout=interval)
        wake.clear()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
