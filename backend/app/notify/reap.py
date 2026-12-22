"""按数据库时间巡检未决工作。只由调度身份调用受限函数。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from time import monotonic
from uuid import UUID

from sqlalchemy import TextClause, text
from sqlalchemy.exc import SQLAlchemyError

from app.core.runtime_resources import ManagedAsyncEngine

_LOG = logging.getLogger(__name__)

_PAGE = 8
_LOCK_MS = 100
NORMAL_WAIT = text(f"SET LOCAL lock_timeout='{_LOCK_MS}ms'")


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
    """调度进程只记扫描位置，取锁前推进。超时后续扫，重启可重查。"""

    after: UUID | None = None
    sort_at: datetime | None = None
    cutoff: datetime | None = None

    async def keys(
        self, engine: ManagedAsyncEngine, query: TextClause, deadline: float | None = None
    ) -> AsyncIterator[UUID]:
        args = {"after": self.after, "sort_at": self.sort_at, "cutoff": self.cutoff}
        async with engine.connect() as db:
            rows = (await db.execute(query, args)).all()
        # 候选页事务已结束。逐条回收仍须按原锁序重新核对授权、租约和调用证据。
        for row in rows:
            if not has_budget(deadline):
                return  # 保留最后一次尝试的位置，不能跳过尚未开始的行。
            self.after, self.sort_at, self.cutoff = row.item, row.sort_at, row.until_ts
            yield row.item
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


async def channel_one(engine: ManagedAsyncEngine, work: UUID) -> str:
    """失联时固定等待完整隔离时间。拒绝任何外部形式的提前释放指令。"""
    async with engine.begin() as db:
        await db.execute(NORMAL_WAIT)
        result = await db.scalar(
            text("SELECT public.reap_channel_attempt(:item,false)"), {"item": work}
        )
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
            await channel_one(engine, work)
        except (SQLAlchemyError, TimeoutError, OSError) as exc:
            _LOG.warning("channel recovery deferred", extra={"error_type": type(exc).__name__})
    return served
