"""stat_daily 日/周/月有界概览与服务端分页查询。"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.sql_repository import SqlRepositoryBase
from app.services.reporting import (
    ReportFilterNotReady,
    ReportingData,
    ReportingDimSummary,
    ReportingQuery,
    ReportingTotals,
    ReportingTrend,
    ReportingTrendSeries,
)
from app.services.stats import STAT_TEST_SCOPE_VERSION, success_rate, success_rate_sql

BUCKET_SQL = {
    "day": "s.stat_date",
    "week": "date_trunc('week', s.stat_date)::date",
    "month": "date_trunc('month', s.stat_date)::date",
}
COUNTS = ("total", "total_segments", "delivered", "failed", "unknown_cnt")
# 先在至多 366 个上海自然日内找缺口。全部有标记时，无需读取任何消息明细。
# 只有历史起点之前的日期可忽略，已有快照或更早消息的空日也必须完成补算。
READINESS_SQL = text(
    """
    WITH missing AS MATERIALIZED (
      SELECT days.day::date AS stat_date
      FROM generate_series(
        CAST(:start AS date)::timestamp,
        LEAST(
          CAST(:end AS date), (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai')::date
        )::timestamp,
        interval '1 day'
      ) AS days(day)
      WHERE NOT EXISTS (
        SELECT 1 FROM stat_scope_day marker
        WHERE marker.stat_date=days.day::date
          AND marker.aggregation_version>=:scope_version
      )
    )
    SELECT stat_date FROM missing
    WHERE stat_date >= (SELECT min(stat_date) FROM stat_daily)
       OR stat_date >= (
         SELECT (min(created_at) AT TIME ZONE 'Asia/Shanghai')::date FROM sms_message
         WHERE created_at < ((CAST(:end AS date) + 1)::timestamp AT TIME ZONE 'Asia/Shanghai')
       )
    ORDER BY stat_date
    LIMIT 1
    """
)


def _base_sql(query: ReportingQuery) -> str:
    """仅从固定白名单选择 SQL 片段，所有用户值保持绑定参数。"""
    bucket = BUCKET_SQL[query.granularity]
    if query.group_by == "app":
        label = "a.name"
        join = "JOIN app a ON CAST(a.id AS text)=s.dim_value"
        scope = "(CAST(:scope_dept AS varchar(128)) IS NULL OR a.dept=:scope_dept)"
    else:
        label = "s.dim_value"
        join = ""
        scope = "(CAST(:scope_dept AS varchar(128)) IS NULL OR s.dim_value=:scope_dept)"
    # 日期、维度、类别与测试层由 stat_daily 主键唯一约束；日粒度不重复聚合。
    daily = query.granularity == "day"
    counts = ",".join(
        f"s.{name}::bigint {name}" if daily else f"sum(s.{name})::bigint {name}"
        for name in COUNTS
    )
    group = "" if daily else f"GROUP BY {bucket},s.dim_value,{label}"
    return f"""
        SELECT {bucket} period_start,s.dim_value,{label} dim_label,
          {counts}
        FROM stat_daily s {join}
        WHERE s.dim_type=:dim_type AND s.category=:category
          AND s.test_scope=:test_scope
          AND s.stat_date BETWEEN :start AND :end AND {scope}
        {group}
    """


def _missing_date(value: object) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raise TypeError("missing stat date must be a date")


class SqlReportingRepository(SqlRepositoryBase):
    """一个只读一致快照内返回至多六个维度、六条紧凑趋势和一页明细。"""

    async def _ensure_filtered_scope_ready(
        self, connection: AsyncConnection, query: ReportingQuery
    ) -> None:
        """测试或普通筛选遇到未标记日期时失败，禁止把缺层当成 0。"""

        if query.test_scope == "all":
            return
        missing = (
            await connection.execute(
                READINESS_SQL,
                {
                    "start": query.start,
                    "end": query.end,
                    "scope_version": STAT_TEST_SCOPE_VERSION,
                },
            )
        ).mappings().first()
        if missing is None:
            return
        raise ReportFilterNotReady(query.start, query.end, _missing_date(missing["stat_date"]))

    async def query(self, query: ReportingQuery) -> ReportingData:
        base = _base_sql(query)
        metric = {"total": "total", "total_segments": "total_segments"}[query.metric]
        direction = {"asc": "ASC", "desc": "DESC"}[query.order]
        sort = {
            "period_start": "period_start",
            "total": "total",
            "total_segments": "total_segments",
            "success_rate": success_rate_sql("delivered", "failed"),
        }[query.sort]
        sums = ",".join(f"sum({name})::bigint {name}" for name in COUNTS)
        ordering = ", ".join(
            f"{column} {direction}" for column in (sort, "dim_label", "dim_value", "period_start")
        )
        # 三部分共享一次筛选和聚合。全区间排行决定各期的前五与“其他”，
        # 只在已截取的一页上生成序号，避免对全部明细执行窗口排序。
        statement = text(f"""
            WITH base AS MATERIALIZED ({base}), dimensions AS (
              SELECT dim_value,dim_label,{sums},count(*) detail_count
              FROM base GROUP BY dim_value,dim_label
            ), ranked AS MATERIALIZED (
              SELECT *,row_number() OVER (
                ORDER BY {metric} DESC,dim_label,dim_value
              ) rank FROM dimensions
            ), overview AS (
              SELECT CASE WHEN rank<=5 THEN dim_value ELSE '' END dim_value,
                CASE WHEN rank<=5 THEN dim_label ELSE '其他' END dim_label,
                rank>5 is_other,{sums},sum(detail_count)::bigint detail_count,
                count(*)::bigint dimension_count,min(rank) rank
              FROM ranked GROUP BY 1,2,3
            ), trend AS (
              SELECT b.period_start,COALESCE(t.dim_value,'') dim_value,
                t.dim_value IS NULL is_other,
                sum(b.total)::bigint total,sum(b.total_segments)::bigint total_segments
              FROM base b LEFT JOIN (SELECT dim_value FROM ranked WHERE rank<=5) t
                ON t.dim_value=b.dim_value
              GROUP BY 1,2,3
            ), page AS (
              SELECT * FROM base ORDER BY {ordering} LIMIT :size OFFSET :offset
            )
            SELECT 'overview' section,rank ordinal,NULL::date period_start,
              dim_value,dim_label,is_other,total,total_segments,delivered,failed,unknown_cnt,
              detail_count,dimension_count
            FROM overview
            UNION ALL
            SELECT 'trend',NULL,period_start,dim_value,NULL,is_other,
              total,total_segments,NULL,NULL,NULL,NULL,NULL
            FROM trend
            UNION ALL
            SELECT 'page',row_number() OVER (ORDER BY {ordering}),period_start,
              dim_value,dim_label,false,total,total_segments,delivered,failed,unknown_cnt,NULL,NULL
            FROM page
            ORDER BY section,ordinal
        """)
        params: dict[str, object] = {
            "start": query.start,
            "end": query.end,
            "category": query.category,
            "scope_dept": query.scope_dept,
            "dim_type": query.group_by,
            "test_scope": query.test_scope,
            "size": query.size,
            "offset": (query.page - 1) * query.size,
        }
        engine = self._engine()
        async with engine.connect() as connection:
            connection = await connection.execution_options(isolation_level="REPEATABLE READ")
            async with connection.begin():
                await self._ensure_filtered_scope_ready(connection, query)
                result = (await connection.execute(statement, params)).mappings().all()
        dimensions = [row for row in result if row["section"] == "overview"]
        trend_rows = [row for row in result if row["section"] == "trend"]
        rows = [row for row in result if row["section"] == "page"]
        periods = tuple(sorted({row["period_start"] for row in trend_rows}))
        trend_values = {
            (row["period_start"], str(row["dim_value"]), bool(row["is_other"])): (
                int(row["total"]),
                int(row["total_segments"]),
            )
            for row in trend_rows
        }
        dim_summary = tuple(
            ReportingDimSummary(
                str(row["dim_value"]),
                str(row["dim_label"]),
                int(row["total"]),
                int(row["total_segments"]),
                int(row["delivered"]),
                int(row["failed"]),
                int(row["unknown_cnt"]),
                success_rate(int(row["delivered"]), int(row["failed"])),
                bool(row["is_other"]),
            )
            for row in dimensions
        )
        return ReportingData(
            dim_summary,
            ReportingTrend(
                periods,
                tuple(
                    ReportingTrendSeries(
                        dim.dim_value,
                        dim.dim_label,
                        tuple(
                            trend_values.get((period, dim.dim_value, dim.is_other), (0, 0))[0]
                            for period in periods
                        ),
                        tuple(
                            trend_values.get((period, dim.dim_value, dim.is_other), (0, 0))[1]
                            for period in periods
                        ),
                        dim.is_other,
                    )
                    for dim in dim_summary
                ),
            ),
            tuple(
                ReportingTotals(
                    row["period_start"],
                    str(row["dim_value"]),
                    str(row["dim_label"]),
                    int(row["total"]),
                    int(row["total_segments"]),
                    int(row["delivered"]),
                    int(row["failed"]),
                    int(row["unknown_cnt"]),
                )
                for row in rows
            ),
            sum(int(row["detail_count"]) for row in dimensions),
            sum(int(row["dimension_count"]) for row in dimensions),
        )
