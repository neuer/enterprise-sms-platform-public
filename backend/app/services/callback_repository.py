"""callback_task 无 PII 引用生产、投递状态与管理查询仓储。"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.audit import insert_audit
from app.core.correlation import current_correlation_id
from app.core.runtime_resources import ManagedAsyncEngine, database_engine
from app.services import callback_batch_event as batch_events
from app.services.callback_repository_admin import (
    _escape_like,
    _SqlCallbackAdminMixin,
)
from app.services.callback_repository_delivery import _SqlCallbackDeliveryMixin
from app.services.callback_worker import CallbackClaim, CallbackLeaseLost
from app.services.outbox import OutboxEventSpec
from app.services.outbox_repository import enqueue_outbox
from app.settings import Settings, get_settings

SAFE_ERROR = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")

__all__ = [
    "SAFE_ERROR",
    "CallbackTaskNotFound",
    "SqlCallbackRepository",
    "_escape_like",
    "_safe_error",
    "enqueue_batch_finished",
    "enqueue_message_report",
    "enqueue_outbox",
    "insert_audit",
    "report_event_key",
]


def report_event_key(
    *,
    message_id: int,
    message_created_at: datetime,
    custom_id: str,
    report_status: int,
    report_desc: str,
    report_time: datetime,
) -> str:
    """用无 PII 规范字段生成稳定报告事件 SHA-256。"""

    def timestamp(value: datetime) -> str:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("report event timestamps must be timezone-aware")
        return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    values = (
        str(message_id),
        timestamp(message_created_at),
        custom_id.strip(),
        str(report_status),
        report_desc,
        timestamp(report_time),
    )
    canonical = "".join(f"{len(value.encode('utf-8'))}:{value}" for value in values)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class CallbackTaskNotFound(LookupError):
    pass


async def enqueue_batch_finished(
    connection: AsyncConnection,
    batch_id: int,
    *,
    source_report_event_key: str | None = None,
) -> None:
    """与批次状态更新同一事务写入终态任务和冻结汇总。"""

    await batch_events.enqueue_batch_finished(
        connection,
        batch_id,
        source_report_event_key=source_report_event_key,
    )


async def enqueue_message_report(
    connection: AsyncConnection,
    *,
    batch_id: int,
    message_id: int,
    created_at: datetime,
    event_key: str,
    message_status: str = "unknown",
    report_desc: str = "",
    report_time: datetime | None = None,
) -> None:
    """同一 app×batch×分钟最多向单任务追加 500 个消息复合引用。"""

    params = {
        "batch_id": batch_id,
        "message_id": message_id,
        "created_at": created_at,
        "event_key": event_key,
        "message_status": message_status,
        "report_desc": report_desc,
        "report_time": report_time or created_at,
    }
    await connection.execute(
        text(
            "SELECT pg_advisory_xact_lock("
            "hashtextextended('message.report:' || CAST(:batch_id AS text),0))"
        ),
        {"batch_id": str(batch_id)},
    )
    inserted_event = await connection.execute(
        text(
            """
            INSERT INTO callback_report_event(
              event_key,batch_id,message_id,message_created_at,
              message_status,report_desc,report_time
            ) VALUES (
              CAST(:event_key AS char(64)),:batch_id,:message_id,:created_at,
              :message_status,:report_desc,:report_time
            ) ON CONFLICT(event_key) DO NOTHING RETURNING event_key
            """
        ),
        params,
    )
    if inserted_event.scalar_one_or_none() is None:
        return
    appended = await connection.execute(
        text(
            """
            UPDATE callback_task SET
              message_ids=array_append(message_ids,:message_id),
              message_times=array_append(message_times,:created_at),
              event_keys=array_append(event_keys,CAST(:event_key AS char(64)))
            WHERE id=(
              SELECT id FROM callback_task
              WHERE event='message.report' AND batch_id=:batch_id
                AND status='pending' AND retry_count=0
                AND created_at>=date_trunc('minute',now())
                AND cardinality(message_ids)<500
                AND EXISTS (
                  SELECT 1 FROM app a WHERE a.id=callback_task.app_id
                    AND a.status=1 AND a.callback_report_enabled=true
                    AND a.callback_url IS NOT NULL
                    AND a.callback_url=callback_task.url
                    AND a.callback_secret_enc=callback_task.callback_secret_enc
                )
              ORDER BY id DESC LIMIT 1 FOR UPDATE
            ) RETURNING id
            """
        ),
        params,
    )
    if appended.scalar_one_or_none() is not None:
        return
    correlation_id = current_correlation_id()
    assert correlation_id is not None
    created = await connection.execute(
        text(
            """
            INSERT INTO callback_task(
              correlation_id,app_id,event,batch_id,
              message_ids,message_times,event_keys,url,
              callback_secret_enc,callback_secret_key_version,signature_version
            )
            SELECT :correlation_id,a.id,'message.report',b.id,
              ARRAY[:message_id]::bigint[],ARRAY[:created_at]::timestamptz[],
              ARRAY[CAST(:event_key AS char(64))]::char(64)[],
              a.callback_url,a.callback_secret_enc,
              ((get_byte(a.callback_secret_enc,0) << 8)
                + get_byte(a.callback_secret_enc,1))::smallint,
              1
            FROM sms_batch b JOIN app a ON a.id=b.app_id
            WHERE b.id=:batch_id AND a.status=1
              AND a.callback_url IS NOT NULL
              AND a.callback_secret_enc IS NOT NULL
              AND a.callback_report_enabled=true
            RETURNING id,correlation_id
            """
        ),
        {**params, "correlation_id": correlation_id},
    )
    row = created.mappings().one_or_none()
    if row is not None:
        task_id = int(row["id"])
        await enqueue_outbox(
            connection,
            OutboxEventSpec(
                event_type="callback.ready",
                aggregate_type="callback_task",
                aggregate_id=str(task_id),
                task_name="app.tasks.deliver_callback",
                queue="callback",
                args=(int(task_id),),
                dedup_key=f"callback:{task_id}:attempt:0",
                correlation_id=UUID(str(row["correlation_id"])),
            ),
        )


def _safe_error(error: str | None) -> str | None:
    if error is None:
        return None
    return error if SAFE_ERROR.fullmatch(error) else "CallbackError"


class SqlCallbackRepository(_SqlCallbackAdminMixin, _SqlCallbackDeliveryMixin):
    """callback PostgreSQL 事实源；每次执行使用独立 UUID fencing token。"""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def _engine(self) -> ManagedAsyncEngine:
        return database_engine(self.settings.database_url_for("callback"))

    async def due_ids(self, limit: int = 100) -> list[int]:
        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    """
                        SELECT id FROM callback_task
                        WHERE status='pending'
                           OR (
                             status='retrying' AND lease_id IS NULL
                             AND next_retry_at<=now()
                           )
                           OR (
                             status='retrying' AND lease_id IS NOT NULL
                             AND lease_expires_at<=now()
                           )
                        ORDER BY COALESCE(
                          lease_expires_at,next_retry_at,created_at
                        ),id
                        LIMIT :limit
                        """
                ),
                {"limit": limit},
            )
            return [int(value) for value in result.scalars()]

    async def claim(
        self,
        task_id: int,
        *,
        lease_seconds: int = 30,
    ) -> CallbackClaim | None:
        if lease_seconds < 3:
            raise ValueError("callback lease must be at least 3 seconds")
        lease_id = uuid4()
        engine = self._engine()
        async with engine.begin() as connection:
            result = await connection.execute(
                text(
                    """
                        WITH candidate AS (
                          SELECT id,(lease_id IS NOT NULL) takeover
                          FROM callback_task
                          WHERE id=:task_id AND (
                            status='pending'
                            OR (
                              status='retrying' AND lease_id IS NULL
                              AND next_retry_at<=now()
                            )
                            OR (
                              status='retrying' AND lease_id IS NOT NULL
                              AND lease_expires_at<=now()
                            )
                          )
                          FOR UPDATE
                        ), claimed AS (
                          UPDATE callback_task task SET
                            status='retrying',next_retry_at=NULL,
                            lease_id=:lease_id,
                            lease_expires_at=now()+make_interval(
                              secs=>:lease_seconds
                            ),
                            takeover_count=task.takeover_count+
                              CASE WHEN candidate.takeover THEN 1 ELSE 0 END
                          FROM candidate WHERE task.id=candidate.id
                          RETURNING task.id,task.app_id,task.event_id,
                            task.correlation_id,task.event,
                            task.retry_count,task.lease_id,task.lease_expires_at,
                            candidate.takeover
                        )
                        SELECT * FROM claimed
                        """
                ),
                {
                    "task_id": task_id,
                    "lease_id": lease_id,
                    "lease_seconds": lease_seconds,
                },
            )
            row = result.mappings().one_or_none()
            if row is None:
                return None
            event_type = "takeover" if bool(row["takeover"]) else "acquired"
            await connection.execute(
                text(
                    """
                        INSERT INTO worker_lease_event(
                          task_kind,task_id,event_type,lease_id
                        ) VALUES ('callback',:task_id,:event_type,:lease_id)
                        """
                ),
                {
                    "task_id": task_id,
                    "event_type": event_type,
                    "lease_id": lease_id,
                },
            )
            return CallbackClaim(
                int(row["id"]),
                int(row["app_id"]),
                UUID(str(row["event_id"])),
                str(row["event"]),
                int(row["retry_count"]),
                UUID(str(row["lease_id"])),
                row["lease_expires_at"],
                UUID(str(row["correlation_id"])),
            )

    async def heartbeat(
        self,
        task_id: int,
        lease_id: UUID,
        *,
        lease_seconds: int,
    ) -> bool:
        engine = self._engine()
        renewed = False
        async with engine.begin() as connection:
            result = await connection.execute(
                text(
                    """
                        UPDATE callback_task
                        SET lease_expires_at=now()+make_interval(
                          secs=>:lease_seconds
                        )
                        WHERE id=:task_id AND status='retrying'
                          AND lease_id=:lease_id AND lease_expires_at>now()
                        RETURNING id
                        """
                ),
                {
                    "task_id": task_id,
                    "lease_id": lease_id,
                    "lease_seconds": lease_seconds,
                },
            )
            renewed = result.scalar_one_or_none() is not None
            if renewed:
                await connection.execute(
                    text(
                        """
                            UPDATE callback_authority_lease
                            SET expires_at=now()+make_interval(secs=>:lease_seconds)
                            WHERE task_id=:task_id AND lease_id=:lease_id
                            """
                    ),
                    {
                        "task_id": task_id,
                        "lease_id": lease_id,
                        "lease_seconds": lease_seconds,
                    },
                )
        if not renewed:
            await self._record_lease_event(task_id, "heartbeat_lost", lease_id)
        return renewed

    async def mark_done(
        self,
        task_id: int,
        lease_id: UUID,
        http_code: int,
    ) -> None:
        await self._state_update(
            """
            UPDATE callback_task SET status='done',finished_at=now(),next_retry_at=NULL,
              lease_id=NULL,lease_expires_at=NULL,
              last_http_code=:http_code,last_error=NULL
            WHERE id=:task_id AND status='retrying' AND lease_id=:lease_id
              AND lease_expires_at>now()
            RETURNING id
            """,
            {"task_id": task_id, "lease_id": lease_id, "http_code": http_code},
        )

    async def mark_authority_busy(
        self,
        task_id: int,
        lease_id: UUID,
        *,
        retry_count: int,
        delay_s: int,
    ) -> None:
        """同一应用的并发投递只延期，不消耗外部投递重试次数。"""

        engine = self._engine()
        deferred = False
        async with engine.begin() as connection:
            result = await connection.execute(
                text(
                    """
                        UPDATE callback_task SET status='retrying',
                          next_retry_at=now()+make_interval(secs=>:delay_s),
                          lease_id=NULL,lease_expires_at=NULL,
                          last_http_code=NULL,last_error='CallbackAuthorityBusy'
                        WHERE id=:task_id AND status='retrying'
                          AND retry_count=:retry_count
                          AND lease_id=:lease_id AND lease_expires_at>now()
                        RETURNING id
                        """
                ),
                {
                    "task_id": task_id,
                    "lease_id": lease_id,
                    "retry_count": retry_count,
                    "delay_s": delay_s,
                },
            )
            deferred = result.scalar_one_or_none() is not None
            if deferred:
                await enqueue_outbox(
                    connection,
                    OutboxEventSpec(
                        event_type="callback.ready",
                        aggregate_type="callback_task",
                        aggregate_id=str(task_id),
                        task_name="app.tasks.deliver_callback",
                        queue="callback",
                        args=(task_id,),
                        dedup_key=f"callback:{task_id}:authority-busy:{lease_id}",
                    ),
                    available_delay_seconds=delay_s,
                )
        if not deferred:
            await self._fencing_miss(task_id, lease_id)

    async def mark_retry(
        self,
        task_id: int,
        lease_id: UUID,
        *,
        retry_count: int,
        delay_s: int,
        http_code: int | None,
        error: str | None,
    ) -> None:
        engine = self._engine()
        next_retry: object | None = None
        async with engine.begin() as connection:
            result = await connection.execute(
                text(
                    """
                        UPDATE callback_task SET
                          status='retrying',retry_count=retry_count+1,
                          next_retry_at=now()+make_interval(secs=>:delay_s),
                          lease_id=NULL,lease_expires_at=NULL,
                          last_http_code=:http_code,last_error=:error
                        WHERE id=:task_id AND status='retrying'
                          AND retry_count=:retry_count
                          AND lease_id=:lease_id AND lease_expires_at>now()
                        RETURNING retry_count
                        """
                ),
                {
                    "task_id": task_id,
                    "lease_id": lease_id,
                    "retry_count": retry_count,
                    "delay_s": delay_s,
                    "http_code": http_code,
                    "error": _safe_error(error),
                },
            )
            next_retry = result.scalar_one_or_none()
            if next_retry is not None:
                assert isinstance(next_retry, int) and not isinstance(next_retry, bool)
                await enqueue_outbox(
                    connection,
                    OutboxEventSpec(
                        event_type="callback.ready",
                        aggregate_type="callback_task",
                        aggregate_id=str(task_id),
                        task_name="app.tasks.deliver_callback",
                        queue="callback",
                        args=(task_id,),
                        dedup_key=f"callback:{task_id}:attempt:{int(next_retry)}",
                    ),
                    available_delay_seconds=delay_s,
                    capacity_wait="callback_retry",
                )
        if next_retry is None:
            await self._fencing_miss(task_id, lease_id)

    async def mark_dead(
        self,
        task_id: int,
        lease_id: UUID,
        *,
        retry_count: int,
        http_code: int | None,
        error: str | None,
    ) -> None:
        engine = self._engine()
        updated = False
        async with engine.begin() as connection:
            result = await connection.execute(
                text(
                    """
                        UPDATE callback_task SET
                          status='dead',finished_at=now(),next_retry_at=NULL,
                          lease_id=NULL,lease_expires_at=NULL,
                          last_http_code=:http_code,last_error=:error
                        WHERE id=:task_id AND status='retrying'
                          AND retry_count=:retry_count
                          AND lease_id=:lease_id AND lease_expires_at>now()
                        RETURNING id
                        """
                ),
                {
                    "task_id": task_id,
                    "lease_id": lease_id,
                    "retry_count": retry_count,
                    "http_code": http_code,
                    "error": _safe_error(error),
                },
            )
            updated = result.scalar_one_or_none() is not None
            if updated:
                await connection.execute(
                    text(
                        """
                            INSERT INTO worker_lease_event(
                              task_kind,task_id,event_type,lease_id
                            ) VALUES ('callback',:task_id,'dead',:lease_id)
                            """
                    ),
                    {"task_id": task_id, "lease_id": lease_id},
                )
        if not updated:
            await self._fencing_miss(task_id, lease_id)

    async def _state_update(self, statement: str, params: dict[str, object]) -> None:
        engine = self._engine()
        updated = False
        async with engine.begin() as connection:
            result = await connection.execute(text(statement), params)
            updated = result.scalar_one_or_none() is not None
        if not updated:
            task_id = params["task_id"]
            assert isinstance(task_id, int) and not isinstance(task_id, bool)
            lease_id = params["lease_id"]
            assert isinstance(lease_id, UUID)
            await self._fencing_miss(task_id, lease_id)

    async def _fencing_miss(self, task_id: int, lease_id: UUID) -> None:
        await self._record_lease_event(task_id, "fencing_miss", lease_id)
        raise CallbackLeaseLost("callback fencing token lost")

    async def _record_lease_event(
        self,
        task_id: int,
        event_type: str,
        lease_id: UUID,
    ) -> None:
        engine = self._engine()
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                        INSERT INTO worker_lease_event(
                          task_kind,task_id,event_type,lease_id
                        ) VALUES ('callback',:task_id,:event_type,:lease_id)
                        """
                ),
                {
                    "task_id": task_id,
                    "event_type": event_type,
                    "lease_id": lease_id,
                },
            )
