"""状态报告超时扫描的参数读取、候选抢占与失败退避 SQL 辅助。"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.runtime_resources import ManagedAsyncEngine
from app.core.sql_repository import SqlRepositoryBase


@dataclass(frozen=True, slots=True)
class _BatchSweepOutcome:
    kind: str
    batch_id: int
    messages_changed: int
    more_in_batch: bool


async def _apply_local_timeouts(
    connection: AsyncConnection,
    *,
    statement_timeout_ms: int,
    lock_timeout_ms: int,
) -> None:
    await connection.execute(
        text("SELECT set_config('statement_timeout', :value, true)"),
        {"value": str(statement_timeout_ms)},
    )
    await connection.execute(
        text("SELECT set_config('lock_timeout', :value, true)"),
        {"value": str(lock_timeout_ms)},
    )


class _SqlReportTimeoutMixin(SqlRepositoryBase):
    """封装无报告置 unknown 扫描的纯 SQL 查询、抢占与退避写入。"""

    async def report_timeout_hours(self) -> int:
        return await self.require_report_timeout_hours()

    async def require_report_timeout_hours(self) -> int:
        """读取并校验无报告置 unknown 的时长；缺失或损坏立即失败。"""

        from app.services.report_timeout import parse_report_timeout_hours

        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text("SELECT value FROM sys_config WHERE key='report_timeout_hours'")
            )
            return parse_report_timeout_hours(result.scalar_one_or_none())

    async def load_sweep_config(self) -> dict[str, str]:
        """读取超时扫描有界参数；缺键由调用方回落到注册默认值。"""

        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    """
                        SELECT key, value FROM sys_config WHERE key IN (
                          'report_timeout_batch_limit',
                          'report_timeout_message_limit',
                          'report_timeout_round_seconds',
                          'report_timeout_statement_ms',
                          'report_timeout_lock_ms'
                        )
                        """
                )
            )
            return {str(row["key"]): str(row["value"]) for row in result.mappings()}

    async def _due_batches_exist(
        self,
        engine: ManagedAsyncEngine,
        *,
        timeout_hours: int,
        exclude_ids: set[int],
    ) -> bool:
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    """
                    SELECT EXISTS (
                      SELECT 1
                      FROM sms_batch b
                      WHERE EXISTS (
                        SELECT 1
                        FROM sms_message m
                        JOIN sms_chunk c ON c.id=m.chunk_id AND c.batch_id=m.batch_id
                        WHERE m.batch_id=b.id
                          AND m.status='sent'
                          AND c.submitted_at < now() - make_interval(hours=>:hours)
                      )
                      AND NOT (b.id = ANY(CAST(:exclude_ids AS bigint[])))
                    )
                    """
                ),
                {"hours": timeout_hours, "exclude_ids": list(exclude_ids)},
            )
            return bool(result.scalar_one())

    async def _claim_due_timeout_batch(
        self,
        engine: ManagedAsyncEngine,
        *,
        timeout_hours: int,
        exclude_ids: set[int],
        statement_timeout_ms: int,
        lock_timeout_ms: int,
    ) -> tuple[int, int] | None:
        """独立提交领取代际和调度位置；租约覆盖最大 120 秒轮次及清理余量。"""

        async with engine.begin() as connection:
            await _apply_local_timeouts(
                connection,
                statement_timeout_ms=statement_timeout_ms,
                lock_timeout_ms=lock_timeout_ms,
            )
            claimed = await connection.execute(
                text(
                    """
                    SELECT b.id
                    FROM sms_batch b
                    WHERE EXISTS (
                      SELECT 1
                      FROM sms_message m
                      JOIN sms_chunk c ON c.id=m.chunk_id AND c.batch_id=m.batch_id
                      WHERE m.batch_id=b.id
                        AND m.status='sent'
                        AND c.submitted_at < now() - make_interval(hours=>:hours)
                    )
                    AND NOT (b.id = ANY(CAST(:exclude_ids AS bigint[])))
                    AND (b.report_timeout_next_attempt_at IS NULL
                      OR b.report_timeout_next_attempt_at <= now())
                    ORDER BY b.report_timeout_last_attempt_at NULLS FIRST, b.id
                    LIMIT 1
                    FOR UPDATE OF b SKIP LOCKED
                    """
                ),
                {"hours": timeout_hours, "exclude_ids": list(exclude_ids)},
            )
            raw_id = claimed.scalar_one_or_none()
            if raw_id is None:
                return None
            row = (
                await connection.execute(
                    text(
                        """
                    UPDATE sms_batch SET
                      report_timeout_generation=report_timeout_generation+1,
                      report_timeout_last_attempt_at=clock_timestamp(),
                      report_timeout_next_attempt_at=clock_timestamp()+interval '150 seconds'
                    WHERE id=:id RETURNING id,report_timeout_generation
                """
                    ),
                    {"id": int(raw_id)},
                )
            ).one()
            return int(row[0]), int(row[1])

    async def _record_timeout_failure(
        self,
        engine: ManagedAsyncEngine,
        *,
        batch_id: int,
        generation: int,
        statement_timeout_ms: int,
        lock_timeout_ms: int,
    ) -> None:
        """业务回滚后独立保存退避；旧代际或已终结批次不得被迟到失败覆盖。"""

        async with engine.begin() as connection:
            await _apply_local_timeouts(
                connection,
                statement_timeout_ms=statement_timeout_ms,
                lock_timeout_ms=lock_timeout_ms,
            )
            await connection.execute(
                text(
                    """
                UPDATE sms_batch b SET
                  report_timeout_generation=report_timeout_generation+1,
                  report_timeout_failures=LEAST(report_timeout_failures+1,16),
                  report_timeout_next_attempt_at=clock_timestamp()+make_interval(
                    secs=>LEAST(300, power(2,LEAST(report_timeout_failures+1,9)))
                  )
                WHERE b.id=:id AND b.report_timeout_generation=:generation
                  AND b.report_timeout_next_attempt_at IS NOT NULL
                  AND EXISTS (
                    SELECT 1 FROM sms_message m WHERE m.batch_id=b.id AND m.status='sent'
                  )
            """
                ),
                {"id": batch_id, "generation": generation},
            )

    @staticmethod
    async def _batch_has_due_sent(
        connection: AsyncConnection,
        *,
        batch_id: int,
        timeout_hours: int,
    ) -> bool:
        result = await connection.execute(
            text(
                """
                SELECT EXISTS (
                  SELECT 1
                  FROM sms_message m
                  JOIN sms_chunk c ON c.id=m.chunk_id AND c.batch_id=m.batch_id
                  WHERE m.batch_id=:batch_id
                    AND m.status='sent'
                    AND c.submitted_at < now() - make_interval(hours=>:hours)
                )
                """
            ),
            {"batch_id": batch_id, "timeout_hours": timeout_hours, "hours": timeout_hours},
        )
        return bool(result.scalar_one())
