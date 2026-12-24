"""按数据库时间巡检未决工作。只由调度身份调用受限函数。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from time import monotonic
from uuid import UUID

from sqlalchemy import TextClause, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.runtime_resources import ManagedAsyncEngine

_LOG = logging.getLogger(__name__)

_PAGE = 8
_LOCK_MS = 100
_QUICK_WAIT = text("SET LOCAL lock_timeout='1ms'")
_NORMAL_WAIT = text(f"SET LOCAL lock_timeout='{_LOCK_MS}ms'")


def has_budget(deadline: float | None) -> bool:
    """至少为一次正常取锁留出时间，避免临近截止时开启必然被中断的长等待。"""
    return deadline is None or deadline - monotonic() >= _LOCK_MS / 1000


def due_page(query: str, *, skip_locked_work: bool = False) -> TextClause:
    """按同一轮的数据库时间截取候选，持续新增的工作留给下一轮。"""
    # 仅通道的 item 是 Outbox 主键。限定锁目标，不能对关联的只读腿表取更新锁。
    work = "JOIN notify_outbox w ON w.id=candidates.item" if skip_locked_work else ""
    lock = "FOR UPDATE OF w SKIP LOCKED" if skip_locked_work else ""
    return text(f"""
      WITH tick AS (
            SELECT coalesce(CAST(:cutoff AS timestamptz),statement_timestamp()) AS until_ts
           ),
           candidates AS ({query})
      SELECT item,sort_at,until_ts FROM candidates {work}
      WHERE CAST(:after AS uuid) IS NULL OR (sort_at,item)>(CAST(:sort_at AS timestamptz),:after)
      ORDER BY sort_at,item LIMIT {_PAGE} {lock}
    """)


@dataclass(slots=True)
class Cursor:
    """分别记录每类工作的扫描位置。只续扫候选，回收资格每次由数据库判定。"""

    after: UUID | None = None
    sort_at: datetime | None = None
    cutoff: datetime | None = None
    lock_conflict: bool = False

    @asynccontextmanager
    async def transaction(self, engine: ManagedAsyncEngine) -> AsyncIterator[AsyncConnection]:
        """逐行独立回收。仅连续锁冲突沿用短等待，取消时也恢复正常等待。"""
        wait = _QUICK_WAIT if self.lock_conflict else _NORMAL_WAIT
        self.lock_conflict = False
        try:
            async with engine.begin() as db:
                await db.execute(wait)
                yield db
        except DBAPIError as exc:
            # 0 会禁用 PostgreSQL 锁超时。只对 55P03 的后一行使用 1ms。
            self.lock_conflict = getattr(exc.orig, "sqlstate", None) == "55P03"
            raise

    async def keys(
        self, engine: ManagedAsyncEngine, query: TextClause, deadline: float | None = None
    ) -> AsyncIterator[UUID]:
        args = {"after": self.after, "sort_at": self.sort_at, "cutoff": self.cutoff}
        async with engine.connect() as db:
            rows = (await db.execute(query, args)).all()
        # 候选页事务已结束。逐条回收仍须按原锁序重新核对授权、租约和调用证据。
        for index, row in enumerate(rows):
            if not has_budget(deadline):
                return  # 保留最后一次尝试的位置，不能跳过尚未开始的行。
            # 首行先推进，以免单行持续超时挡住整页。其余行在调用方处理后推进，
            # 这样页中途被取消时，下轮会从数据库重新选取未完成的行。
            position = row.item, row.sort_at, row.until_ts
            if len(rows) == 1:
                # 首行就是末行时，即使执行被取消也可直接回头，不空耗下一轮查尾页。
                self.after = self.sort_at = self.cutoff = None
            elif index == 0:
                self.after, self.sort_at, self.cutoff = position
            yield row.item
            self.after, self.sort_at, self.cutoff = position
        # 仅时间片不足时把本页的锁冲突状态带到下轮，读完整页后恢复正常等待。
        self.lock_conflict = False
        if len(rows) < _PAGE:
            self.after = self.sort_at = self.cutoff = None


_CHANNEL_DUE = due_page(
    """
  SELECT w.id AS item,least(w.expires_at,w.next_check_at,l.lease_until) AS sort_at,until_ts
  FROM notify_outbox w
  JOIN notify_leg l ON w.resource_id=l.leg_id
  CROSS JOIN tick
  WHERE w.kind='channel_attempt' AND (
      (w.status='ready' AND w.expires_at<=until_ts) OR
      (w.status IN ('leased','published') AND (
         (l.status='executing' AND l.lease_until<=until_ts) OR
         (l.status='ready' AND least(w.expires_at,w.next_check_at)<=until_ts)
      )))
""",
    skip_locked_work=True,
)

# 每条工作按分腿主键复核多表授权。限制显式 JOIN 的重排范围，避免规划耗尽回收时间片。
# FROM 中的 set_config 先于回收函数执行，不增加往返。仅本事务生效，保留更严格的会话设置。
_CHANNEL_REAP = text("""
    SELECT public.reap_channel_attempt(:item,false)
    FROM pg_catalog.set_config(
        'join_collapse_limit', least(current_setting('join_collapse_limit')::int,4)::text, true
    )
""")


async def channel_one(
    engine: ManagedAsyncEngine, work: UUID, *, cursor: Cursor | None = None
) -> str:
    """失联时固定等待完整隔离时间。拒绝任何外部形式的提前释放指令。"""
    async with (cursor or Cursor()).transaction(engine) as db:
        result = await db.scalar(_CHANNEL_REAP, {"item": work})
    return str(result)


async def scan(
    engine: ManagedAsyncEngine, stop: asyncio.Event, cursor: Cursor, deadline: float
) -> int:
    """故障回收不依赖 Redis 可用性。单行锁冲突或损坏不阻止后续行。"""
    served = 0
    async for work in cursor.keys(engine, _CHANNEL_DUE, deadline):
        if stop.is_set():
            break
        served += 1
        try:
            await channel_one(engine, work, cursor=cursor)
        except (SQLAlchemyError, TimeoutError, OSError) as exc:
            _LOG.warning("channel recovery deferred", extra={"error_type": type(exc).__name__})
    return served
