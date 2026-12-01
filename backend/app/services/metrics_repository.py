"""Prometheus 指标的 PostgreSQL 只读聚合仓储。"""

from __future__ import annotations

from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.sql_repository import SqlRepositoryBase
from app.services.metrics import MetricsFacts
from app.services.outbox import (
    OUTBOX_CAPACITY_ACTIVE_SQL,
    OUTBOX_CAPACITY_AGE_ELIGIBLE_SQL,
    OUTBOX_CAPACITY_AGE_SQL,
)

WORKER_LEASE_EVENT_TOTALS_SQL = """
    SELECT task_kind,event_type,count(event_type) count
    FROM worker_lease_event
    GROUP BY task_kind,event_type
    ORDER BY task_kind,event_type
"""
SEND_DB_FAILURE_EVENT_TOTALS_SQL = """
    SELECT phase,reason,event_count count
    FROM send_db_failure_event
    ORDER BY phase,reason
"""


class SqlMetricsRepository(SqlRepositoryBase):
    """只投影平台聚合值，禁止读取手机号、正文或厂商错误原文。"""

    _db_role = "metrics"
    _db_component = "metrics"

    async def _load_rates_and_vendor_errors(
        self,
        connection: AsyncConnection,
    ) -> tuple[tuple[tuple[str, float], ...], tuple[tuple[str, int], ...]]:
        """读取近 5 分钟发送速率与当前失败/重试分片错误码统计。"""

        rates_result = await connection.execute(
            text(
                """
                    SELECT b.category,
                      COALESCE(sum(c.phone_count),0)::double precision / 300.0 rate
                    FROM sms_chunk c
                    JOIN sms_batch b ON b.id=c.batch_id
                    WHERE c.submitted_at>=now()-interval '5 minutes'
                    GROUP BY b.category
                    ORDER BY b.category
                    """
            )
        )
        send_rates = tuple(
            (str(row["category"]), max(0.0, float(row["rate"]))) for row in rates_result.mappings()
        )
        errors_result = await connection.execute(
            text(
                """
                    SELECT vendor_code::text code,count(vendor_code) count
                    FROM sms_chunk
                    WHERE vendor_code IS NOT NULL
                      AND status IN ('failed','retrying')
                    GROUP BY vendor_code
                    ORDER BY vendor_code
                    """
            )
        )
        vendor_errors = tuple(
            (str(row["code"]), max(0, int(row["count"]))) for row in errors_result.mappings()
        )
        return send_rates, vendor_errors

    async def _load_core_counts(self, connection: AsyncConnection) -> RowMapping:
        """读取 uncertain 生命周期、回调/导出停滞、Outbox 与准入状态标量汇总。"""

        counts_result = await connection.execute(
            text(
                f"""
                    SELECT
                      (SELECT count(status) FROM sms_chunk
                       WHERE status='uncertain') uncertain,
                      (SELECT count(c.status) FROM sms_chunk c
                       LEFT JOIN sms_batch b ON b.id=c.batch_id
                       WHERE c.status='uncertain'
                         AND now()-COALESCE(c.uncertain_since,b.created_at)
                           < interval '24 hours') uncertain_active,
                      (SELECT count(c.status) FROM sms_chunk c
                       LEFT JOIN sms_batch b ON b.id=c.batch_id
                       WHERE c.status='uncertain'
                         AND now()-COALESCE(c.uncertain_since,b.created_at)
                           >= interval '24 hours') uncertain_overdue,
                      (SELECT count(status) FROM sms_chunk
                       WHERE status='unknown_terminal') unknown_terminal,
                      (SELECT count(state) FROM sms_uncertain_resolution
                       WHERE state='closed' AND effect_applied_at IS NOT NULL) manual_resolved,
                      (SELECT count(late_evidence_at) FROM sms_chunk
                       WHERE late_evidence_at IS NOT NULL) late_evidence,
                      (SELECT count(status) FROM callback_task
                       WHERE status='retrying') callback_retrying,
                      (SELECT count(status) FROM callback_task
                       WHERE status='dead') callback_dead,
                      (SELECT count(lease_id) FROM callback_task
                       WHERE lease_id IS NOT NULL
                         AND lease_expires_at<=now()) callback_stalled,
                      (SELECT count(lease_id) FROM export_task
                       WHERE lease_id IS NOT NULL
                         AND lease_expires_at<=now()) export_stalled,
                      (SELECT count(*) FROM outbox_event
                       WHERE {OUTBOX_CAPACITY_ACTIVE_SQL})
                         outbox_active,
                      (SELECT EXTRACT(EPOCH FROM (now()-min({OUTBOX_CAPACITY_AGE_SQL})))
                       FROM outbox_event
                       WHERE {OUTBOX_CAPACITY_AGE_ELIGIBLE_SQL})
                         outbox_oldest_age,
                      (SELECT count(*) FROM outbox_event
                       WHERE state='dead') outbox_dead,
                      (SELECT CASE WHEN valid_until>=now() THEN state ELSE 'closed' END
                       FROM send_admission_state WHERE scope='send') admission_state
                    """
            )
        )
        return counts_result.mappings().one()

    async def _load_queue_and_failure_totals(
        self,
        connection: AsyncConnection,
    ) -> tuple[
        tuple[tuple[str, int], ...],
        tuple[tuple[str, str, int], ...],
        tuple[tuple[str, str, int], ...],
    ]:
        """读取业务队列深度、Worker 租约事件与发送库故障事件统计。"""

        queue_result = await connection.execute(
            text(
                """
                    SELECT queue,count(*) count
                    FROM outbox_event
                    WHERE queue IN ('realtime','bulk')
                      AND state IN ('pending','leased','published','processing')
                    GROUP BY queue
                    ORDER BY queue
                    """
            )
        )
        queue_depths = tuple(
            (str(row["queue"]), max(0, int(row["count"]))) for row in queue_result.mappings()
        )
        lease_events_result = await connection.execute(text(WORKER_LEASE_EVENT_TOTALS_SQL))
        lease_events = tuple(
            (str(row["task_kind"]), str(row["event_type"]), max(0, int(row["count"])))
            for row in lease_events_result.mappings()
        )
        send_db_result = await connection.execute(text(SEND_DB_FAILURE_EVENT_TOTALS_SQL))
        send_db_failures = tuple(
            (str(row["phase"]), str(row["reason"]), max(0, int(row["count"])))
            for row in send_db_result.mappings()
        )
        return queue_depths, lease_events, send_db_failures

    async def _load_frequency_poll_and_drift(
        self,
        connection: AsyncConnection,
    ) -> tuple[
        tuple[tuple[str, int], ...],
        tuple[tuple[str, float], ...],
        list[RowMapping],
    ]:
        """读取当日频控剔除量、回执/上行拉取延迟与配额投影漂移事实。"""

        frequency_result = await connection.execute(
            text(
                """
                    SELECT category,COALESCE(sum(removed_freq),0) count
                    FROM sms_batch
                    WHERE created_at >= (
                      date_trunc('day',now() AT TIME ZONE 'Asia/Shanghai')
                      AT TIME ZONE 'Asia/Shanghai'
                    )
                    GROUP BY category
                    ORDER BY category
                    """
            )
        )
        frequency_filtered = tuple(
            (str(row["category"]), max(0, int(row["count"]))) for row in frequency_result.mappings()
        )
        poll_result = await connection.execute(
            text(
                """
                    SELECT CASE job_name
                             WHEN 'poll_report' THEN 'report'
                             WHEN 'poll_reply' THEN 'reply'
                           END source,
                           EXTRACT(epoch FROM now()-max(finished_at)) lag_seconds
                    FROM job_run
                    WHERE job_name IN ('poll_report','poll_reply')
                      AND status='success' AND finished_at IS NOT NULL
                    GROUP BY job_name
                    ORDER BY source
                    """
            )
        )
        poll_lags = tuple(
            (str(row["source"]), max(0.0, float(row["lag_seconds"])))
            for row in poll_result.mappings()
        )
        drift_result = await connection.execute(
            text(
                """
                    SELECT kind,mismatched_dimensions,absolute_delta
                    FROM usage_projection_drift ORDER BY kind
                    """
            )
        )
        return frequency_filtered, poll_lags, list(drift_result.mappings())

    async def _load_attempt_and_replay_totals(
        self,
        connection: AsyncConnection,
    ) -> tuple[tuple[tuple[str, int], ...], tuple[tuple[str, int], ...], int]:
        """读取近 5 分钟厂商提交结果分布与原始报文重放资格/待审计计数。"""

        outcome_result = await connection.execute(
            text(
                """
                    SELECT outcome,count(outcome) count
                    FROM sms_vendor_attempt
                    WHERE created_at>=now()-interval '5 minutes'
                    GROUP BY outcome
                    ORDER BY outcome
                    """
            )
        )
        send_submit_outcomes = tuple(
            (str(row["outcome"]), max(0, int(row["count"]))) for row in outcome_result.mappings()
        )
        eligibility_result = await connection.execute(
            text(
                """
                    SELECT replay_eligibility,count(replay_eligibility) count
                    FROM raw_vendor_log
                    GROUP BY replay_eligibility
                    ORDER BY replay_eligibility
                    """
            )
        )
        raw_replay_eligibility = tuple(
            (str(row["replay_eligibility"]), max(0, int(row["count"])))
            for row in eligibility_result.mappings()
        )
        pending_audit = await connection.scalar(
            text(
                """
                    SELECT count(*)
                    FROM raw_vendor_log
                    WHERE system_replay_audit_state='pending'
                    """
            )
        )
        return (
            send_submit_outcomes,
            raw_replay_eligibility,
            max(0, int(pending_audit or 0)),
        )

    async def _load_uncertain_resolution_groups(
        self,
        connection: AsyncConnection,
    ) -> tuple[tuple[tuple[str, str, str, int], ...], tuple[tuple[str, int], ...]]:
        """读取 uncertain 双人处置结果分组与不可恢复主体错误统计。"""

        effect_result = await connection.execute(
            text(
                """
                    SELECT
                      CASE
                        WHEN source_channel IN ('api','web')
                        THEN source_channel
                        ELSE 'other'
                      END source_channel,
                      action,
                      CASE state
                        WHEN 'closed' THEN 'applied'
                        WHEN 'effect_applied' THEN 'applied'
                        WHEN 'retryable_effect_error' THEN 'retryable'
                        WHEN 'manual_intervention_required' THEN 'manual'
                        WHEN 'effect_pending' THEN 'pending'
                        WHEN 'applying' THEN 'pending'
                        WHEN 'approved' THEN 'pending'
                        WHEN 'proposed' THEN 'pending'
                        ELSE 'other'
                      END result,
                      count(state) count
                    FROM sms_uncertain_resolution
                    GROUP BY 1,2,3
                    ORDER BY 1,2,3
                    """
            )
        )
        uncertain_effects = tuple(
            (
                str(row["source_channel"]),
                str(row["action"]),
                str(row["result"]),
                max(0, int(row["count"])),
            )
            for row in effect_result.mappings()
        )
        error_result = await connection.execute(
            text(
                """
                    SELECT
                      CASE
                        WHEN effect_error IN (
                          'source_context_invalid',
                          'usage_subject_invalid',
                          'source_app_invalid',
                          'source_category_invalid',
                          'generation_mismatch',
                          'actor_invalid'
                        ) THEN effect_error
                        ELSE 'other'
                      END kind,
                      count(effect_error) count
                    FROM sms_uncertain_resolution
                    WHERE state='manual_intervention_required'
                      AND effect_error IS NOT NULL
                    GROUP BY 1
                    ORDER BY 1
                    """
            )
        )
        subject_errors = tuple(
            (str(row["kind"]), max(0, int(row["count"]))) for row in error_result.mappings()
        )
        return uncertain_effects, subject_errors

    async def _load_uncertain_pending_and_recovered(
        self,
        connection: AsyncConnection,
    ) -> tuple[float, int]:
        """读取最老待执行 uncertain 处置时长与崩溃恢复子批次计数。"""

        oldest_pending = await connection.scalar(
            text(
                """
                    SELECT COALESCE(
                      EXTRACT(EPOCH FROM (
                        now()-min(COALESCE(confirmed_at, approved_at))
                      )),
                      0
                    )
                    FROM sms_uncertain_resolution
                    WHERE state IN (
                      'effect_pending','applying','retryable_effect_error'
                    )
                      AND COALESCE(confirmed_at, approved_at) IS NOT NULL
                    """
            )
        )
        child_recovered = await connection.scalar(
            text(
                """
                    SELECT count(recovered)
                    FROM sms_uncertain_child
                    WHERE recovered
                    """
            )
        )
        return max(0.0, float(oldest_pending or 0)), max(0, int(child_recovered or 0))

    async def load(self) -> MetricsFacts:
        """在同一只读连接中收集一次 scrape 的数据库事实。"""

        engine = self._engine()
        async with engine.connect() as connection:
            send_rates, vendor_errors = await self._load_rates_and_vendor_errors(connection)
            counts = await self._load_core_counts(connection)
            (
                queue_depths,
                lease_events,
                send_db_failures,
            ) = await self._load_queue_and_failure_totals(connection)
            frequency_filtered, poll_lags, drift_rows = await self._load_frequency_poll_and_drift(
                connection
            )
            (
                send_submit_outcomes,
                raw_replay_eligibility,
                pending_audit,
            ) = await self._load_attempt_and_replay_totals(connection)
            uncertain_effects, subject_errors = await self._load_uncertain_resolution_groups(
                connection
            )
            (
                oldest_pending_seconds,
                child_recovered,
            ) = await self._load_uncertain_pending_and_recovered(connection)
            oldest_age = max(0.0, float(counts.get("outbox_oldest_age") or 0))
            # 指标沿用已持久化的权威状态，不以原始容量重算并丢掉 hold/滞回。
            admission_state = str(counts.get("admission_state") or "closed")
            return MetricsFacts(
                send_rates=send_rates,
                vendor_errors=vendor_errors,
                uncertain=max(0, int(counts["uncertain"])),
                uncertain_lifecycle=(
                    ("active", max(0, int(counts["uncertain_active"]))),
                    ("overdue", max(0, int(counts["uncertain_overdue"]))),
                    ("unknown_terminal", max(0, int(counts["unknown_terminal"]))),
                    ("manual_resolved", max(0, int(counts["manual_resolved"]))),
                    ("late_evidence", max(0, int(counts["late_evidence"]))),
                ),
                callback_failures=(
                    ("retrying", max(0, int(counts["callback_retrying"]))),
                    ("dead", max(0, int(counts["callback_dead"]))),
                ),
                frequency_filtered=frequency_filtered,
                poll_lags=poll_lags,
                usage_projection_mismatches=tuple(
                    (str(row["kind"]), max(0, int(row["mismatched_dimensions"])))
                    for row in drift_rows
                ),
                usage_projection_absolute_delta=tuple(
                    (str(row["kind"]), max(0, int(row["absolute_delta"]))) for row in drift_rows
                ),
                worker_stalled_leases=(
                    ("callback", max(0, int(counts.get("callback_stalled", 0)))),
                    ("export", max(0, int(counts.get("export_stalled", 0)))),
                ),
                worker_lease_events=lease_events,
                send_db_failures=send_db_failures,
                queue_depths=queue_depths,
                raw_replay_eligibility=raw_replay_eligibility,
                system_replay_audit_pending=pending_audit,
                send_admission_state=admission_state,
                outbox_oldest_age_seconds=oldest_age,
                send_submit_outcomes=send_submit_outcomes,
                uncertain_effects=uncertain_effects,
                uncertain_effect_usage_subject_errors=subject_errors,
                uncertain_effect_oldest_pending_seconds=oldest_pending_seconds,
                uncertain_effect_child_recovered=child_recovered,
            )
