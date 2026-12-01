"""安全日报概览聚合、分页列表与按 ID/日期只读查询仓储辅助。"""

from __future__ import annotations

from datetime import date, datetime
from typing import cast

from sqlalchemy import RowMapping, text

from app.core.query_bounds import ensure_page_offset
from app.core.runtime_resources import ManagedAsyncEngine
from app.services.security_daily import (
    SHANGHAI_TZ,
    DeliveryStatus,
    GenerationSource,
    GenerationStatus,
    SecurityDailyConfiguration,
    SecurityDailyOverview,
    SecurityDailyPage,
    SecurityDailyQuery,
    SecurityDailyReportRecord,
    SecurityDailyValidationError,
    SecurityStatus,
    _next_schedule,
    resolve_configuration_state,
    validate_security_daily_payload,
)
from app.services.security_daily.contract import SecurityDailyPayloadData

SENDER_DOMAIN = "reports.neuer.cn"
SENDER_ADDRESS = "security-daily@reports.neuer.cn"


def _record(row: RowMapping, *, include_payload: bool) -> SecurityDailyReportRecord:
    payload: SecurityDailyPayloadData | None = None
    generation_status = cast(GenerationStatus, str(row["generation_status"]))
    if include_payload and row["payload"] is not None:
        try:
            payload = validate_security_daily_payload(row["payload"])
        except (TypeError, SecurityDailyValidationError):
            generation_status = "unavailable"
            payload = None
    return SecurityDailyReportRecord(
        id=int(row["id"]),
        report_date=row["report_date"],
        period_start=row["period_start"].astimezone(SHANGHAI_TZ),
        period_end=row["period_end"].astimezone(SHANGHAI_TZ),
        status=cast(SecurityStatus, str(row["status"])),
        generation_source=cast(GenerationSource, str(row["generation_source"])),
        generation_status=generation_status,
        delivery_status=cast(DeliveryStatus, str(row["delivery_status"])),
        generated_at=row["generated_at"],
        delivered_at=row["delivered_at"],
        recipient_count=int(row["recipient_count"]),
        retry_count=int(row["retry_count"]),
        last_error=str(row["last_error"]) if row["last_error"] is not None else None,
        last_error_at=row["last_error_at"],
        updated_at=row["updated_at"],
        payload=payload,
    )


