"""状态报告 raw、消息回写与 unmatched 的 PostgreSQL 仓储。"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from time import monotonic
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.services.report_timeout import SweepResult

from sqlalchemy import RowMapping, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.runtime_resources import ManagedAsyncEngine
from app.services.callback_repository import (
    enqueue_batch_finished,
    enqueue_message_report,
)
from app.services.raw_lease import (
    FENCED_METADATA_SQL,
    PERSIST_LEASE_COLUMNS,
    PERSIST_LEASE_VALUES,
    PERSIST_STARTED_AT_SQL,
    RAW_LEASE_SECONDS,
    SYSTEM_REPLAY_AUDIT_PENDING,
    RawProcessingLease,
    commit_fenced_raw_update,
    fenced_terminal_sql,
    new_lease_id,
    record_raw_heartbeat_lost,
    renew_raw_lease,
    require_lease,
)
from app.services.raw_parse import (
    ELIGIBILITY_NEVER,
    PARSE_PROCESSED,
    mark_error_column_values,
    persist_column_values,
)
from app.services.report_ingest import (
    FailureRateAlert,
    ProtectedReport,
)
from app.services.report_projection import (
    NO_REPORT_EVIDENCE,
    TRUSTED_REPORT_EVIDENCE,
)
from app.services.report_repository.apply import _SqlReportApplyMixin
from app.services.report_repository.timeout import (
    _apply_local_timeouts,
    _BatchSweepOutcome,
    _SqlReportTimeoutMixin,
)
from app.settings import Settings

__all__ = [
    "SqlReportRepository",
    "_BatchSweepOutcome",
    "_apply_local_timeouts",
    "commit_fenced_raw_update",
    "enqueue_batch_finished",
    "enqueue_message_report",
    "evaluate_failure_rate",
]

LOGGER = logging.getLogger(__name__)
_CUSTOM_ID_RE = re.compile(r"^[A-Za-z0-9]{32}$")


class SqlReportRepository(_SqlReportApplyMixin, _SqlReportTimeoutMixin):
    def __init__(self, settings: Settings | None = None) -> None:
        super().__init__(settings)
        self._leases: dict[int, RawProcessingLease] = {}
        self.on_claimed_batch: Callable[[AsyncConnection, int], Awaitable[None]] | None = None

    def remember_lease(self, lease: RawProcessingLease) -> None:
        self._leases[lease.raw_id] = lease

    def _lease_for(self, raw_id: int, lease: RawProcessingLease | None) -> RawProcessingLease:
        return require_lease(lease or self._leases.get(raw_id), raw_id)

    async def persist_raw(self, **values: object) -> int:
        """独立事务提交完整 raw 密文，返回后业务解析才可开始。"""

        payload: dict[str, object] = dict(values)
        acquire = bool(payload.pop("acquire_processing_lease", True))
        payload["capture_state"] = payload.get("capture_state") or "complete"
        raw_status = payload.get("http_status")
        http_status = (
            int(raw_status)
            if not isinstance(raw_status, bool) and isinstance(raw_status, (int, str))
            else None
        )
        payload.update(
            persist_column_values(
                capture_state=str(payload["capture_state"]),
                http_status=http_status,
                content_encoding=str(payload.get("content_encoding") or "identity"),
            )
        )
        lease_id = new_lease_id() if acquire else None
        payload["acquire_processing_lease"] = acquire
        payload["processing_lease_id"] = str(lease_id) if lease_id is not None else None
        payload["lease_seconds"] = RAW_LEASE_SECONDS
        engine = self._engine()
        async with engine.begin() as connection:
            result = await connection.execute(
                text(
                    f"""
                        INSERT INTO raw_vendor_log (
                          source,payload_enc,payload_sha256,key_version,http_status,
                          content_encoding,custom_ids,item_count,processing_started_at,
                          capture_state,parse_state,replay_eligibility,
                          {PERSIST_LEASE_COLUMNS.strip()}
                        ) VALUES (
                          'report',:payload_enc,:payload_sha256,:key_version,:http_status,
                          :content_encoding,
                          CAST(:custom_ids AS text[]),:item_count,
                          {PERSIST_STARTED_AT_SQL.strip()},
                          COALESCE(:capture_state,'complete'),
                          COALESCE(:parse_state,'unattempted'),
                          COALESCE(:replay_eligibility,'manual'),
                          {PERSIST_LEASE_VALUES.strip()}
                        ) RETURNING id
                        """
                ),
                payload,
            )
            raw_id = int(result.scalar_one())
        if lease_id is not None:
            self.remember_lease(RawProcessingLease(raw_id, lease_id, 1))
        return raw_id

    async def renew_processing_lease(self, lease: RawProcessingLease) -> datetime:
        engine = self._engine()
        return await renew_raw_lease(engine, lease)

    async def record_heartbeat_failure(
        self,
        lease: RawProcessingLease,
        _error: Exception,
    ) -> None:
        """记录无 PII 的 heartbeat_lost；失败向外抛出让 Heartbeat 记日志。"""

        engine = self._engine()
        async with engine.begin() as connection:
            await record_raw_heartbeat_lost(
                connection, raw_id=lease.raw_id, lease_id=lease.lease_id
            )

    async def update_metadata(
        self,
        raw_id: int,
        *,
        custom_ids: list[str],
        item_count: int,
        lease: RawProcessingLease | None = None,
    ) -> None:
        """raw 已提交后补充不含 PII 的索引元数据。"""

        token = self._lease_for(raw_id, lease)
        engine = self._engine()
        await commit_fenced_raw_update(
            engine,
            FENCED_METADATA_SQL + " AND source='report'",
            {
                "id": raw_id,
                "custom_ids": custom_ids,
                "item_count": item_count,
                "lease_id": str(token.lease_id),
                "epoch": token.epoch,
            },
            lease=token,
        )

    async def filter_known_custom_ids(self, custom_ids: list[str]) -> list[str]:
        """过滤并回查合法 32 位 customId，以 char(32)[] 走唯一索引避免全表扫描。"""

        candidates = sorted(
            {
                trimmed
                for item in custom_ids
                if isinstance(item, str)
                and _CUSTOM_ID_RE.fullmatch(trimmed := item.strip()) is not None
            }
        )
        if not candidates:
            return []
        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    "SELECT trim(custom_id) AS custom_id FROM sms_chunk "
                    "WHERE custom_id = ANY(CAST(:custom_ids AS char(32)[])) ORDER BY 1"
                ),
                {"custom_ids": candidates},
            )
            return [str(value) for value in result.scalars()]

    @staticmethod
    async def _persist_event(
        connection: AsyncConnection,
        raw_id: int,
        report: ProtectedReport,
    ) -> None:
        """以数据库主键幂等写入不可变报告事实。"""

        await connection.execute(
            text(
                """
                INSERT INTO report_event(
                  event_key,raw_id,vendor_task_id,custom_id,
                  phone_enc,phone_hmac,phone_mask,key_version,
                  report_status,message_status,report_desc,report_time
                ) VALUES (
                  CAST(:event_key AS char(64)),:raw_id,
                  CAST(:vendor_task_id AS varchar(64)),
                  CAST(:custom_id AS varchar(64)),
                  :phone_enc,CAST(:phone_hmac AS char(64)),:phone_mask,:key_version,
                  CAST(:report_status AS smallint),:message_status,
                  :report_desc,:report_time
                )
                ON CONFLICT(event_key) DO NOTHING
                """
            ),
            {
                "event_key": report.event_key,
                "raw_id": raw_id,
                "vendor_task_id": report.vendor_task_id,
                "custom_id": report.custom_id,
                "phone_enc": report.phone_enc,
                "phone_hmac": report.phone_hmac,
                "phone_mask": report.phone_mask,
                "key_version": report.key_version,
                "report_status": report.report_status,
                "message_status": report.message_status,
                "report_desc": report.report_desc,
                "report_time": report.report_time,
            },
        )

    async def failure_rate_candidate(self, batch_id: int) -> FailureRateAlert | None:
        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    """
                        SELECT id batch_id,batch_no,status,delivered,failed,
                          COALESCE((SELECT value::int FROM sys_config
                            WHERE key='fail_rate_threshold'),20) threshold,
                          COALESCE((SELECT value::int FROM sys_config
                            WHERE key='fail_rate_min_total'),50) min_total
                        FROM sms_batch WHERE id=:batch_id
                        """
                ),
                {"batch_id": batch_id},
            )
            row = result.mappings().one_or_none()
            return evaluate_failure_rate(row) if row is not None else None

    async def persist_unmatched(self, raw_id: int, report: ProtectedReport) -> None:
        engine = self._engine()
        async with engine.begin() as connection:
            await self._persist_event(connection, raw_id, report)
            await connection.execute(
                text(
                    """
                        INSERT INTO unmatched_report (
                          event_key,vendor_task_id,custom_id,
                          phone_enc,phone_hmac,phone_mask,
                          key_version,report_status,report_desc,report_time
                        ) SELECT
                          CAST(:event_key AS char(64)),
                          CAST(:vendor_task_id AS varchar(64)),
                          CAST(:custom_id AS varchar(64)),
                          :phone_enc,CAST(:phone_hmac AS char(64)),:phone_mask,
                          :key_version,CAST(:report_status AS smallint),
                          :report_desc,CAST(:report_time AS timestamptz)
                        ON CONFLICT(event_key) DO NOTHING
                        """
                ),
                {
                    "event_key": report.event_key,
                    "vendor_task_id": report.vendor_task_id,
                    "custom_id": report.custom_id,
                    "phone_enc": report.phone_enc,
                    "phone_hmac": report.phone_hmac,
                    "phone_mask": report.phone_mask,
                    "key_version": report.key_version,
                    "report_status": report.report_status,
                    "report_desc": report.report_desc,
                    "report_time": report.report_time,
                },
            )

    async def mark_processed(
        self,
        raw_id: int,
        *,
        lease: RawProcessingLease | None = None,
        system_audit_intent: bool = False,
    ) -> None:
        await self._mark_raw(
            raw_id,
            processed=True,
            error=None,
            parse_state=PARSE_PROCESSED,
            replay_eligibility=ELIGIBILITY_NEVER,
            lease=lease,
            system_audit_intent=system_audit_intent,
        )

    async def mark_error(
        self,
        raw_id: int,
        error: str,
        *,
        lease: RawProcessingLease | None = None,
        exc: BaseException | None = None,
    ) -> None:
        columns = mark_error_column_values(error, exc=exc)
        await self._mark_raw(
            raw_id,
            processed=False,
            error=error,
            parse_state=columns["parse_state"],
            replay_eligibility=columns["replay_eligibility"],
            lease=lease,
        )

    async def _mark_raw(
        self,
        raw_id: int,
        *,
        processed: bool,
        error: str | None,
        parse_state: str,
        replay_eligibility: str,
        lease: RawProcessingLease | None = None,
        system_audit_intent: bool = False,
    ) -> None:
        token = self._lease_for(raw_id, lease)
        engine = self._engine()
        error_type = "ReportProcessingError"
        if error is not None:
            candidate_type = error.partition(":")[0]
            if candidate_type in {
                "OperationalError",
                "DataError",
                "IntegrityError",
                "InterfaceError",
                "TimeoutError",
                "ConnectionError",
                "VendorProtocolError",
                "VendorApiError",
                "ValueError",
                "TypeError",
                "RuntimeError",
            }:
                error_type = candidate_type
        params: dict[str, object] = {
            "id": raw_id,
            "processed": processed,
            "error": (
                f"{error_type}: report {parse_state}; replay={replay_eligibility}"
                if error is not None
                else None
            ),
            "parse_state": parse_state,
            "replay_eligibility": replay_eligibility,
            "lease_id": str(token.lease_id),
            "epoch": token.epoch,
        }
        if system_audit_intent:
            params["system_replay_audit_state"] = SYSTEM_REPLAY_AUDIT_PENDING
        await commit_fenced_raw_update(
            engine,
            fenced_terminal_sql(system_audit_intent=system_audit_intent),
            params,
            lease=token,
        )
        self._leases.pop(raw_id, None)

    async def expire_due_reports(
        self,
        *,
        timeout_hours: int,
        batch_limit: int,
        message_limit_per_batch: int,
        max_round_seconds: float,
        statement_timeout_ms: int,
        lock_timeout_ms: int,
    ) -> SweepResult:
        """有界短事务扫描到期 sent 消息；每批独立提交，锁冲突 SKIP LOCKED。"""

        from app.services.report_timeout import SweepResult, parse_report_timeout_hours

        hours = parse_report_timeout_hours(timeout_hours)
        engine = self._engine()
        candidates = 0
        batches_changed = 0
        messages_changed = 0
        skipped_locked = 0
        failed = 0
        more_remaining = False
        visited: set[int] = set()
        deadline = monotonic() + max_round_seconds
        try:
            async with asyncio.timeout(max_round_seconds):
                for _attempt in range(batch_limit):
                    remaining_s = deadline - monotonic()
                    if remaining_s <= 0:
                        more_remaining = True
                        break
                    remaining_ms = max(1, int(remaining_s * 1000))
                    try:
                        outcome = await self._expire_one_due_batch(
                            engine,
                            timeout_hours=hours,
                            message_limit=message_limit_per_batch,
                            exclude_ids=visited,
                            statement_timeout_ms=min(statement_timeout_ms, remaining_ms),
                            lock_timeout_ms=min(lock_timeout_ms, remaining_ms),
                        )
                    except asyncio.CancelledError:
                        raise
                    except TimeoutError:
                        more_remaining = True
                        break
                    except (
                        SQLAlchemyError,
                        OSError,
                        RuntimeError,
                        ValueError,
                        TypeError,
                        KeyError,
                    ):
                        failed += 1
                        more_remaining = True
                        LOGGER.warning("report timeout storage unavailable")
                        break
                    if outcome.kind == "empty":
                        if await self._due_batches_exist(
                            engine,
                            timeout_hours=hours,
                            exclude_ids=visited,
                        ):
                            skipped_locked += 1
                            more_remaining = True
                        break
                    visited.add(outcome.batch_id)
                    candidates += 1
                    if outcome.kind == "failed":
                        failed += 1
                        more_remaining = True
                        continue
                    if outcome.messages_changed:
                        batches_changed += 1
                        messages_changed += outcome.messages_changed
                    if outcome.more_in_batch:
                        more_remaining = True
                if len(visited) >= batch_limit:
                    more_remaining = True
        except TimeoutError:
            more_remaining = True
        return SweepResult(
            candidates=candidates,
            batches_changed=batches_changed,
            messages_changed=messages_changed,
            skipped_locked=skipped_locked,
            failed=failed,
            more_remaining=more_remaining,
        )

    async def _expire_one_due_batch(
        self,
        engine: ManagedAsyncEngine,
        *,
        timeout_hours: int,
        message_limit: int,
        exclude_ids: set[int],
        statement_timeout_ms: int,
        lock_timeout_ms: int,
    ) -> _BatchSweepOutcome:
        claim = await self._claim_due_timeout_batch(
            engine,
            timeout_hours=timeout_hours,
            exclude_ids=exclude_ids,
            statement_timeout_ms=statement_timeout_ms,
            lock_timeout_ms=lock_timeout_ms,
        )
        if claim is None:
            return _BatchSweepOutcome("empty", 0, 0, False)
        batch_id, generation = claim
        try:
            async with engine.begin() as connection:
                await _apply_local_timeouts(
                    connection,
                    statement_timeout_ms=statement_timeout_ms,
                    lock_timeout_ms=lock_timeout_ms,
                )
                owned = (
                    await connection.execute(
                        text(
                            """
                    SELECT id FROM sms_batch
                    WHERE id=:id AND report_timeout_generation=:generation
                    FOR UPDATE SKIP LOCKED
                """
                        ),
                        {"id": batch_id, "generation": generation},
                    )
                ).scalar_one_or_none()
                if owned is None:
                    return _BatchSweepOutcome("deferred", batch_id, 0, True)
                try:
                    if self.on_claimed_batch is not None:
                        await self.on_claimed_batch(connection, batch_id)
                    picked = await connection.execute(
                        text(
                            f"""
                            SELECT m.id, m.created_at
                            FROM sms_message m
                            JOIN sms_chunk c ON c.id=m.chunk_id
                            WHERE m.batch_id=:batch_id
                              AND m.status='sent'
                              AND ({NO_REPORT_EVIDENCE} OR {TRUSTED_REPORT_EVIDENCE})
                              AND c.submitted_at < now() - make_interval(hours=>:hours)
                            ORDER BY m.id, m.created_at
                            LIMIT :message_limit
                            FOR UPDATE OF m
                            """
                        ),
                        {
                            "batch_id": batch_id,
                            "hours": timeout_hours,
                            "message_limit": message_limit,
                        },
                    )
                    rows = list(picked.mappings())
                    await self._repair_report_projection(
                        connection,
                        batch_id,
                        [(int(row["id"]), row["created_at"]) for row in rows],
                    )
                    updated = await connection.execute(
                        text(
                            f"""
                            WITH expired AS (
                              UPDATE sms_message m SET status='unknown'
                              FROM sms_chunk c,
                              unnest(
                                CAST(:ids AS bigint[]),
                                CAST(:created_ats AS timestamptz[])
                              ) AS p(id, created_at)
                              WHERE m.id=p.id AND m.created_at=p.created_at
                                AND m.chunk_id=c.id
                                AND m.batch_id=:batch_id
                                AND m.status='sent'
                                AND {NO_REPORT_EVIDENCE}
                                AND c.submitted_at < now()-make_interval(hours=>:hours)
                              RETURNING m.created_at
                            ), dirty AS (
                              INSERT INTO stat_dirty_date(stat_date)
                              SELECT DISTINCT CAST(
                                created_at AT TIME ZONE 'Asia/Shanghai' AS date
                              ) FROM expired
                              ON CONFLICT(stat_date) DO NOTHING
                            )
                            SELECT count(*) FROM expired
                            """
                        ),
                        {
                            "batch_id": batch_id,
                            "hours": timeout_hours,
                            "ids": [int(row["id"]) for row in rows],
                            "created_ats": [row["created_at"] for row in rows],
                        },
                    )
                    changed = int(updated.scalar_one())
                    remaining = await self._batch_has_due_sent(
                        connection, batch_id=batch_id, timeout_hours=timeout_hours
                    )
                    if changed:
                        await self._refresh_batch(
                            connection,
                            batch_id,
                            batch_locked=True,
                            unknown_delta=changed,
                        )
                    await connection.execute(
                        text(
                            """
                        UPDATE sms_batch SET report_timeout_failures=0,
                          report_timeout_next_attempt_at=NULL
                        WHERE id=:id AND report_timeout_generation=:generation
                    """
                        ),
                        {"id": batch_id, "generation": generation},
                    )
                    return _BatchSweepOutcome("changed", batch_id, changed, remaining)
                except asyncio.CancelledError:
                    raise
        except asyncio.CancelledError:
            raise
        except (
            SQLAlchemyError,
            OSError,
            TimeoutError,
            RuntimeError,
            ValueError,
            TypeError,
            KeyError,
        ):
            await self._record_timeout_failure(
                engine,
                batch_id=batch_id,
                generation=generation,
                statement_timeout_ms=statement_timeout_ms,
                lock_timeout_ms=lock_timeout_ms,
            )
            return _BatchSweepOutcome("failed", batch_id, 0, False)


def _int_col(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str, bytes, bytearray)):
        raise TypeError("failure rate column must be integer-convertible")
    return int(value)


def evaluate_failure_rate(row: RowMapping | Mapping[str, object]) -> FailureRateAlert | None:
    """用整数交叉乘法判断终态批次失败率，避免浮点阈值漂移。"""

    delivered = _int_col(row["delivered"])
    failed = _int_col(row["failed"])
    threshold = _int_col(row["threshold"])
    denominator = delivered + failed
    if (
        str(row["status"]) != "completed"
        or denominator < _int_col(row["min_total"])
        or failed * 100 <= threshold * denominator
    ):
        return None
    return FailureRateAlert(
        batch_id=_int_col(row["batch_id"]),
        batch_no=str(row["batch_no"]),
        delivered=delivered,
        failed=failed,
        threshold=threshold,
    )
