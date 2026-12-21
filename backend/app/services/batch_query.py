"""批次与消息明细的最小权限查询服务。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import RowMapping, text

from app.core.query_bounds import ensure_bigint_id, ensure_page_offset
from app.core.sql_repository import SqlRepositoryBase
from app.notify.source import native_only
from app.services.content_protection import decrypt_batch_display_content
from app.services.crypto import CryptoService
from app.services.message_display import (
    MESSAGE_DISPLAY_STATUS_SQL,
    display_count,
    display_status_predicate,
    ensure_display_status,
)
from app.services.resend_eligibility import read_coverage
from app.settings import Settings


class BatchNotFound(LookupError):
    """批次不存在或不在调用方数据权限内。"""


@dataclass(frozen=True, slots=True)
class BatchAccessScope:
    """API Key 限定应用；Web 用户限定部门，管理员可查看全部。"""

    app_id: int | None = None
    dept: str | None = None
    all_departments: bool = False

    def sql(self) -> tuple[str, dict[str, object]]:
        if self.app_id is not None:
            return "b.app_id=:scope_app_id", {"scope_app_id": self.app_id}
        if self.dept is not None:
            return "b.dept=:scope_dept", {"scope_dept": self.dept}
        if self.all_departments:
            return "TRUE", {}
        raise ValueError("batch query scope must be constrained")


def _escape_like(value: str) -> str:
    """转义 LIKE 通配符（PostgreSQL 默认反斜杠转义）。"""

    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class BatchQueryService(SqlRepositoryBase):
    """查询永不选择手机号密文/HMAC，响应只能使用 phone_mask。"""

    def __init__(
        self,
        settings: Settings | None = None,
        crypto: CryptoService | None = None,
    ) -> None:
        super().__init__(settings)
        self.crypto = crypto

    def _batch(self, row: RowMapping) -> dict[str, object]:
        values = dict(row)
        values.pop("_facets", None)
        batch_no = str(values["batch_no"])
        values["content"] = decrypt_batch_display_content(
            self.crypto,
            values.pop("display_content_enc"),
            batch_no,
        )
        return values

    @staticmethod
    def _message_status_counts_join() -> str:
        """按批次一次聚合未持久化在 sms_batch 上的消息状态计数。"""

        return f"""
            LEFT JOIN LATERAL (
              SELECT
                {display_count("pending")},
                {display_count("sent")},
                {display_count("other")},
                {display_count("cancelled")},
                {display_count("rejected")},
                {display_count("expired")},
                {display_count("needs_review")}
              FROM sms_message m WHERE m.batch_id=b.id
            ) message_counts ON TRUE
        """

    async def list_batches(
        self,
        *,
        scope: BatchAccessScope,
        category: str | None,
        statuses: Sequence[str] | None,
        channel: str | None,
        app_id: int | None,
        is_test: bool | None,
        batch_no: str | None,
        start: datetime | None,
        end: datetime | None,
        page: int,
        size: int,
    ) -> dict[str, object]:
        """按权限与运营筛选分页；只返回批次级无手机号字段。

        status_counts 为分面计数：与列表同过滤但不含状态条件，
        供前端状态分组 chips 在任意状态筛选下都显示完整分布。
        """

        ensure_page_offset(page, size)
        ensure_bigint_id(app_id)
        for moment in (start, end):
            if moment is not None and (moment.tzinfo is None or moment.utcoffset() is None):
                raise ValueError("query time must include timezone")
        if start is not None and end is not None and start > end:
            raise ValueError("start must not be later than end")
        predicate, scope_params = scope.sql()
        base_clauses = [predicate]
        base_params: dict[str, object] = {**scope_params}
        filters: tuple[tuple[str, object | None, str], ...] = (
            ("category", category, "b.category=:category"),
            ("channel", channel, "b.channel=:channel"),
            ("app_id", app_id, "b.app_id=:app_id"),
            ("is_test", is_test, "b.is_test=:is_test"),
            ("start", start, "b.created_at>=:start"),
            ("end", end, "b.created_at<=:end"),
        )
        for name, value, clause in filters:
            if value is not None:
                base_clauses.append(clause)
                base_params[name] = value
        if batch_no is not None and batch_no.strip():
            base_clauses.append("trim(b.batch_no) ILIKE :batch_no")
            base_params["batch_no"] = f"%{_escape_like(batch_no.strip())}%"
        clauses = list(base_clauses)
        params: dict[str, object] = {
            "limit": size,
            "offset": (page - 1) * size,
            **base_params,
        }
        if statuses:
            clauses.append("b.status=ANY(:statuses)")
            params["statuses"] = list(statuses)
        where = "\n AND ".join(clauses)
        base_where = "\n AND ".join(base_clauses)
        engine = self._engine()
        async with engine.connect() as connection:
            exclusion = await native_only(connection)
            where += exclusion
            base_where += exclusion
            counts_sql = (
                "SELECT b.status AS status,count(*) AS n"
                " FROM sms_batch b WHERE " + base_where + " GROUP BY b.status"
            )
            # 0003 沿用原 SQL。0004 已用一次查询核验迁移头，分面与当前页共享
            # 下一个快照。无匹配或越过末页时，单行分面仍能返回授权范围内的总数。
            facets_cte = facets_select = ""
            page_source = "batch_page b"
            status_counts: dict[str, int] = {}
            if exclusion:
                facets_cte = (
                    "facets AS MATERIALIZED (SELECT jsonb_object_agg(s.status, s.n)"
                    f" AS counts FROM ({counts_sql}) s),"
                )
                facets_select = "facets.counts AS _facets,"
                page_source = "facets LEFT JOIN batch_page b ON TRUE"
            else:
                counts = await connection.execute(text(counts_sql), base_params)
                status_counts = {str(row["status"]): int(row["n"]) for row in counts.mappings()}
            rows_result = await connection.execute(
                text(
                    f"""
                        WITH {facets_cte} batch_page AS MATERIALIZED (
                          SELECT b.id,b.batch_no,b.category,b.channel,b.app_id,b.creator,
                            b.dept,b.display_content_enc,b.status,b.deferred_reason,b.resend_of,
                            b.is_test,b.segments,b.quota_cost,b.total,b.removed_freq,
                            b.delivered,b.failed,b.unknown_cnt,b.scheduled_at,b.created_at
                          FROM sms_batch b WHERE {where}
                          ORDER BY b.created_at DESC,b.id DESC LIMIT :limit OFFSET :offset
                        )
                        SELECT {facets_select} trim(b.batch_no) AS batch_no,b.category,b.channel,
                          a.name AS app_name,b.creator,b.dept,b.display_content_enc,b.status,
                          b.deferred_reason,trim(original.batch_no) AS resend_of,
                          b.is_test,b.segments,b.quota_cost,b.total,
                          b.removed_freq AS removed_freq_limit,b.delivered,b.failed,
                          b.unknown_cnt AS unknown,message_counts.pending,
                          message_counts.sent,message_counts.other,
                          message_counts.cancelled,message_counts.rejected,
                          message_counts.expired,message_counts.needs_review,
                          b.scheduled_at,b.created_at
                        FROM {page_source} LEFT JOIN app a ON a.id=b.app_id
                        LEFT JOIN sms_batch original ON original.id=b.resend_of
                        {self._message_status_counts_join()}
                        ORDER BY b.created_at DESC,b.id DESC
                        """
                ),
                params,
            )
            rows = rows_result.mappings().all()
            if exclusion:
                status_counts = rows[0]["_facets"] or {}
            selected_statuses = set(statuses) if statuses else set(status_counts)
            total = sum(status_counts.get(status, 0) for status in selected_statuses)
            return {
                "total": total,
                "status_counts": status_counts,
                "items": [self._batch(row) for row in rows if row["batch_no"] is not None],
            }

    async def get_batch(
        self,
        batch_no: str,
        scope: BatchAccessScope,
    ) -> dict[str, object]:
        predicate, scope_params = scope.sql()
        engine = self._engine()
        async with engine.connect() as connection:
            predicate += await native_only(connection)
            result = await connection.execute(
                text(
                    f"""
                        SELECT trim(b.batch_no) AS batch_no,b.category,b.channel,
                          a.name AS app_name,b.creator,b.dept,b.display_content_enc,b.status,
                          b.deferred_reason,trim(original.batch_no) AS resend_of,
                          b.is_test,b.segments,b.quota_cost,b.total,
                          b.removed_freq AS removed_freq_limit,b.delivered,b.failed,
                          b.unknown_cnt AS unknown,message_counts.pending,
                          message_counts.sent,message_counts.other,
                          message_counts.cancelled,message_counts.rejected,
                          message_counts.expired,message_counts.needs_review,
                          b.scheduled_at,b.created_at,
                          (
                            SELECT count(*) FROM sms_dispatch_exclusion exclusion
                            WHERE exclusion.batch_id=b.id
                          ) AS excluded_before_send
                        FROM sms_batch b
                        LEFT JOIN app a ON a.id=b.app_id
                        LEFT JOIN sms_batch original ON original.id=b.resend_of
                        {self._message_status_counts_join()}
                        WHERE b.batch_no=:batch_no AND {predicate}
                        """
                ),
                {"batch_no": batch_no, **scope_params},
            )
            row = result.mappings().first()
            if row is None:
                raise BatchNotFound
            item = self._batch(row)
            coverage = await read_coverage(connection, batch_no, predicate, scope_params)
            if coverage is not None:
                item.update(coverage.as_dict())
            return item

    async def list_details(
        self,
        batch_no: str,
        scope: BatchAccessScope,
        *,
        status: str | None,
        display_status: str | None = None,
        page: int,
        size: int,
    ) -> dict[str, object]:
        ensure_page_offset(page, size)
        predicate, scope_params = scope.sql()
        status_predicate = "" if status is None else "AND m.status=:status"
        display_predicate = "" if display_status is None else f"AND {display_status_predicate()}"
        params: dict[str, object] = {
            "batch_no": batch_no,
            "offset": (page - 1) * size,
            "size": size,
            **scope_params,
        }
        if status is not None:
            params["status"] = status
        if display_status is not None:
            ensure_display_status(display_status)
            params["display_status"] = display_status
        source = f"""
            FROM sms_message m
            JOIN sms_batch b ON b.id=m.batch_id
            LEFT JOIN sms_chunk c ON c.id=m.chunk_id AND c.batch_id=m.batch_id
            WHERE b.batch_no=:batch_no AND {predicate} {status_predicate} {display_predicate}
        """
        engine = self._engine()
        async with engine.connect() as connection:
            source += await native_only(connection)
            count = await connection.scalar(text(f"SELECT count(*) {source}"), params)
            result = await connection.execute(
                text(
                    f"""
                        SELECT m.id,m.phone_mask AS phone,m.status,b.status AS batch_status,
                          ({MESSAGE_DISPLAY_STATUS_SQL}) AS display_status,
                          c.vendor_task_id,m.report_desc,m.report_time,
                          (
                            SELECT exclusion.reason FROM sms_dispatch_exclusion exclusion
                            WHERE exclusion.message_id=m.id
                              AND exclusion.message_created_at=m.created_at
                            LIMIT 1
                          ) AS exclusion_reason
                        {source}
                        ORDER BY m.id
                        OFFSET :offset LIMIT :size
                        """
                ),
                params,
            )
            return {
                "total": int(count or 0),
                "items": [dict(row) for row in result.mappings()],
            }
