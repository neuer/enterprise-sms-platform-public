"""callback_task 管理端无 PII 分页查询与死信人工重试仓储辅助。"""

from __future__ import annotations

from sqlalchemy import text

from app.core.audit import AuditEvent
from app.core.auth.accounts import SecurityPrincipal
from app.core.query_bounds import ensure_page_offset
from app.core.runtime_resources import ManagedAsyncEngine
from app.services import callback_batch_event as batch_events
from app.services.callback_retry_eligibility import (
    conflict_for_reason,
    diagnosis_sql,
    list_retry_columns,
)


def _escape_like(value: str) -> str:
    """转义 LIKE 通配符（PostgreSQL 默认反斜杠转义）。"""

    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class _SqlCallbackAdminMixin:
    """封装管理面回调队列列表查询与 dead 任务人工重试。"""

    def _engine(self) -> ManagedAsyncEngine:
        raise NotImplementedError

    async def list_page(
        self,
        *,
        status: str | None,
        app_id: int | None,
        event: str | None,
        batch_no: str | None,
        page: int,
        size: int = 20,
    ) -> dict[str, object]:
        ensure_page_offset(page, size)
        where = """
          (CAST(:status AS varchar(10)) IS NULL
            OR t.status=CAST(:status AS varchar(10)))
          AND (CAST(:app_id AS bigint) IS NULL
            OR t.app_id=CAST(:app_id AS bigint))
          AND (CAST(:event AS varchar(20)) IS NULL
            OR t.event=CAST(:event AS varchar(20)))
        """
        params: dict[str, object] = {
            "status": status,
            "app_id": app_id,
            "event": event,
            "limit": size,
            "offset": (page - 1) * size,
        }
        if batch_no is not None and batch_no.strip():
            where += " AND trim(b.batch_no) ILIKE :batch_no"
            params["batch_no"] = f"%{_escape_like(batch_no.strip())}%"
        source = (
            " FROM callback_task t JOIN app a ON a.id=t.app_id"
            " LEFT JOIN sms_batch b ON b.id=t.batch_id"
            " LEFT JOIN callback_batch_event e ON e.task_id=t.id "
        )
        engine = self._engine()
        async with engine.connect() as connection:
            total_result = await connection.execute(
                text("SELECT count(*)" + source + "WHERE " + where),
                params,
            )
            rows_result = await connection.execute(
                text(
                    """
                        SELECT t.id,t.event_id,t.correlation_id,
                          t.app_id,a.name app_name,t.event,
                          trim(b.batch_no) batch_no,
                          cardinality(t.message_ids) reference_count,t.status,t.retry_count,
                          t.next_retry_at,t.lease_id,t.lease_expires_at,
                          t.takeover_count,
                          (t.lease_id IS NOT NULL AND t.lease_expires_at<=now()) stalled,
                          t.last_http_code,t.last_error,
                          t.created_at,t.finished_at, """
                    + list_retry_columns()
                    + ","
                    + batch_events.finished_snapshot_column()
                    + " AS finished_snapshot "
                    + source
                    + "WHERE "
                    + where
                    + " ORDER BY t.created_at DESC LIMIT :limit OFFSET :offset"
                ),
                params,
            )
            dead_result = await connection.execute(
                text("SELECT count(*) FROM callback_task WHERE status='dead'"),
            )
            return {
                "total": int(total_result.scalar_one()),
                "dead_total": int(dead_result.scalar_one()),
                "items": [dict(row) for row in rows_result.mappings()],
            }

    async def manual_retry(
        self,
        task_id: int,
        *,
        principal: SecurityPrincipal,
    ) -> None:
        import app.services.callback_repository as _entry

        engine = self._engine()
        async with engine.begin() as connection:
            # 恢复保护状态前先锁批次，与幂等退役保持 batch → callback 的顺序。
            await connection.execute(
                text(
                    """
                    SELECT public.lock_callback_idempotency_batch(:task_id)
                """
                ),
                {"task_id": task_id},
            )

            result = await connection.execute(
                text(
                    """
                        UPDATE callback_task t SET status='pending',retry_count=0,
                          next_retry_at=NULL,last_http_code=NULL,last_error=NULL,
                          lease_id=NULL,lease_expires_at=NULL,finished_at=NULL
                        FROM app a
                        WHERE t.id=:task_id AND t.status='dead'
                          AND t.last_error IS DISTINCT FROM 'CallbackConfigRevoked'
                          AND a.id=t.app_id AND a.status=1
                          AND a.callback_url=t.url
                          AND a.callback_secret_enc=t.callback_secret_enc
                          AND (
                            t.event<>'message.report'
                            OR a.callback_report_enabled=true
                          )
                          AND NOT EXISTS (
                            SELECT 1 FROM callback_batch_event e
                            WHERE e.task_id=t.id AND e.legacy_unavailable
                          )
                        RETURNING t.id
                        """
                ),
                {"task_id": task_id},
            )
            if result.scalar_one_or_none() is None:
                queried = await connection.execute(text(diagnosis_sql()), {"task_id": task_id})
                row = queried.mappings().one_or_none()
                if row is None:
                    raise _entry.CallbackTaskNotFound("回调任务不存在")
                raise conflict_for_reason(row["retry_block_reason"])
            await _entry.insert_audit(
                connection,
                AuditEvent(
                    principal=principal,
                    role=principal.role,
                    action="callback_retry",
                    object_type="callback_task",
                    object_id=str(task_id),
                    after={"status": "pending"},
                ),
            )
            await connection.execute(
                text(
                    """
                        INSERT INTO worker_lease_event(
                          task_kind,task_id,event_type,lease_id
                        ) VALUES ('callback',:task_id,'manual_retry',NULL)
                        """
                ),
                {"task_id": task_id},
            )
