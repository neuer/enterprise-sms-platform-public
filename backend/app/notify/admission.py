"""每个工作进程的独立并发预算，与 v1 连接和任务隔离。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.auth.notify import notify_pool
from app.core.errors import ApiError
from app.notify import release
from app.settings import Settings

Slot = Literal["rest_v2", "mcp", "sms_bridge"]


class Slots:
    def __init__(self) -> None:
        self.sem_rest_v2 = asyncio.BoundedSemaphore(1)
        self.sem_mcp = asyncio.BoundedSemaphore(1)
        self.sem_bridge = asyncio.BoundedSemaphore(1)

    @asynccontextmanager
    async def hold(self, slot: Slot) -> AsyncIterator[None]:
        """只限制等待时间。执行中的提交不得因等待预算而中断。"""
        sem = {"rest_v2": self.sem_rest_v2, "mcp": self.sem_mcp, "sms_bridge": self.sem_bridge}[
            slot
        ]
        try:
            async with asyncio.timeout(1.5):
                await sem.acquire()
        except TimeoutError:
            raise ApiError(429, "BUSY", "通知并发已满", None) from None
        try:
            yield
        finally:
            sem.release()


async def checked_mode(settings: Settings) -> release.ReleaseMode:
    """复核当前库和开关集合。旧头只查版本，暗态也必须验证完整底座才可收尾。"""
    try:
        async with notify_pool("accept").connect() as db:
            head = (await db.execute(text(release.HEAD_QUERY))).one()
            revision = release.unique_revision(head.cnt, head.rev)
            mode = release.access_mode(
                revision,
                settings.notify_flags,
                settings.notify_approved_flags,
                settings.is_production,
            )
            if revision == release.NEW:
                await release.verify_foundation(db)
            return mode
    except (ValueError, RuntimeError, SQLAlchemyError, TimeoutError, OSError):
        raise ApiError(503, "UNAVAILABLE", "通知服务尚未就绪", None) from None


async def require_active(settings: Settings, slot: Slot | Literal["approval"]) -> None:
    """鉴权前先验证当前库版本，旧头或迁移未结束不得查询通知身份表。"""
    if settings.notify_flags.get(slot) is not True:
        raise ApiError(404, "NOT_FOUND", "接口未开放", None)
    if await checked_mode(settings) != "active":
        raise ApiError(503, "UNAVAILABLE", "通知服务尚未就绪", None)
