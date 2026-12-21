"""在原生派发与心跳之后收尾。所有巡检都只读工作标识并由受限函数判定。"""

from __future__ import annotations

import asyncio
import logging
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.runtime_resources import ManagedAsyncEngine
from app.notify import callback
from app.services.alert_repository import SqlAlertService
from app.settings import Settings

_LOG = logging.getLogger(__name__)
_CALLBACK_DUE = text("""
 SELECT c.task_id
 FROM notify_callback_task c JOIN notify_outbox w ON w.resource_id=c.task_id
 WHERE w.kind='notify_callback' AND c.status IN ('pending','delivering','retrying')
   AND ((c.status='delivering' AND c.lease_until<=statement_timestamp())
        OR (c.status<>'delivering' AND (w.expires_at<=statement_timestamp()
            OR (w.status IN ('published','leased') AND w.next_check_at<=statement_timestamp()))))
 ORDER BY least(c.lease_until,w.next_check_at,w.expires_at),c.task_id LIMIT 8
""")
_TERMINAL = text("""
  SELECT o.order_id FROM notify_order o
  WHERE o.terminal_at IS NULL AND (
    o.overall_status IN ('rejected','expired','cancelled') OR (
       o.overall_status IN ('queued','dispatching')
       AND EXISTS(SELECT FROM notify_leg WHERE order_id=o.order_id)
       AND NOT EXISTS(SELECT FROM notify_leg WHERE order_id=o.order_id AND status NOT IN
           ('delivered','failed','expired','cancelled','accepted_by_provider','unknown_terminal',
            'rejected_policy','rejected_safe'))))
  ORDER BY o.order_id LIMIT 8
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


async def scan(engine: ManagedAsyncEngine, stop: asyncio.Event, *, callbacks: bool) -> int:
    """独立恢复过租回调。每次最多八个回调与八张父单，失败行下轮复查。"""
    served = 0
    for statement in (_CALLBACK_DUE, _TERMINAL):
        if stop.is_set():
            break
        async with engine.connect() as db:
            keys = (await db.execute(statement)).scalars().all()
        for key in keys:
            if stop.is_set():
                return served
            served += 1
            try:
                async with engine.begin() as db:
                    await db.execute(text("SET LOCAL lock_timeout='100ms'"))
                    if statement is _CALLBACK_DUE:
                        await callback.apply(db, "reap", key)
                    else:
                        await aggregate(db, key, callbacks=callbacks)
            except (OSError, TimeoutError, SQLAlchemyError) as exc:
                _LOG.warning(
                    "notification close deferred", extra={"error_type": type(exc).__name__}
                )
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
