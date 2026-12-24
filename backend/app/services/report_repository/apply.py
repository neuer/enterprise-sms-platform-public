"""状态报告投影回写、批次计数刷新与可信投影修复仓储辅助。"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.sql_repository import SqlRepositoryBase
from app.notify.source import is_bridged
from app.services.report_ingest import ProtectedReport, ReportApplyResult
from app.services.report_projection import (
    TRUSTED_REPORT_EVIDENCE,
    repair_message_projection_from_report,
)
from app.vendor.routing import report_may_apply

LOGGER = logging.getLogger("app.services.report_repository")


class _SqlReportApplyMixin(SqlRepositoryBase):
    """封装状态报告匹配、单调投影更新与批次计数联动。"""

    @staticmethod
    async def _persist_event(
        connection: AsyncConnection,
        raw_id: int,
        report: ProtectedReport,
    ) -> None:
        raise NotImplementedError

    @staticmethod
    async def _lock_batch(connection: AsyncConnection, batch_id: int) -> None:
        await connection.execute(
            text("SELECT id FROM sms_batch WHERE id=:batch_id FOR UPDATE"),
            {"batch_id": batch_id},
        )

    @classmethod
    async def _refresh_batch(
        cls,
        connection: AsyncConnection,
        batch_id: int,
        *,
        batch_locked: bool = False,
        source_report_event_key: str | None = None,
        unknown_delta: int | None = None,
        status_delta: tuple[str, str] | None = None,
    ) -> None:
        import app.services.report_repository as _entry

        if not batch_locked:
            await cls._lock_batch(connection, batch_id)
        used_delta = False
        if unknown_delta is not None or status_delta is not None:
            delivered_delta = failed_delta = active_delta = 0
            if status_delta is not None:
                # 旧状态在 chunk → batch → message 锁内读取；只有有效 UPDATE 才记差值。
                previous, current = status_delta
                if current not in {"delivered", "failed", "unknown", "other"}:
                    raise ValueError("report delta must end in a report status")
                delivered_delta = int(current == "delivered") - int(previous == "delivered")
                failed_delta = int(current == "failed") - int(previous == "failed")
                unknown_delta = int(current == "unknown") - int(previous == "unknown")
                active_delta = int(current in {"pending", "sent"}) - int(
                    previous in {"pending", "sent"}
                )
            elif unknown_delta is not None:
                if unknown_delta < 0:
                    raise ValueError("unknown_delta must be non-negative")
                active_delta = -unknown_delta  # timeout 已知只更新 sent → unknown。
            updated = await connection.execute(
                text(
                    """
                    UPDATE sms_batch b SET
                      delivered=b.delivered + :delivered_delta,
                      failed=b.failed + :failed_delta,
                      unknown_cnt=b.unknown_cnt + :delta,
                      active_message_count=b.active_message_count + :active_delta,
                      active_message_count_token=gen_random_uuid(),
                      status=CASE
                        WHEN b.status='completed_unknown' THEN 'completed_unknown'
                        WHEN b.active_message_count + :active_delta=0 THEN 'completed'
                        ELSE b.status
                      END,
                      updated_at=now()
                    WHERE b.id=:batch_id
                      AND b.active_message_count IS NOT NULL
                      AND b.active_message_count_token IS NOT NULL
                    RETURNING b.id
                    """
                ),
                {
                    "batch_id": batch_id,
                    "delta": unknown_delta,
                    "delivered_delta": delivered_delta,
                    "failed_delta": failed_delta,
                    "active_delta": active_delta,
                },
            )
            used_delta = updated.scalar_one_or_none() is not None
        if not used_delta:
            # 新批次和历史批次均惰性初始化。此时消息 UPDATE 已发生，按当前事实
            # 一次重算所有计数，不再叠加本次 delta；可信投影修复也沿用此路径。
            await connection.execute(
                text(
                    """
                    UPDATE sms_batch b SET
                      delivered=s.delivered, failed=s.failed, unknown_cnt=s.unknown_cnt,
                      active_message_count=s.active,
                      active_message_count_token=gen_random_uuid(),
                      status=CASE
                        WHEN b.status='completed_unknown' THEN 'completed_unknown'
                        WHEN s.message_count=0 THEN b.status
                        WHEN s.active=0 THEN 'completed'
                        ELSE b.status
                      END,
                      updated_at=now()
                    FROM (
                      SELECT count(*) message_count,
                        count(*) FILTER (WHERE status='delivered') delivered,
                        count(*) FILTER (WHERE status='failed') failed,
                        count(*) FILTER (WHERE status='unknown') unknown_cnt,
                        count(*) FILTER (WHERE status IN ('pending','sent')) active
                      FROM sms_message WHERE batch_id=:batch_id
                    ) s WHERE b.id=:batch_id
                    """
                ),
                {"batch_id": batch_id},
            )
        await _entry.enqueue_batch_finished(
            connection,
            batch_id,
            source_report_event_key=source_report_event_key,
        )
        status = (
            await connection.execute(
                text("SELECT status FROM sms_batch WHERE id=:batch_id"),
                {"batch_id": batch_id},
            )
        ).scalar_one()
        if str(status) in {"completed", "completed_unknown"}:
            from app.services.send_inflight import request_inflight_release_for_batch

            await request_inflight_release_for_batch(
                connection,
                batch_id=int(batch_id),
                reason=(
                    "batch-completed-unknown"
                    if str(status) == "completed_unknown"
                    else "batch-completed"
                ),
            )

    async def apply_report(
        self,
        raw_id: int,
        report: ProtectedReport,
    ) -> ReportApplyResult | None:
        import app.services.report_repository as _entry

        engine = self._engine()
        async with engine.begin() as connection:
            await self._persist_event(connection, raw_id, report)
            result = await connection.execute(
                text(
                    """
                        SELECT m.id,m.created_at,m.batch_id,
                               c.id chunk_id,
                               COALESCE(c.selected_vendor,'zhihui') selected_vendor,
                               (
                                 SELECT coalesce(array_agg(a.vendor_id), '{}')
                                 FROM sms_vendor_attempt a
                                 WHERE a.chunk_id=c.id
                                   AND a.outcome IN ('submitted','uncertain')
                               ) irreversible_vendors
                        FROM sms_chunk c
                        JOIN sms_message m ON m.chunk_id=c.id AND m.batch_id=c.batch_id
                        WHERE c.custom_id=:match_custom_id
                          AND m.phone_hmac=ANY(CAST(:phone_hmacs AS char(64)[]))
                        ORDER BY m.created_at DESC LIMIT 2
                        """
                ),
                {
                    "match_custom_id": report.match_custom_id,
                    "phone_hmacs": list(report.phone_hmacs),
                },
            )
            matches = list(result.mappings())
            if not matches:
                return None
            if len(matches) > 1:
                LOGGER.warning(
                    "ambiguous report match skipped",
                    extra={"custom_id_len": len(report.match_custom_id)},
                )
                return None
            row = matches[0]
            # 与发送终结保持 chunk → batch → message 的锁顺序。
            # 锁后再读供应商归属，避免锁外快照跨过 failover 转换。
            authority = (
                (
                    await connection.execute(
                        text(
                            """
                            SELECT COALESCE(c.selected_vendor,'zhihui') selected_vendor,
                              (SELECT coalesce(array_agg(a.vendor_id), '{}')
                               FROM sms_vendor_attempt a WHERE a.chunk_id=c.id
                               AND a.outcome IN ('submitted','uncertain')) irreversible_vendors
                            FROM sms_chunk c WHERE c.id=:id AND c.batch_id=:batch_id
                            FOR UPDATE OF c
                            """
                        ),
                        {"id": row["chunk_id"], "batch_id": row["batch_id"]},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if authority is None:
                return None
            raw_vendors = authority.get("irreversible_vendors") or ()
            irreversible = frozenset(str(item) for item in raw_vendors)
            if not report_may_apply(
                report_vendor_id=getattr(report, "vendor_id", "zhihui"),
                selected_vendor=str(authority.get("selected_vendor") or "zhihui"),
                irreversible_vendors=irreversible,
            ):
                return None
            batch_id = int(row["batch_id"])
            await self._lock_batch(connection, batch_id)
            locked_message = await connection.execute(
                text(
                    f"""
                        SELECT id,created_at,batch_id,status,
                          CASE WHEN {TRUSTED_REPORT_EVIDENCE} THEN
                            status IS DISTINCT FROM (
                              SELECT e.message_status FROM report_event e
                              WHERE e.event_key=m.report_event_key
                            )
                          ELSE false END prior_report_state_drift
                        FROM sms_message m
                        WHERE id=:id AND created_at=:created_at AND batch_id=:batch_id
                          AND chunk_id=:chunk_id
                        FOR UPDATE OF m
                        """
                ),
                {
                    "id": row["id"],
                    "created_at": row["created_at"],
                    "batch_id": batch_id,
                    "chunk_id": row["chunk_id"],
                },
            )
            if (locked_row := locked_message.mappings().one_or_none()) is None:
                return None
            row = locked_row
            projection = await connection.execute(
                text(
                    """
                        INSERT INTO report_event_projection(
                          event_key,batch_id,message_id,message_created_at,
                          projection_changed
                        ) VALUES (
                          CAST(:event_key AS char(64)),:batch_id,:message_id,
                          :message_created_at,false
                        )
                        ON CONFLICT(event_key) DO NOTHING
                        RETURNING event_key
                        """
                ),
                {
                    "event_key": report.event_key,
                    "batch_id": batch_id,
                    "message_id": row["id"],
                    "message_created_at": row["created_at"],
                },
            )
            if projection.scalar_one_or_none() is None:
                repaired = await self._repair_report_projection(
                    connection, batch_id, [(int(row["id"]), row["created_at"])]
                )
                return ReportApplyResult(batch_id, changed=bool(repaired))
            updated = await connection.execute(
                text(
                    """
                        UPDATE sms_message m SET status=:status,
                          report_status=:report_status,report_desc=:report_desc,
                          report_time=:report_time,
                          report_event_key=CAST(:event_key AS char(64))
                        WHERE m.id=:id AND m.created_at=:created_at
                          AND (
                            m.report_status IS DISTINCT FROM 1
                            OR CAST(:report_status AS smallint) NOT IN (2, 99)
                          )
                          AND (
                            m.report_time IS NULL
                            OR (
                              CASE
                                WHEN CAST(:report_status AS smallint)=1 THEN 4
                                WHEN CAST(:report_status AS smallint) IN (2,99)
                                  THEN 3
                                WHEN CAST(:report_status AS smallint)=0 THEN 1
                                ELSE 2
                              END
                              >
                              CASE
                                WHEN m.report_status=1 THEN 4
                                WHEN m.report_status IN (2,99) THEN 3
                                WHEN m.report_status=0 THEN 1
                                WHEN m.report_status IS NULL THEN 0
                                ELSE 2
                              END
                            )
                            OR (
                              CASE
                                WHEN CAST(:report_status AS smallint)=1 THEN 4
                                WHEN CAST(:report_status AS smallint) IN (2,99)
                                  THEN 3
                                WHEN CAST(:report_status AS smallint)=0 THEN 1
                                ELSE 2
                              END
                              =
                              CASE
                                WHEN m.report_status=1 THEN 4
                                WHEN m.report_status IN (2,99) THEN 3
                                WHEN m.report_status=0 THEN 1
                                WHEN m.report_status IS NULL THEN 0
                                ELSE 2
                              END
                              AND (
                                CAST(:report_time AS timestamptz)>m.report_time
                                OR (
                                  CAST(:report_time AS timestamptz)=m.report_time
                                  AND (
                                    CASE CAST(:report_status AS smallint)
                                      WHEN 1 THEN 40
                                      WHEN 99 THEN 35
                                      WHEN 2 THEN 30
                                      WHEN 3 THEN 20
                                      WHEN 0 THEN 10
                                      ELSE 15
                                    END
                                    >
                                    CASE m.report_status
                                      WHEN 1 THEN 40
                                      WHEN 99 THEN 35
                                      WHEN 2 THEN 30
                                      WHEN 3 THEN 20
                                      WHEN 0 THEN 10
                                      ELSE 15
                                    END
                                    OR (
                                      CASE CAST(:report_status AS smallint)
                                        WHEN 1 THEN 40
                                        WHEN 99 THEN 35
                                        WHEN 2 THEN 30
                                        WHEN 3 THEN 20
                                        WHEN 0 THEN 10
                                        ELSE 15
                                      END
                                      =
                                      CASE m.report_status
                                        WHEN 1 THEN 40
                                        WHEN 99 THEN 35
                                        WHEN 2 THEN 30
                                        WHEN 3 THEN 20
                                        WHEN 0 THEN 10
                                        ELSE 15
                                      END
                                      AND CAST(:event_key AS char(64))
                                        >COALESCE(m.report_event_key,''::char(64))
                                    )
                                  )
                                )
                              )
                            )
                          )
                        RETURNING m.id
                        """
                ),
                {
                    "status": report.message_status,
                    "report_status": report.report_status,
                    "report_desc": report.report_desc,
                    "report_time": report.report_time,
                    "event_key": report.event_key,
                    "id": row["id"],
                    "created_at": row["created_at"],
                },
            )
            changed = updated.scalar_one_or_none() is not None
            await connection.execute(
                text(
                    """
                        UPDATE report_event_projection
                        SET projection_changed=:changed
                        WHERE event_key=CAST(:event_key AS char(64))
                        """
                ),
                {"event_key": report.event_key, "changed": changed},
            )
            if not changed:
                return ReportApplyResult(batch_id, changed=False)
            # 晚到回执可能落在固定聚合窗口之外：标记消息归属日为脏，
            # 由 aggregate_stats 在近 5 天窗口之外补算（#342）。
            await connection.execute(
                text(
                    """
                        INSERT INTO stat_dirty_date(stat_date)
                        VALUES (
                          CAST(
                            CAST(:created_at AS timestamptz)
                            AT TIME ZONE 'Asia/Shanghai' AS date
                          )
                        )
                        ON CONFLICT(stat_date) DO NOTHING
                        """
                ),
                {"created_at": row["created_at"]},
            )
            await self._refresh_batch(
                connection,
                batch_id,
                batch_locked=True,
                source_report_event_key=report.event_key,
                # 可信旧事实与消息状态漂移时，不能拿损坏的状态计算增量。
                # 仅实际生效的新事件回退到既有全量校正；未生效仍保持原语义。
                status_delta=(
                    None
                    if row["prior_report_state_drift"]
                    else (str(row["status"]), report.message_status)
                ),
            )
            await connection.execute(
                text(
                    """
                        UPDATE sms_chunk c
                        SET late_evidence_at=COALESCE(c.late_evidence_at,now())
                        FROM sms_message m
                        WHERE m.id=:id AND m.created_at=:created_at
                          AND c.id=m.chunk_id AND c.batch_id=m.batch_id
                          AND c.status='unknown_terminal'
                        """
                ),
                {"id": row["id"], "created_at": row["created_at"]},
            )
            if await is_bridged(connection, batch_id):
                return ReportApplyResult(batch_id, changed=True)
            await _entry.enqueue_message_report(
                connection,
                batch_id=batch_id,
                message_id=int(row["id"]),
                created_at=row["created_at"],
                event_key=report.event_key,
                message_status=report.message_status,
                report_desc=report.report_desc,
                report_time=report.report_time,
            )
            return ReportApplyResult(batch_id, changed=True)

    async def _repair_report_projection(
        self,
        connection: AsyncConnection,
        batch_id: int,
        identities: list[tuple[int, datetime]],
    ) -> bool:
        """在既有锁内修复投影，并沿用同一报告事件的回调及容量幂等身份。"""

        import app.services.report_repository as _entry

        repaired = await repair_message_projection_from_report(
            connection, batch_id=batch_id, identities=identities
        )
        if repaired:
            await self._refresh_batch(
                connection,
                batch_id,
                batch_locked=True,
                source_report_event_key=str(repaired[-1]["report_event_key"]),
            )
        if repaired and await is_bridged(connection, batch_id):
            return True
        for row in repaired:
            event_key = str(row["report_event_key"])
            await _entry.enqueue_message_report(
                connection,
                batch_id=batch_id,
                message_id=int(row["id"]),
                created_at=row["created_at"],
                event_key=event_key,
                message_status=str(row["status"]),
                report_desc=str(row["report_desc"]),
                report_time=row["report_time"],
            )
        return bool(repaired)
