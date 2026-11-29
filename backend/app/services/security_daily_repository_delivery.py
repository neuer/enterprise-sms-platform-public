"""安全日报投递请求登记、待确认查询与独立 mailer 结果回写仓储辅助。"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text

from app.core.audit import audit_uuid_ref
from app.core.auth.accounts import SecurityPrincipal
from app.core.runtime_resources import ManagedAsyncEngine
from app.services.security_daily import (
    SHANGHAI_TZ,
    DeliveryAction,
    DeliveryRequestState,
    SecurityDailyConfigurationError,
    SecurityDailyControlResult,
    SecurityDailyDeliveryRequest,
    SecurityDailyReportRecord,
    SecurityDailyStateConflict,
)
from app.services.security_daily_delivery_lookup import (
    fetch_delivery_request,
    fetch_latest_delivery_request,
)

_DELIVERY_LOCK_ID = 83174621
_SUPERSEDED_REQUEST_ERROR = "安全日报邮件配置已更新，旧投递请求已失效"


class _SqlSecurityDailyDeliveryMixin:
    """封装安全日报邮件投递请求及独立投递器回执的状态转换。"""

    def _engine(self) -> ManagedAsyncEngine:
        raise NotImplementedError

    async def latest_delivery_request(self, report_id: int) -> SecurityDailyDeliveryRequest | None:
        return await fetch_latest_delivery_request(self._engine, report_id)

    async def get_delivery_request(self, request_id: UUID) -> SecurityDailyDeliveryRequest | None:
        """按 request_id 读取原投递请求，人工报告和自动报告共用这一入口。"""

        return await fetch_delivery_request(self._engine, request_id)

    async def request_delivery(
        self,
        report: SecurityDailyReportRecord,
        action: DeliveryAction,
        *,
        principal: SecurityPrincipal | None = None,
        ip: str | None = None,
        system: bool = False,
        control_evidence: str = "missing",
        recipient_set_digest: str = "",
        expected_config_version: int | None = None,
    ) -> SecurityDailyDeliveryRequest:
        import app.services.security_daily_repository as _entry

        request_id = _entry.uuid4()
        if system:
            actor = "security-report-scheduler"
            actor_kind = "system"
            role = "system"
            actor_account_id = None
            actor_identity_id = None
            audit_ip = None
            requested_by = "system"
        else:
            if principal is None or ip is None:
                raise SecurityDailyStateConflict("人工投递缺少操作主体")
            actor = principal.login_name
            actor_kind = "human"
            role = "admin"
            actor_account_id = principal.account_id
            actor_identity_id = principal.identity_id
            audit_ip = ip
            requested_by = principal.login_name
        engine = self._engine()
        async with engine.begin() as connection:
            await connection.execute(text(f"SELECT pg_advisory_xact_lock({_DELIVERY_LOCK_ID})"))
            version_result = await connection.execute(
                text("SELECT value FROM sys_config WHERE key='security_daily_config_version'")
            )
            version_raw = version_result.scalar_one_or_none()
            config_version = int(version_raw) if version_raw is not None else 1
            if config_version < 1:
                raise SecurityDailyConfigurationError("安全日报配置版本无效")
            if expected_config_version is not None and config_version != expected_config_version:
                raise SecurityDailyStateConflict("安全日报发信配置版本已变化")
            locked_result = await connection.execute(
                text(
                    "SELECT delivery_status,retry_count,"
                    "COALESCE(delivery_generation,1) AS delivery_generation "
                    "FROM security_daily_report WHERE id=:id FOR UPDATE"
                ),
                {"id": report.id},
            )
            locked = locked_result.mappings().one_or_none()
            if locked is None:
                raise SecurityDailyStateConflict("日报已不存在")
            delivery_status = str(locked["delivery_status"])
            retry_count = int(locked["retry_count"])
            report_generation = int(locked["delivery_generation"])
            superseded_pending = False
            delivery_id = str(report.id)
            next_generation = report_generation
            if action == "send" and delivery_status in {
                "pending",
                "sending",
                "sent",
                "unknown",
            }:
                existing = await connection.execute(
                    text(
                        "SELECT request_id,requested_at,state,config_version,"
                        "COALESCE(delivery_generation,1) AS delivery_generation,"
                        "COALESCE(recipient_set_digest,'') AS recipient_set_digest "
                        "FROM security_daily_delivery_request "
                        "WHERE report_id=:report_id ORDER BY requested_at DESC LIMIT 1"
                    ),
                    {"report_id": report.id},
                )
                row = existing.mappings().one_or_none()
                if row is not None:
                    existing_state = cast(DeliveryRequestState, str(row["state"]))
                    existing_version = int(row["config_version"])
                    existing_generation = int(row["delivery_generation"])
                    unpublished = control_evidence == "missing"
                    if (
                        delivery_status != "sent"
                        and existing_state == "pending"
                        and existing_version != config_version
                        and unpublished
                    ):
                        await connection.execute(
                            text(
                                """
                                    UPDATE security_daily_delivery_request
                                    SET state='failed',completed_at=now(),error=:error
                                    WHERE request_id=:request_id AND state='pending'
                                    """
                            ),
                            {
                                "request_id": row["request_id"],
                                "error": _SUPERSEDED_REQUEST_ERROR,
                            },
                        )
                        superseded_pending = True
                        next_generation = existing_generation + 1
                    elif (
                        delivery_status == "sent"
                        and existing_version != config_version
                        and existing_state == "sent"
                    ):
                        next_generation = existing_generation + 1
                    elif control_evidence in {"published", "claimed", "result", "unknown"}:
                        return SecurityDailyDeliveryRequest(
                            request_id=UUID(str(row["request_id"])),
                            report_date=report.report_date,
                            action="send",
                            state=existing_state,
                            requested_at=row["requested_at"],
                            idempotent=True,
                            config_version=existing_version,
                            delivery_id=delivery_id,
                            delivery_generation=existing_generation,
                            recipient_set_digest=str(row["recipient_set_digest"]),
                        )
                    else:
                        if existing_state == "pending" and delivery_status != "sent":
                            # 对丢失控制文件的同版本续投做退避，避免每分钟重复落盘。
                            await connection.execute(
                                text(
                                    "UPDATE security_daily_report SET updated_at=now() WHERE id=:id"
                                ),
                                {"id": report.id},
                            )
                        return SecurityDailyDeliveryRequest(
                            request_id=UUID(str(row["request_id"])),
                            report_date=report.report_date,
                            action="send",
                            state=existing_state,
                            requested_at=row["requested_at"],
                            idempotent=True,
                            config_version=existing_version,
                            delivery_id=delivery_id,
                            delivery_generation=existing_generation,
                            recipient_set_digest=str(row["recipient_set_digest"]),
                        )
                create_new_generation = superseded_pending or next_generation > report_generation
                if not create_new_generation:
                    return SecurityDailyDeliveryRequest(
                        request_id=request_id,
                        report_date=report.report_date,
                        action=action,
                        state="sent" if delivery_status == "sent" else "pending",
                        requested_at=datetime.now(SHANGHAI_TZ),
                        idempotent=True,
                        config_version=config_version,
                        delivery_id=delivery_id,
                        delivery_generation=report_generation,
                        recipient_set_digest=recipient_set_digest,
                    )
            if action == "retry" and delivery_status != "failed":
                raise SecurityDailyStateConflict("只有投递失败的日报允许重试")
            next_retry = retry_count + (
                1
                if action == "retry" or delivery_status == "failed" or superseded_pending
                else 0
            )
            # 每次投递请求使用独立 request_id，避免同一报告/快照重复生成时
            # 复用同一 dedup_key（唯一约束冲突会让“立即生成”变成 500）。
            dedup_key = f"security-daily:{action}:{report.report_date}:{next_retry}:{request_id}"
            await connection.execute(
                text(
                    """
                        INSERT INTO security_daily_delivery_request(
                          request_id,report_id,report_date,action,state,dedup_key,
                          requested_by,config_version,delivery_generation,
                          recipient_set_digest
                        ) VALUES(
                          :request_id,:report_id,:report_date,:action,'pending',
                          :dedup_key,:actor,:config_version,:delivery_generation,
                          :recipient_set_digest
                        )
                        """
                ),
                {
                    "request_id": request_id,
                    "report_id": report.id,
                    "report_date": report.report_date,
                    "action": action,
                    "dedup_key": dedup_key,
                    "actor": requested_by,
                    "config_version": config_version,
                    "delivery_generation": next_generation,
                    "recipient_set_digest": recipient_set_digest,
                },
            )
            await connection.execute(
                text(
                    """
                        UPDATE security_daily_report
                        SET delivery_status='pending',retry_count=:retry_count,
                            delivery_generation=:delivery_generation,
                            last_error = CASE
                              WHEN last_error LIKE '安全日报发信配置不完整%'
                              THEN NULL ELSE last_error END,
                            last_error_at = CASE
                              WHEN last_error LIKE '安全日报发信配置不完整%'
                              THEN NULL ELSE last_error_at END,
                            updated_at=now()
                        WHERE id=:id
                        """
                ),
                {
                    "id": report.id,
                    "retry_count": next_retry,
                    "delivery_generation": next_generation,
                },
            )
            if system:
                await _entry.bind_connection_system_audit(
                    connection,
                    actor_name=actor,
                    action=f"security_daily_{action}",
                )
            await connection.execute(
                text(
                    """
                        INSERT INTO audit_log(
                          actor,actor_subject_kind,actor_account_id,actor_identity_id,
                          role,ip,action,object_type,object_id,after_val
                        ) VALUES(
                          :actor,:actor_kind,:actor_account_id,:actor_identity_id,
                          :role,CAST(:ip AS inet),:action,'security_daily_report',
                          :object_id,CAST(:after AS jsonb)
                        )
                        """
                ),
                {
                    "actor": actor,
                    "actor_kind": actor_kind,
                    "actor_account_id": actor_account_id,
                    "actor_identity_id": actor_identity_id,
                    "role": role,
                    "ip": audit_ip,
                    "action": f"security_daily_{action}",
                    "object_id": report.report_date.isoformat(),
                    "after": json.dumps(
                        {
                            "delivery_ref": audit_uuid_ref(request_id),
                            "status": "requested",
                            "config_version": config_version,
                            "delivery_generation": next_generation,
                        },
                        ensure_ascii=False,
                    ),
                },
            )
            return SecurityDailyDeliveryRequest(
                request_id=request_id,
                report_date=report.report_date,
                action=action,
                state="pending",
                requested_at=datetime.now(SHANGHAI_TZ),
                idempotent=False,
                config_version=config_version,
                delivery_id=delivery_id,
                delivery_generation=next_generation,
                recipient_set_digest=recipient_set_digest,
            )

    async def pending_delivery_requests(self) -> tuple[tuple[UUID, date], ...]:
        """返回待由独立 mailer 结果文件确认的有限请求集合。"""

        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    """
                        SELECT request_id,report_date
                        FROM security_daily_delivery_request
                        WHERE state IN ('pending','unknown')
                           OR (state='failed' AND error LIKE '独立投递器不可用%')
                        ORDER BY report_date DESC, requested_at DESC
                        LIMIT 100
                        """
                )
            )
            return tuple(
                (UUID(str(row["request_id"])), row["report_date"]) for row in result.mappings()
            )

    async def apply_control_result(self, result: SecurityDailyControlResult) -> None:
        """以请求锁为边界单调回写 mailer 的 sent/failed 结果并追加系统审计。"""

        engine = self._engine()
        async with engine.begin() as connection:
            await connection.execute(text(f"SELECT pg_advisory_xact_lock({_DELIVERY_LOCK_ID})"))
            request_result = await connection.execute(
                text(
                    """
                        SELECT report_id,report_date,state,error,config_version,
                               COALESCE(delivery_generation,1) AS delivery_generation
                        FROM security_daily_delivery_request
                        WHERE request_id=:request_id
                        FOR UPDATE
                        """
                ),
                {"request_id": result.request_id},
            )
            request = request_result.mappings().one_or_none()
            if request is None:
                raise SecurityDailyStateConflict("安全日报投递请求不存在")
            if request["report_date"] != result.report_date:
                raise SecurityDailyStateConflict("安全日报投递请求日期不匹配")
            current_state = str(request["state"])
            if current_state == "sent":
                return
            if result.state == "failed" and current_state not in {
                "pending",
                "unknown",
            }:
                return
            await connection.execute(
                text(
                    """
                        UPDATE security_daily_delivery_request
                        SET state=:state,completed_at=:completed_at,error=:error
                        WHERE request_id=:request_id
                        """
                ),
                {
                    "request_id": result.request_id,
                    "state": result.state,
                    "completed_at": result.completed_at,
                    "error": result.error,
                },
            )
            import app.services.security_daily_repository as _entry

            await _entry.bind_connection_system_audit(
                connection,
                actor_name="security-report-mailer",
                action="security_daily_delivery_result",
            )
            await connection.execute(
                text(
                    """
                        UPDATE security_daily_report
                        SET delivery_status=:delivery_status,
                            delivered_at=CASE WHEN :state='sent' THEN :completed_at
                                              ELSE delivered_at END,
                            last_error=CASE WHEN :state='failed' THEN :error ELSE NULL END,
                            last_error_at=CASE WHEN :state='failed' THEN :completed_at
                                               ELSE NULL END,
                            updated_at=now()
                        WHERE id=:report_id
                          AND COALESCE(delivery_generation,1) <= :delivery_generation
                        """
                ),
                {
                    "report_id": request["report_id"],
                    "delivery_status": "sent" if result.state == "sent" else "failed",
                    "state": result.state,
                    "completed_at": result.completed_at,
                    "error": result.error,
                    "delivery_generation": int(request["delivery_generation"]),
                },
            )
            await connection.execute(
                text(
                    """
                        INSERT INTO audit_log(
                          actor,actor_subject_kind,role,action,object_type,object_id,after_val
                        ) VALUES(
                          'security-report-mailer','system','system',
                          'security_daily_delivery_result','security_daily_report',
                          :object_id,CAST(:after AS jsonb)
                        )
                        """
                ),
                {
                    "object_id": result.report_date.isoformat(),
                    "after": json.dumps(
                        {
                            "delivery_ref": audit_uuid_ref(result.request_id),
                            "state": result.state,
                            "delivery_generation": int(request["delivery_generation"]),
                            "config_version": int(request["config_version"]),
                        },
                        ensure_ascii=False,
                    ),
                },
            )

    async def mark_request_failed(self, request_id: UUID, message: str) -> None:
        engine = self._engine()
        async with engine.begin() as connection:
            await connection.execute(text(f"SELECT pg_advisory_xact_lock({_DELIVERY_LOCK_ID})"))
            import app.services.security_daily_repository as _entry

            await _entry.bind_connection_system_audit(
                connection,
                actor_name="security-report-mailer",
                action="security_daily_delivery_result",
            )
            await connection.execute(
                text(
                    """
                        WITH changed AS (
                          UPDATE security_daily_delivery_request
                          SET state='failed',completed_at=now(),error=:error
                          WHERE request_id=:request_id AND state='pending'
                          RETURNING report_id,report_date
                        ), updated AS (
                          UPDATE security_daily_report report
                          SET delivery_status='failed',last_error=:error,
                              last_error_at=now(),updated_at=now()
                          FROM changed
                          WHERE report.id=changed.report_id
                            AND report.delivery_status <> 'sent'
                          RETURNING changed.report_date
                        )
                        INSERT INTO audit_log(
                          actor,actor_subject_kind,role,action,object_type,object_id,after_val
                        )
                        SELECT 'security-report-mailer','system','system',
                          'security_daily_delivery_result','security_daily_report',
                          report_date::text,CAST(:after AS jsonb)
                        FROM updated
                        """
                ),
                {
                    "request_id": request_id,
                    "error": message[:256],
                    "after": json.dumps(
                        {"delivery_ref": audit_uuid_ref(request_id), "state": "failed"},
                        ensure_ascii=False,
                    ),
                },
            )

    async def mark_request_unknown(self, request_id: UUID, message: str) -> None:
        engine = self._engine()
        async with engine.begin() as connection:
            await connection.execute(text(f"SELECT pg_advisory_xact_lock({_DELIVERY_LOCK_ID})"))
            import app.services.security_daily_repository as _entry

            await _entry.bind_connection_system_audit(
                connection,
                actor_name="security-report-mailer",
                action="security_daily_delivery_result",
            )
            await connection.execute(
                text(
                    """
                        WITH changed AS (
                          UPDATE security_daily_delivery_request
                          SET state='unknown',completed_at=now(),error=:error
                          WHERE request_id=:request_id AND state IN ('pending','unknown')
                          RETURNING report_id,report_date
                        ), updated AS (
                          UPDATE security_daily_report report
                          SET delivery_status='unknown',last_error=:error,
                              last_error_at=now(),updated_at=now()
                          FROM changed
                          WHERE report.id=changed.report_id
                            AND report.delivery_status <> 'sent'
                          RETURNING changed.report_date
                        )
                        INSERT INTO audit_log(
                          actor,actor_subject_kind,role,action,object_type,object_id,after_val
                        )
                        SELECT 'security-report-mailer','system','system',
                          'security_daily_delivery_result','security_daily_report',
                          report_date::text,CAST(:after AS jsonb)
                        FROM updated
                        """
                ),
                {
                    "request_id": request_id,
                    "error": message[:256],
                    "after": json.dumps(
                        {"delivery_ref": audit_uuid_ref(request_id), "state": "unknown"},
                        ensure_ascii=False,
                    ),
                },
            )

    async def mark_delivery_failed(self, report_id: int, message: str) -> bool:
        """投递前置条件不满足时显式标记失败，避免静默跳过。"""

        engine = self._engine()
        async with engine.begin() as connection:
            result = await connection.execute(
                text(
                    """
                        UPDATE security_daily_report
                        SET delivery_status='failed',last_error=:error,
                            last_error_at=now(),updated_at=now()
                        WHERE id=:report_id
                        RETURNING id
                        """
                ),
                {"report_id": report_id, "error": message[:256]},
            )
            return result.scalar_one_or_none() is not None
