"""定时批次 PostgreSQL 原子领取与状态迁移。"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.core.sql_repository import SqlRepositoryBase
from app.services.approval_repository import record_pending_approval_alert
from app.services.batch_query import BatchAccessScope
from app.services.callback_repository import enqueue_batch_finished
from app.services.category import (
    DEFAULT_MARKET_WINDOW,
    coerce_market_dispatch,
    queue_for_category,
)
from app.services.outbox import OutboxEventSpec
from app.services.outbox_repository import enqueue_outbox, enqueue_send_ready
from app.services.scheduling import ScheduledBatch, utc_now
from app.services.usage_ledger import request_usage_release_for_batch

SHANGHAI = ZoneInfo("Asia/Shanghai")


def _shanghai_iso(value: datetime) -> str:
    """把有时区时刻写成上海 ISO8601，供审计 JSON 使用。"""

    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("scheduled_at must include timezone")
    return value.astimezone(SHANGHAI).isoformat()


class SqlSchedulingRepository(SqlRepositoryBase):
    async def claim_due(self) -> list[ScheduledBatch]:
        """一次锁定到期批次，同一营销窗口统一顺延，其余批次与发送事件一起提交。"""

        async with self._engine().begin() as connection:
            result = await connection.execute(
                text("""
                    SELECT id,trim(batch_no) batch_no,category,is_test
                    FROM sms_batch
                    WHERE status='scheduled' AND scheduled_at<=now()
                    ORDER BY scheduled_at,id
                    FOR UPDATE SKIP LOCKED LIMIT 100
                """)
            )
            rows = result.mappings().all()
            market_ids = {
                row["id"] for row in rows if row["category"] == "market" and not row["is_test"]
            }
            if market_ids:
                window_result = await connection.execute(
                    text("SELECT value FROM sys_config WHERE key='market_send_window'")
                )
                window = str(window_result.scalar() or DEFAULT_MARKET_WINDOW).strip()
                status, deferred, scheduled_at = coerce_market_dispatch(utc_now(), window, None)
                if status == "scheduled":
                    await connection.execute(
                        text("""
                            UPDATE sms_batch SET scheduled_at=:scheduled_at,
                              deferred_reason=:deferred_reason,updated_at=now()
                            WHERE id=ANY(CAST(:ids AS bigint[])) AND status='scheduled'
                        """),
                        {
                            "ids": list(market_ids),
                            "scheduled_at": scheduled_at,
                            "deferred_reason": deferred,
                        },
                    )
                    rows = [row for row in rows if row["id"] not in market_ids]
            if not rows:
                return []
            queued = await connection.execute(
                text("""
                    UPDATE sms_batch SET status='queued',updated_at=now()
                    WHERE id=ANY(CAST(:ids AS bigint[])) AND status='scheduled'
                    RETURNING id
                """),
                {"ids": [row["id"] for row in rows]},
            )
            if set(queued.scalars()) != {row["id"] for row in rows}:
                raise RuntimeError("定时批次领取数量不符")
            claimed = [ScheduledBatch(str(row["batch_no"]), str(row["category"])) for row in rows]
            await enqueue_send_ready(
                connection,
                (
                    OutboxEventSpec(
                        event_type="batch.ready",
                        aggregate_type="sms_batch",
                        aggregate_id=batch.batch_no,
                        task_name="app.tasks.send.process_batch",
                        queue=queue_for_category(batch.category),
                        args=(batch.batch_no,),
                        dedup_key=f"scheduled:{batch.batch_no}:ready",
                    )
                    for batch in claimed
                ),
                rearm=False,
            )
            return claimed

    async def cancel(
        self,
        batch_no: str,
        scope: BatchAccessScope,
    ) -> ScheduledBatch | None:
        predicate, scope_params = scope.sql()
        engine = self._engine()
        async with engine.begin() as connection:
            result = await connection.execute(
                text(
                    f"""
                        WITH locked AS MATERIALIZED (
                          SELECT b.id,b.scheduled_at FROM sms_batch b
                          WHERE b.batch_no=:batch_no AND b.status='scheduled' AND {predicate}
                          FOR UPDATE
                        )
                        UPDATE sms_batch b SET status='cancelled',updated_at=now()
                        FROM locked
                        WHERE b.id=locked.id AND locked.scheduled_at>clock_timestamp()
                        RETURNING b.id,trim(b.batch_no) batch_no,b.category,b.app_id,b.dept,
                          to_char(b.created_at AT TIME ZONE 'Asia/Shanghai','YYYYMMDD') quota_date,
                          b.quota_cost
                        """
                ),
                {"batch_no": batch_no, **scope_params},
            )
            row = result.mappings().one_or_none()
            if row is None:
                return None
            await connection.execute(
                text(
                    """
                        INSERT INTO audit_log(actor,action,object_type,object_id,after_val)
                        VALUES(:actor,'batch_cancel','batch',:batch_no,
                          jsonb_build_object('status','cancelled'))
                        """
                ),
                {
                    "actor": self._actor(scope),
                    "batch_no": str(row["batch_no"]),
                },
            )
            await enqueue_batch_finished(connection, int(row["id"]))
            from app.services.send_inflight import request_inflight_release_for_batch

            await request_inflight_release_for_batch(
                connection,
                batch_id=int(row["id"]),
                reason="batch-cancelled",
            )
            batch = ScheduledBatch(
                str(row["batch_no"]),
                str(row["category"]),
                int(row["app_id"] or 0),
                str(row["dept"]),
                str(row["quota_date"]),
                int(row["quota_cost"]),
            )
            release_event = f"batch:{batch.batch_no}:cancelled"
            if not await request_usage_release_for_batch(
                connection,
                batch_id=int(row["id"]),
                event_id=release_event,
            ):
                await enqueue_outbox(
                    connection,
                    OutboxEventSpec(
                        event_type="quota.compensation",
                        aggregate_type="sms_batch",
                        aggregate_id=batch.batch_no,
                        task_name="app.tasks.outbox.compensate_quota",
                        queue="realtime",
                        args=(
                            batch.app_id,
                            batch.dept,
                            batch.category,
                            batch.quota_date,
                            batch.quota_cost,
                            release_event,
                        ),
                        dedup_key=release_event,
                    ),
                )
            return batch

    async def reschedule(
        self,
        batch_no: str,
        scope: BatchAccessScope,
        scheduled_at: datetime,
        *,
        approval_expire_hours: int,
        max_schedule_ahead_days: int = 90,
    ) -> bool:
        """在同一事务内按营销窗口归一改期、延长幂等并写入上海时区审计时间。"""

        predicate, scope_params = scope.sql()
        engine = self._engine()
        async with engine.begin() as connection:
            selected = await connection.execute(
                text(
                    f"""
                        WITH locked AS MATERIALIZED (
                          SELECT b.id,b.channel,b.category,b.dept,b.total,b.scheduled_at,EXISTS(
                            SELECT 1 FROM approval p WHERE p.batch_id=b.id
                          ) had_approval FROM sms_batch b
                          WHERE b.batch_no=:batch_no AND b.status='scheduled' AND {predicate}
                          FOR UPDATE
                        )
                        SELECT * FROM locked
                        WHERE scheduled_at>clock_timestamp()
                          AND CAST(:requested_at AS timestamptz)>clock_timestamp()
                        """
                ),
                {"batch_no": batch_no, "requested_at": scheduled_at, **scope_params},
            )
            row = selected.mappings().one_or_none()
            if row is None:
                return False
            effective = scheduled_at
            decision_at = utc_now()
            deferred: str | None = None
            if str(row["category"]) == "market":
                window_result = await connection.execute(
                    text("SELECT value FROM sys_config WHERE key='market_send_window'")
                )
                window = str(window_result.scalar() or DEFAULT_MARKET_WINDOW).strip()
                _dispatch, deferred, coerced = coerce_market_dispatch(
                    decision_at,
                    window,
                    scheduled_at,
                )
                if coerced is not None:
                    effective = coerced
            if effective > decision_at + timedelta(days=max_schedule_ahead_days):
                raise ValueError(f"scheduled_at 不能超过 {max_schedule_ahead_days} 天")
            audit_scheduled_at = _shanghai_iso(effective)
            needs_reapproval = row["channel"] == "web" and bool(row["had_approval"])
            status = "pending_approval" if needs_reapproval else "scheduled"
            await connection.execute(
                text(
                    """
                        UPDATE sms_batch SET scheduled_at=:scheduled_at,status=:status,
                          deferred_reason=:deferred_reason,updated_at=now() WHERE id=:id
                        """
                ),
                {
                    "id": row["id"],
                    "scheduled_at": effective,
                    "status": status,
                    "deferred_reason": deferred,
                },
            )
            await connection.execute(
                text(
                    """
                        UPDATE idempotency_record
                        SET expires_at=GREATEST(
                          expires_at,
                          CAST(:scheduled_at AS timestamptz) + interval '7 days'
                        )
                        WHERE batch_id=:id
                        """
                ),
                {"id": row["id"], "scheduled_at": effective},
            )
            generation: int | None = None
            if needs_reapproval:
                await connection.execute(
                    text("SELECT id FROM approval WHERE batch_id=:id FOR UPDATE"),
                    {"id": row["id"]},
                )
                incremented = await connection.execute(
                    text(
                        """
                            UPDATE approval SET status='pending',approver=NULL,reason=NULL,
                              decided_at=NULL,approver_account_id=NULL,
                              approver_identity_id=NULL,
                              generation=generation+1,
                              expires_at=now()+make_interval(hours=>CAST(:expire_hours AS integer))
                            WHERE batch_id=:id
                            RETURNING generation
                            """
                    ),
                    {"id": row["id"], "expire_hours": approval_expire_hours},
                )
                generation = incremented.scalar_one()
                await record_pending_approval_alert(
                    connection,
                    batch_no=batch_no,
                    dept=str(row["dept"]),
                    category=str(row["category"]),
                    total=int(row["total"]),
                    generation=generation,
                )
            await connection.execute(
                text(
                    """
                        INSERT INTO audit_log(actor,action,object_type,object_id,after_val)
                        VALUES(:actor,'batch_reschedule','batch',:batch_no,
                          jsonb_build_object(
                            'scheduled_at', CAST(:scheduled_at AS text),
                            'generation', CAST(:generation AS integer)
                          ))
                        """
                ),
                {
                    "actor": self._actor(scope),
                    "batch_no": batch_no,
                    "scheduled_at": audit_scheduled_at,
                    "generation": generation,
                },
            )
            return True

    @staticmethod
    def _actor(scope: BatchAccessScope) -> str:
        if scope.app_id is not None:
            return f"app:{scope.app_id}"
        if scope.dept is not None:
            return f"dept:{scope.dept}"
        return "admin"
