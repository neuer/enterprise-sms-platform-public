"""运维中心只读元数据分页、任务统计与 raw 状态查询仓储辅助。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import cast

from sqlalchemy import RowMapping, text

from app.core.jobtrack import JobSpec
from app.core.query_bounds import ensure_page_offset
from app.core.runtime_resources import ManagedAsyncEngine
from app.services.ops import (
    AlertLevel,
    AlertQuery,
    AlertRecord,
    JobRecord,
    OpsPage,
    RawLogQuery,
    RawLogRecord,
    RawSource,
    UncertainRecord,
    UnmatchedQuery,
    UnmatchedRecord,
)
from app.services.raw_lease import (
    STALE_LEASE_PREDICATE_SQL,
    SYSTEM_REPLAY_AUDIT_PENDING,
)
from app.services.raw_replay import (
    MAX_RAW_REPLAY_ATTEMPTS,
    RawReplayRecord,
)


class _SqlOpsQueriesMixin:
    """封装运维中心只读安全元数据查询；绝不选择 raw 密文对页面暴露或返回明文号码。"""

    def _engine(self) -> ManagedAsyncEngine:
        raise NotImplementedError

    async def list_jobs(
        self,
        specs: Sequence[JobSpec],
        *,
        now: datetime,
    ) -> tuple[JobRecord, ...]:
        if not specs:
            return ()
        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    """
                        WITH specs AS (
                          SELECT * FROM unnest(
                            CAST(:job_names AS text[]),CAST(:intervals AS integer[])
                          ) AS value(job_name,expect_interval_s)
                        ), latest AS (
                          SELECT DISTINCT ON (job_name) job_name,started_at,status,
                            duration_ms,items
                          FROM job_run ORDER BY job_name,started_at DESC,id DESC
                        ), stats AS (
                          SELECT job_name,
                            count(*) FILTER (WHERE status='success') success_count,
                            count(*) FILTER (WHERE status='failed') failed_count
                          FROM job_run
                          WHERE started_at>=CAST(:day_start AS timestamptz)
                            AND status IN ('success','failed')
                          GROUP BY job_name
                        )
                        SELECT s.job_name,l.started_at last_run_at,
                          l.status last_status,l.duration_ms last_duration_ms,
                          COALESCE(l.items,0) last_items,
                          COALESCE(
                            st.success_count::double precision /
                            NULLIF(st.success_count+st.failed_count,0),0
                          ) success_rate_24h,
                          (l.started_at IS NULL OR l.started_at < CAST(:now AS timestamptz) -
                            make_interval(secs=>s.expect_interval_s*2)) stalled
                        FROM specs s LEFT JOIN latest l USING(job_name)
                        LEFT JOIN stats st USING(job_name)
                        ORDER BY s.job_name
                        """
                ),
                {
                    "job_names": [spec.job_name for spec in specs],
                    "intervals": [spec.expect_interval_s for spec in specs],
                    "now": now,
                    "day_start": now - timedelta(hours=24),
                },
            )
            return tuple(
                JobRecord(
                    str(row["job_name"]),
                    row["last_run_at"],
                    str(row["last_status"]) if row["last_status"] is not None else None,
                    int(row["last_duration_ms"])
                    if row["last_duration_ms"] is not None
                    else None,
                    int(row["last_items"]),
                    float(row["success_rate_24h"]),
                    bool(row["stalled"]),
                )
                for row in result.mappings()
            )

    async def list_stale_unprocessed_raw_ids(
        self,
        *,
        limit: int = 20,
        max_attempts: int = MAX_RAW_REPLAY_ATTEMPTS,
    ) -> list[int]:
        """列出租约过期或尚未开始处理的未处理 raw，供自动重放。

        尝试次数少者优先，防止最老的永久毒丸垄断整个 LIMIT 窗口；达到
        上限的 raw 退出自动重放，仅保留人工重放入口。
        """

        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    f"""
                        SELECT id FROM raw_vendor_log
                        WHERE processed=false
                          AND capture_state='complete'
                          AND replay_eligibility='automatic'
                          AND replay_attempts<:max_attempts
                          AND (
                            {STALE_LEASE_PREDICATE_SQL.strip()}
                          )
                        ORDER BY replay_attempts,id
                        LIMIT :limit
                        """
                ),
                {"limit": limit, "max_attempts": max_attempts},
            )
            return [int(value) for value in result.scalars()]

    async def list_pending_system_replay_audit_ids(self, *, limit: int = 20) -> list[int]:
        """已处理但系统审计未完成的 raw，只补审计、不再认领。"""

        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    """
                        SELECT id FROM raw_vendor_log
                        WHERE processed=true
                          AND system_replay_audit_state=:pending
                        ORDER BY id
                        LIMIT :limit
                        """
                ),
                {"pending": SYSTEM_REPLAY_AUDIT_PENDING, "limit": limit},
            )
            return [int(value) for value in result.scalars()]

    def _raw_replay_record(self, row: RowMapping) -> RawReplayRecord:
        return RawReplayRecord(
            int(row["id"]),
            str(row["source"]),
            bytes(row["payload_enc"]),
            str(row["payload_sha256"]),
            int(row["key_version"]),
            bool(row["processed"]),
            int(row["http_status"]),
            str(row["content_encoding"]),
            str(row.get("capture_state") or "complete"),
            int(row["item_count"]) if row.get("item_count") is not None else 0,
            str(row.get("parse_state") or "unattempted"),
            str(row.get("replay_eligibility") or "manual"),
            str(row["error"]) if row.get("error") is not None else None,
            str(row["system_replay_audit_state"])
            if row.get("system_replay_audit_state") is not None
            else None,
            int(row["processing_lease_epoch"] or 0)
            if row.get("processing_lease_epoch") is not None
            else 0,
        )

    async def raw_replay_exhausted(
        self,
        raw_id: int,
        *,
        max_attempts: int = MAX_RAW_REPLAY_ATTEMPTS,
    ) -> bool:
        """该未处理 raw 是否已耗尽自动重放次数（告警一次并转人工）。"""

        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.scalar(
                text(
                    """
                        SELECT replay_attempts>=:max_attempts FROM raw_vendor_log
                        WHERE id=:raw_id AND processed=false
                        """
                ),
                {"raw_id": raw_id, "max_attempts": max_attempts},
            )
            return bool(result)

    async def load_raw_for_reevaluate(self, raw_id: int) -> RawReplayRecord | None:
        """读取 raw 供 parser 升级重评估：不占租约，不增加 replay_attempts。"""

        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    """
                        SELECT id,source,payload_enc,payload_sha256,key_version,
                          processed,item_count,http_status,content_encoding,
                          capture_state,parse_state,replay_eligibility,error
                        FROM raw_vendor_log
                        WHERE id=:raw_id
                        """
                ),
                {"raw_id": raw_id},
            )
            row = result.mappings().one_or_none()
            if row is None:
                return None
            return self._raw_replay_record(row)

    async def has_human_raw_replay_audit(self, raw_id: int) -> bool:
        """该 raw 是否已有 raw_replay 审计事实（人类补写前的结果边界）。

        系统重放若已落 system 审计，人类路径不得再补写或混用主体。
        """

        engine = self._engine()
        async with engine.connect() as connection:
            found = await connection.scalar(
                text(
                    """
                        SELECT 1 FROM audit_log
                        WHERE action='raw_replay'
                          AND object_type='raw_vendor_log'
                          AND object_id=CAST(CAST(:raw_id AS bigint) AS text)
                        LIMIT 1
                        """
                ),
                {"raw_id": raw_id},
            )
            return found is not None

    async def list_alerts(self, query: AlertQuery) -> OpsPage[AlertRecord]:
        where = """
          (CAST(:alert_type AS varchar(32)) IS NULL OR alert_type=:alert_type)
          AND (CAST(:level AS varchar(8)) IS NULL OR level=:level)
          AND (CAST(:start AS timestamptz) IS NULL OR created_at>=:start)
          AND (CAST(:end AS timestamptz) IS NULL OR created_at<=:end)
        """
        params = self._page_params(query.page, query.page_size) | {
            "alert_type": query.alert_type,
            "level": query.level,
            "start": query.start,
            "end": query.end,
        }
        engine = self._engine()
        async with engine.connect() as connection:
            count = await connection.execute(
                text("SELECT count(*) FROM alert_log WHERE " + where), params
            )
            result = await connection.execute(
                text(
                    "SELECT id,alert_type,level,title,detail,channels,created_at "
                    "FROM alert_log WHERE "
                    + where
                    + " ORDER BY created_at DESC,id DESC LIMIT :limit OFFSET :offset"
                ),
                params,
            )
            items = tuple(
                AlertRecord(
                    int(row["id"]),
                    str(row["alert_type"]),
                    cast(AlertLevel, str(row["level"])),
                    str(row["title"]),
                    row["detail"],
                    str(row["channels"]),
                    row["created_at"],
                )
                for row in result.mappings()
            )
            return OpsPage(items, int(count.scalar_one()), query.page, query.page_size)

    async def list_raw_logs(self, query: RawLogQuery) -> OpsPage[RawLogRecord]:
        where = """
          (CAST(:source AS varchar(8)) IS NULL OR source=:source)
          AND (CAST(:processed AS boolean) IS NULL OR processed=:processed)
        """
        params = self._page_params(query.page, query.page_size) | {
            "source": query.source,
            "processed": query.processed,
        }
        engine = self._engine()
        async with engine.connect() as connection:
            count = await connection.execute(
                text("SELECT count(*) FROM raw_vendor_log WHERE " + where), params
            )
            result = await connection.execute(
                text(
                    "SELECT id,source,item_count,cardinality(custom_ids) custom_id_count,"
                    "processed,error,fetched_at,capture_state,parse_state,"
                    "replay_eligibility FROM raw_vendor_log WHERE "
                    + where
                    + " ORDER BY fetched_at DESC,id DESC LIMIT :limit OFFSET :offset"
                ),
                params,
            )
            items = tuple(
                RawLogRecord(
                    int(row["id"]),
                    cast(RawSource, str(row["source"])),
                    int(row["item_count"]),
                    int(row["custom_id_count"]),
                    bool(row["processed"]),
                    str(row["error"]) if row["error"] is not None else None,
                    row["fetched_at"],
                    str(row.get("capture_state") or "complete"),
                    str(row.get("parse_state") or "unattempted"),
                    str(row.get("replay_eligibility") or "manual"),
                )
                for row in result.mappings()
            )
            return OpsPage(items, int(count.scalar_one()), query.page, query.page_size)

    async def list_uncertain(self, page: int, page_size: int) -> OpsPage[UncertainRecord]:
        params = self._page_params(page, page_size)
        engine = self._engine()
        async with engine.connect() as connection:
            count = await connection.execute(
                text(
                    """
                        SELECT count(*) FROM sms_chunk
                        WHERE status IN ('uncertain','unknown_terminal')
                        """
                ),
                params,
            )
            result = await connection.execute(
                text(
                    """
                        SELECT c.id chunk_id,trim(b.batch_no) batch_no,
                          trim(c.custom_id) custom_id,c.phone_count,c.vendor_code,
                          COALESCE(c.uncertain_since,b.created_at) uncertain_since,
                          GREATEST(0,EXTRACT(EPOCH FROM (
                            now()-COALESCE(c.uncertain_since,b.created_at)
                          ))::bigint) age_seconds,
                          c.status,r.id resolution_id,r.action resolution_action,
                          r.state resolution_state,r.proposer_account_id
                        FROM sms_chunk c JOIN sms_batch b ON b.id=c.batch_id
                        LEFT JOIN sms_uncertain_resolution r ON r.chunk_id=c.id
                        WHERE c.status IN ('uncertain','unknown_terminal')
                        ORDER BY COALESCE(c.uncertain_since,b.created_at),c.id
                        LIMIT :limit OFFSET :offset
                        """
                ),
                params,
            )
            items = tuple(
                UncertainRecord(
                    int(row["chunk_id"]),
                    str(row["batch_no"]),
                    str(row["custom_id"]),
                    int(row["phone_count"]),
                    int(row["vendor_code"]) if row["vendor_code"] is not None else None,
                    row["uncertain_since"],
                    int(row["age_seconds"]),
                    str(row["status"]),
                    int(row["resolution_id"]) if row.get("resolution_id") is not None else None,
                    str(row["resolution_action"])
                    if row.get("resolution_action") is not None
                    else None,
                    str(row["resolution_state"])
                    if row.get("resolution_state") is not None
                    else None,
                    int(row["proposer_account_id"])
                    if row.get("proposer_account_id") is not None
                    else None,
                )
                for row in result.mappings()
            )
            return OpsPage(items, int(count.scalar_one()), page, page_size)

    async def list_unmatched(self, query: UnmatchedQuery) -> OpsPage[UnmatchedRecord]:
        where = """
          (:has_phone=false OR phone_hmac=ANY(CAST(:phone_hmacs AS char(64)[])))
          AND (CAST(:start AS timestamptz) IS NULL OR report_time>=:start)
          AND (CAST(:end AS timestamptz) IS NULL OR report_time<=:end)
        """
        params = self._page_params(query.page, query.page_size) | {
            "has_phone": bool(query.phone_hmacs),
            "phone_hmacs": list(query.phone_hmacs),
            "start": query.start,
            "end": query.end,
        }
        engine = self._engine()
        async with engine.connect() as connection:
            count = await connection.execute(
                text("SELECT count(*) FROM unmatched_report WHERE " + where), params
            )
            result = await connection.execute(
                text(
                    "SELECT id,vendor_task_id,custom_id,phone_mask,report_status,"
                    "report_desc,report_time,created_at FROM unmatched_report WHERE "
                    + where
                    + " ORDER BY created_at DESC,id DESC LIMIT :limit OFFSET :offset"
                ),
                params,
            )
            items = tuple(
                UnmatchedRecord(
                    int(row["id"]),
                    str(row["vendor_task_id"]) if row["vendor_task_id"] is not None else None,
                    str(row["custom_id"]) if row["custom_id"] is not None else None,
                    str(row["phone_mask"]),
                    int(row["report_status"]) if row["report_status"] is not None else None,
                    str(row["report_desc"]) if row["report_desc"] is not None else None,
                    row["report_time"],
                    row["created_at"],
                )
                for row in result.mappings()
            )
            return OpsPage(items, int(count.scalar_one()), query.page, query.page_size)

    @staticmethod
    def _page_params(page: int, page_size: int) -> dict[str, object]:
        ensure_page_offset(page, page_size)
        return {"limit": page_size, "offset": (page - 1) * page_size}