class _SqlSecurityDailyQueriesMixin:
    """封装安全日报概览卡片、历史列表与单条详情读取。"""

    def _engine(self) -> ManagedAsyncEngine:
        raise NotImplementedError

    async def configuration(self) -> SecurityDailyConfiguration:
        raise NotImplementedError

    async def overview(self, *, now: datetime) -> SecurityDailyOverview:
        configuration = await self.configuration()
        engine = self._engine()
        async with engine.connect() as connection:
            latest_result = await connection.execute(
                text(
                    """
                        SELECT id,report_date,period_start,period_end,status,
                          generation_status,delivery_status,generated_at,delivered_at,
                          recipient_count,retry_count,last_error,last_error_at,updated_at,
                          NULL::jsonb AS payload
                        FROM security_daily_report
                        ORDER BY report_date DESC,id DESC LIMIT 1
                        """
                )
            )
            latest = latest_result.mappings().one_or_none()
            generated_result = await connection.execute(
                text(
                    "SELECT max(generated_at) FROM security_daily_report "
                    "WHERE generation_status='ready'"
                )
            )
            delivered_result = await connection.execute(
                text(
                    "SELECT max(delivered_at) FROM security_daily_report "
                    "WHERE delivery_status='sent'"
                )
            )
        enabled = configuration.enabled
        resend_configured = bool(configuration.api_key)
        recipient_count = len(configuration.recipients)
        return SecurityDailyOverview(
            enabled=enabled,
            configuration_state=resolve_configuration_state(
                enabled=enabled,
                resend_configured=resend_configured,
                recipient_count=recipient_count,
            ),
            schedule_time="08:00",
            timezone="Asia/Shanghai",
            period_description="汇总前一自然日（北京时间）",
            last_generated_at=generated_result.scalar_one_or_none(),
            last_delivered_at=delivered_result.scalar_one_or_none(),
            next_scheduled_at=_next_schedule(now) if enabled else None,
            latest_failure=(
                str(latest["last_error"])
                if latest is not None and latest["last_error"] is not None
                else None
            ),
            delivery_status=(
                cast(DeliveryStatus, str(latest["delivery_status"])) if latest is not None else None
            ),
            recipient_count=recipient_count,
            resend_configured=resend_configured,
            sender_domain=SENDER_DOMAIN,
            sender_address=SENDER_ADDRESS,
            beat_restart_required=True,
        )

    async def list_reports(self, query: SecurityDailyQuery) -> SecurityDailyPage:
        ensure_page_offset(query.page, query.page_size)
        predicates: list[str] = []
        params: dict[str, object] = {
            "limit": query.page_size,
            "offset": (query.page - 1) * query.page_size,
        }
        if query.report_date_from is not None:
            predicates.append("report_date>=:date_from")
            params["date_from"] = query.report_date_from
        if query.report_date_to is not None:
            predicates.append("report_date<=:date_to")
            params["date_to"] = query.report_date_to
        if query.status is not None:
            predicates.append("status=:status")
            params["status"] = query.status
        if query.generation_status is not None:
            predicates.append("generation_status=:generation_status")
            params["generation_status"] = query.generation_status
        if query.delivery_status is not None:
            predicates.append("delivery_status=:delivery_status")
            params["delivery_status"] = query.delivery_status
        where = " AND ".join(predicates) or "TRUE"
        columns = (
            "id,report_date,period_start,period_end,status,generation_status,"
            "generation_source,delivery_status,generated_at,delivered_at,recipient_count,"
            "retry_count,last_error,last_error_at,updated_at,NULL::jsonb AS payload"
        )
        engine = self._engine()
        async with engine.connect() as connection:
            count_result = await connection.execute(
                text(f"SELECT count(*) FROM security_daily_report WHERE {where}"),
                params,
            )
            result = await connection.execute(
                text(
                    f"SELECT {columns} FROM security_daily_report WHERE {where} "
                    "ORDER BY report_date DESC,id DESC LIMIT :limit OFFSET :offset"
                ),
                params,
            )
            items = tuple(_record(row, include_payload=False) for row in result.mappings())
            return SecurityDailyPage(
                items,
                int(count_result.scalar_one()),
                query.page,
                query.page_size,
            )

    async def get_report(self, report_id: int) -> SecurityDailyReportRecord | None:
        """按记录 id 读取单条日报（含 payload）。"""

        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    """
                        SELECT id,report_date,period_start,period_end,status,
                          generation_status,generation_source,delivery_status,generated_at,
                          delivered_at,recipient_count,retry_count,last_error,last_error_at,
                          updated_at,payload
                        FROM security_daily_report WHERE id=:report_id
                        """
                ),
                {"report_id": report_id},
            )
            row = result.mappings().one_or_none()
            return _record(row, include_payload=True) if row is not None else None

    async def get_latest_report(
        self,
        report_date: date,
        *,
        generation_source: GenerationSource | None = None,
    ) -> SecurityDailyReportRecord | None:
        """按日期读取最新一条日报（可选限定生成来源）。"""

        predicates = "report_date=:report_date"
        params: dict[str, object] = {"report_date": report_date}
        if generation_source is not None:
            predicates += " AND generation_source=:generation_source"
            params["generation_source"] = generation_source
        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    f"""
                        SELECT id,report_date,period_start,period_end,status,
                          generation_status,generation_source,delivery_status,generated_at,
                          delivered_at,recipient_count,retry_count,last_error,last_error_at,
                          updated_at,payload
                        FROM security_daily_report
                        WHERE {predicates}
                        ORDER BY id DESC LIMIT 1
                        """
                ),
                params,
            )
            row = result.mappings().one_or_none()
            return _record(row, include_payload=True) if row is not None else None

    async def exists_sent_delivery(self, report_date: date) -> bool:
        """当天是否已有任意一条记录投递成功（自动与手动共用）。"""

        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    "SELECT 1 FROM security_daily_report "
                    "WHERE report_date=:report_date AND delivery_status='sent' LIMIT 1"
                ),
                {"report_date": report_date},
            )
            return result.scalar_one_or_none() is not None
