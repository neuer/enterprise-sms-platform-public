"""按数据库时间巡检未决工作。只由调度身份调用受限函数。"""

from __future__ import annotations

import asyncio
import logging
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.runtime_resources import ManagedAsyncEngine

_LOG = logging.getLogger(__name__)

_CHANNEL_DUE = text("""
  SELECT w.id FROM notify_outbox w
  JOIN notify_leg l ON w.resource_id=l.leg_id
  WHERE w.kind='channel_attempt' AND (
      (w.status='ready' AND w.expires_at<=statement_timestamp()) OR
      (w.status IN ('leased','published') AND (
         (l.status='executing' AND l.lease_until<=statement_timestamp()) OR
         (l.status='ready' AND least(w.expires_at,w.next_check_at)<=statement_timestamp())
      )))
  ORDER BY least(w.expires_at,w.next_check_at,l.lease_until),w.id
  LIMIT 8
""")


async def channel_one(engine: ManagedAsyncEngine, work: UUID) -> str:
    """失联时固定等待完整隔离时间。拒绝任何外部形式的提前释放指令。"""
    async with engine.begin() as db:
        await db.execute(text("SET LOCAL lock_timeout='100ms'"))
        result = await db.scalar(
            text("SELECT public.reap_channel_attempt(:item,false)"), {"item": work}
        )
    return str(result)


async def scan(engine: ManagedAsyncEngine, stop: asyncio.Event) -> int:
    """故障回收不依赖 Redis 可用性。单行锁冲突或损坏不阻止后续行。"""
    async with engine.connect() as db:
        rows = (await db.execute(_CHANNEL_DUE)).scalars().all()
    served = 0
    for work in rows:
        if stop.is_set():
            break
        served += 1
        try:
            await channel_one(engine, work)
        except (SQLAlchemyError, TimeoutError, OSError) as exc:
            _LOG.warning("channel recovery deferred", extra={"error_type": type(exc).__name__})
    return served
