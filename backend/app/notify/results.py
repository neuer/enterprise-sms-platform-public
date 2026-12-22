"""在原生派发与心跳之后收尾。所有巡检都只读工作标识并由受限函数判定。"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.runtime_resources import ManagedAsyncEngine
from app.notify import callback
from app.notify.reap import NORMAL_WAIT, Cursor, due_page, has_budget
from app.services.alert_repository import SqlAlertService
from app.settings import Settings

_LOG = logging.getLogger(__name__)
_QUICK_WAIT = text("SET LOCAL lock_timeout='1ms'")
_CALLBACK_DUE = due_page("""
 SELECT c.task_id AS item,least(c.lease_until,w.next_check_at,w.expires_at) AS sort_at,until_ts
 FROM notify_callback_task c JOIN notify_outbox w ON w.resource_id=c.task_id
 CROSS JOIN tick
 WHERE w.kind='notify_callback' AND c.status IN ('pending','delivering','retrying')
   AND ((c.status='delivering' AND c.lease_until<=until_ts)
        OR (c.status<>'delivering' AND (w.expires_at<=until_ts
            OR (w.status IN ('published','leased') AND w.next_check_at<=until_ts))))
""")
_TERMINAL = due_page("""
  SELECT o.order_id AS item,until_ts AS sort_at,until_ts FROM notify_order o CROSS JOIN tick
  WHERE o.terminal_at IS NULL AND (
    o.overall_status IN ('rejected','expired','cancelled') OR (
       o.overall_status IN ('queued','dispatching')
       AND EXISTS(SELECT FROM notify_leg WHERE order_id=o.order_id)
       AND NOT EXISTS(SELECT FROM notify_leg WHERE order_id=o.order_id AND status NOT IN
           ('delivered','failed','expired','cancelled','accepted_by_provider','unknown_terminal',
            'rejected_policy','rejected_safe'))))
""")


async def aggregate(db: AsyncConnection, oid: UUID, *, callbacks: bool) -> int:
    """以当前事务开关和应用级授权共同决定是否创建新版本回调。"""
    if type(callbacks) is not bool:
        raise ValueError("invalid callback control")
    await db.execute(
        text("SELECT set_config('sms.notify_callback_v2',:mode,true)"),
        {"mode": "on" if callbacks else "off"},
    )
    return int(await db.scalar(text("SELECT notify_result(:oid)"), {"oid": oid}) or 0)


@dataclass(slots=True)
class ResultCursor:
    """回调和父单各自翻页。若某项耗完时间片，下次先给另一项处理机会。"""

    callbacks: Cursor = field(default_factory=Cursor)
    orders: Cursor = field(default_factory=Cursor)
    orders_first: bool = False


async def scan(
    engine: ManagedAsyncEngine,
    stop: asyncio.Event,
    *,
    callbacks: bool,
    cursor: ResultCursor | None = None,
    deadline: float | None = None,
) -> int:
    """独立恢复过租回调。每次最多八个回调与八张父单，失败行下轮复查。"""
    served = 0
    cursor = cursor or ResultCursor()
    queues = [(_CALLBACK_DUE, cursor.callbacks), (_TERMINAL, cursor.orders)]
    if cursor.orders_first:
        queues.reverse()
    for statement, position in queues:
        if stop.is_set() or not has_budget(deadline):
            break
        cursor.orders_first = statement is _CALLBACK_DUE
        wait = NORMAL_WAIT
        async for key in position.keys(engine, statement, deadline):
            if stop.is_set():
                return served
            served += 1
            try:
                async with engine.begin() as db:
                    await db.execute(wait)
                    if statement is _CALLBACK_DUE:
                        await callback.apply(db, "reap", key)
                    else:
                        await aggregate(db, key, callbacks=callbacks)
            except (OSError, TimeoutError, SQLAlchemyError) as exc:
                # 调度角色无权对任务和父单直接加更新锁。连续冲突时只作短探测，
                # 避免一页的几次锁等待占满整个时间片。0 会禁用 PostgreSQL 锁超时。
                busy = (
                    isinstance(exc, DBAPIError) and getattr(exc.orig, "sqlstate", None) == "55P03"
                )
                wait = _QUICK_WAIT if busy else NORMAL_WAIT
                _LOG.warning(
                    "notification close deferred", extra={"error_type": type(exc).__name__}
                )
            else:
                wait = NORMAL_WAIT
    return served


async def dead_alert(engine: ManagedAsyncEngine, settings: Settings) -> None:
    """死信留在数据库。扫描可覆盖撤销和超期产生的死信，沿用现有告警去重。"""
    async with engine.connect() as db:
        present = await db.scalar(
            text("SELECT EXISTS(SELECT FROM notify_callback_task WHERE status='dead')")
        )
    if present:
        await SqlAlertService(settings).emit(
            alert_type="callback_dead",
            level="crit",
            title="青鸾结果回调已进入死信",
            detail={"domain": "notify", "failure_kind": "dead"},
            dedup_key="notify_callback_dead",
            dedup_hours=1,
        )
