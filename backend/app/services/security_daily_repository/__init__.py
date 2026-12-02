"""安全日报事实表与投递请求的 PostgreSQL 仓储。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.audit import audit_uuid_ref
from app.core.auth.accounts import SecurityPrincipal
from app.core.auth.admin_authorization import AdminAuthorization, hold_admin_authorization
from app.core.errors import ApiError
from app.core.runtime_resources import bind_connection_system_audit
from app.services.security_daily import (
    MAX_RESEND_RECIPIENTS,
    SHANGHAI_TZ,
    GenerationSource,
    SecurityDailyAuditEvent,
    SecurityDailyAuditEvidence,
    SecurityDailyAutoDeliveryConfiguration,
    SecurityDailyConfiguration,
    SecurityDailyConfigurationError,
    SecurityDailyConfigurationUpdate,
    SecurityDailyRepository,
    SecurityDailyStateConflict,
    audit_category,
    recipient_set_digest,
    validate_resend_api_key,
    validate_resend_recipients,
    validate_security_daily_payload,
)
from app.services.security_daily.contract import security_daily_write_parameters
from app.services.security_daily_repository.delivery import (
    _DELIVERY_LOCK_ID,
    _SUPERSEDED_REQUEST_ERROR,
    _SqlSecurityDailyDeliveryMixin,
)
from app.services.security_daily_repository.queries import (
    SENDER_ADDRESS,
    SENDER_DOMAIN,
    _record,
    _SqlSecurityDailyQueriesMixin,
)

__all__ = [
    "SENDER_ADDRESS",
    "SENDER_DOMAIN",
    "SqlSecurityDailyRepository",
    "_DELIVERY_LOCK_ID",
    "_SUPERSEDED_REQUEST_ERROR",
    "_record",
    "bind_connection_system_audit",
    "uuid4",
]


def _bool_config(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    normalized = value.casefold()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise SecurityDailyConfigurationError("安全日报布尔配置无效")


class SqlSecurityDailyRepository(
    _SqlSecurityDailyQueriesMixin,
    _SqlSecurityDailyDeliveryMixin,
    SecurityDailyRepository,
):
    """按当前组件职责使用 accept/send 身份；自动路径只读非敏感配置投影。"""

    async def generation_config(self) -> tuple[bool, int]:
        """读取日报生成开关与 UI 配置的收件人数。"""

        engine = self._engine()
        async with engine.connect() as connection:
            enabled_result = await connection.execute(
                text("SELECT value FROM sys_config WHERE key='security_daily_enabled'")
            )
            enabled_row = enabled_result.mappings().one_or_none()
            count_result = await connection.execute(
                text("SELECT count(*) FROM security_daily_recipient")
            )
            count = int(count_result.scalar_one())
            if count > MAX_RESEND_RECIPIENTS:
                raise SecurityDailyConfigurationError("安全日报收件人数量超出范围")
            return _bool_config(str(enabled_row["value"]) if enabled_row else None), count

    async def configuration(self) -> SecurityDailyConfiguration:
        """读取安全日报 UI 配置；缺少新 Key 时按未配置处理。"""

        engine = self._engine()
        async with engine.connect() as connection:
            config_result = await connection.execute(
                text(
                    "SELECT key,value FROM sys_config WHERE key IN "
                    "('security_daily_enabled','security_daily_resend_api_key',"
                    "'security_daily_config_version')"
                )
            )
            config = {str(row["key"]): str(row["value"]) for row in config_result.mappings()}
            recipients_result = await connection.execute(
                text("SELECT position,address FROM security_daily_recipient ORDER BY position")
            )
            recipients = tuple(str(row["address"]) for row in recipients_result.mappings())
        return SecurityDailyConfiguration(
            enabled=_bool_config(config.get("security_daily_enabled")),
            api_key=validate_resend_api_key(config.get("security_daily_resend_api_key", "")),
            recipients=validate_resend_recipients(recipients),
            config_version=int(config.get("security_daily_config_version", "1")),
        )

    async def auto_delivery_configuration(self) -> SecurityDailyAutoDeliveryConfiguration:
        """以 sms_send 可见的非敏感投影判断自动投递是否已配置。"""

        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    "SELECT key,value FROM sys_config WHERE key IN "
                    "('security_daily_enabled','security_daily_resend_configured',"
                    "'security_daily_recipient_count','security_daily_config_version',"
                    "'security_daily_config_publish_state','security_daily_config_file_version',"
                    "'security_daily_recipient_set_digest')"
                )
            )
            config = {str(row["key"]): str(row["value"]) for row in result.mappings()}
        try:
            recipient_count = int(config.get("security_daily_recipient_count", "0"))
            config_version = int(config.get("security_daily_config_version", "0"))
        except ValueError as error:
            raise SecurityDailyConfigurationError("安全日报收件人数量无效") from error
        publish_state = config.get("security_daily_config_publish_state", "file_pending")
        file_version = config.get("security_daily_config_file_version")
        if (
            publish_state == "file_committed"
            and file_version is not None
            and file_version != str(config_version)
        ):
            publish_state = "file_pending"
        return SecurityDailyAutoDeliveryConfiguration(
            enabled=_bool_config(config.get("security_daily_enabled")),
            resend_configured=_bool_config(config.get("security_daily_resend_configured")),
            recipient_count=recipient_count,
            config_version=config_version,
            publish_state=publish_state,
            recipient_set_digest=config.get("security_daily_recipient_set_digest", ""),
        )

    async def audit_evidence(
        self, period_start: datetime, period_end: datetime
    ) -> SecurityDailyAuditEvidence | None:
        """读取只读审计证据视图，返回最近事件与总数；视图不可用时返回 None。

        只查询视图暴露的非载荷列，绝不读取 before/after 审计明细。
        """

        # period_end 固定为 23:59:59；用次日 00:00 的开区间上界，覆盖最后
        # 一秒内带微秒的全部事件。
        end_exclusive = period_end + timedelta(seconds=1)
        engine = self._engine()
        try:
            async with engine.connect() as connection:
                events_result = await connection.execute(
                    text(
                        """
                        SELECT created_at, actor, ip AS source_ip, action
                        FROM security_daily_audit_evidence
                        WHERE created_at >= :start AND created_at < :end
                          AND action NOT LIKE 'security_daily_%'
                        ORDER BY created_at DESC
                        LIMIT 10
                        """
                    ),
                    {"start": period_start, "end": end_exclusive},
                )
                count_result = await connection.execute(
                    text(
                        """
                        SELECT count(*) FROM security_daily_audit_evidence
                        WHERE created_at >= :start AND created_at < :end
                          AND action NOT LIKE 'security_daily_%'
                        """
                    ),
                    {"start": period_start, "end": end_exclusive},
                )
                category_result = await connection.execute(
                    text(
                        """
                        SELECT action, count(*) AS n
                        FROM security_daily_audit_evidence
                        WHERE created_at >= :start AND created_at < :end
                          AND action NOT LIKE 'security_daily_%'
                        GROUP BY action
                        ORDER BY n DESC, action ASC
                        """
                    ),
                    {"start": period_start, "end": end_exclusive},
                )
        except SQLAlchemyError:
            return None
        category_counter: dict[str, int] = {}
        for row in category_result.mappings():
            category = audit_category(str(row["action"]))
            category_counter[category] = category_counter.get(category, 0) + int(row["n"])
        category_counts = tuple(
            sorted(category_counter.items(), key=lambda item: (-item[1], item[0]))
        )
        events = tuple(
            SecurityDailyAuditEvent(
                time=row["created_at"].astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S"),
                actor=str(row["actor"]),
                source_ip=str(row["source_ip"]),
                action=str(row["action"]),
            )
            for row in events_result.mappings()
        )
        return SecurityDailyAuditEvidence(
            total=int(count_result.scalar_one()),
            events=events,
            category_counts=category_counts,
        )

    async def update_configuration(
        self,
        update: SecurityDailyConfigurationUpdate,
        *,
        principal: SecurityPrincipal,
        ip: str,
        authorization: AdminAuthorization,
        expected_config_version: int,
    ) -> SecurityDailyConfiguration:
        """事务性保存安全日报开关、Resend Key 和收件人，并写入审计。"""

        if (principal.account_id, principal.identity_id) != (
            authorization.account_id,
            authorization.identity_id,
        ):
            raise ApiError(401, "STEP_UP_REQUIRED", "授权主体不匹配", None)
        parameters = security_daily_write_parameters(update, expected_config_version)
        recipients = validate_resend_recipients(update.recipients)
        engine = self._engine()
        async with (
            hold_admin_authorization(
                self.settings,
                authorization,
                operation="security_daily_config_update",
                target="default",
                parameters=parameters,
                engine=engine,
            ) as connection,
        ):
            await connection.execute(text(f"SELECT pg_advisory_xact_lock({_DELIVERY_LOCK_ID})"))
            current_result = await connection.execute(
                text("SELECT value FROM sys_config WHERE key='security_daily_resend_api_key'")
            )
            current_row = current_result.mappings().one_or_none()
            current_key = str(current_row["value"]) if current_row is not None else ""
            version_result = await connection.execute(
                text(
                    "SELECT value FROM sys_config "
                    "WHERE key='security_daily_config_version' FOR UPDATE"
                )
            )
            version_row = version_result.mappings().one_or_none()
            current_version = int(version_row["value"]) if version_row is not None else 0
            if current_version != expected_config_version:
                raise SecurityDailyStateConflict("安全日报配置已变化，请刷新后重新认证")
            next_version = current_version + 1
            if not 1 <= next_version <= 9223372036854775807:
                raise SecurityDailyConfigurationError("安全日报配置版本无效")
            api_key = (
                validate_resend_api_key(update.api_key)
                if update.api_key is not None
                else validate_resend_api_key(current_key)
            )
            values = {
                "security_daily_enabled": "true" if update.enabled else "false",
                "security_daily_resend_api_key": api_key,
                "security_daily_recipient_count": str(len(recipients)),
                "security_daily_resend_configured": "true" if api_key else "false",
                "security_daily_config_version": str(next_version),
                "security_daily_recipient_set_digest": recipient_set_digest(recipients),
            }
            for key, value in values.items():
                await connection.execute(
                    text(
                        "UPDATE sys_config SET value=:value,updated_by=:actor,"
                        "updated_at=now() WHERE key=:key"
                    ),
                    {"key": key, "value": value, "actor": principal.login_name},
                )
            await connection.execute(text("DELETE FROM security_daily_recipient"))
            for position, address in enumerate(recipients, start=1):
                await connection.execute(
                    text(
                        "INSERT INTO security_daily_recipient(position,address) "
                        "VALUES(:position,:address)"
                    ),
                    {"position": position, "address": address},
                )
            operation_uuid = uuid4()
            operation_id = str(operation_uuid)
            await self._upsert_publish_state(
                connection,
                config_version=next_version,
                publish_state="file_pending",
                operation_id=operation_id,
                actor=principal.login_name,
            )
            for publish_state in ("db_committed", "file_pending"):
                await connection.execute(
                    text(
                        """
                            INSERT INTO audit_log(
                              actor,actor_subject_kind,actor_account_id,actor_identity_id,
                              role,ip,action,object_type,object_id,after_val
                            ) VALUES(
                              :actor,'human',:actor_account_id,:actor_identity_id,
                              'admin',CAST(:ip AS inet),'security_daily_config_update',
                              'security_daily_config','default',CAST(:after AS jsonb)
                            )
                            """
                    ),
                    {
                        "actor": principal.login_name,
                        "actor_account_id": principal.account_id,
                        "actor_identity_id": principal.identity_id,
                        "ip": ip,
                        "after": json.dumps(
                            {
                                "enabled": update.enabled,
                                "resend_configured": bool(api_key),
                                "recipient_count": len(recipients),
                                "config_version": next_version,
                                "publish_state": publish_state,
                                "operation_ref": audit_uuid_ref(operation_uuid),
                            },
                            ensure_ascii=False,
                        ),
                    },
                )
            return SecurityDailyConfiguration(
                update.enabled,
                api_key,
                recipients,
                next_version,
            )

    async def _upsert_publish_state(
        self,
        connection: AsyncConnection,
        *,
        config_version: int,
        publish_state: str,
        operation_id: str | None,
        actor: str,
    ) -> None:
        values = {
            "security_daily_config_publish_state": publish_state,
            "security_daily_config_file_version": (
                str(config_version) if publish_state == "file_committed" else None
            ),
            "security_daily_config_operation_id": operation_id,
        }
        for key, value in values.items():
            if value is None:
                continue
            await connection.execute(
                text(
                    """
                    INSERT INTO sys_config(key,value,value_type,description,updated_by,updated_at)
                    VALUES(:key,:value,:value_type,:description,:actor,now())
                    ON CONFLICT(key) DO UPDATE
                    SET value=EXCLUDED.value,updated_by=EXCLUDED.updated_by,updated_at=now()
                    """
                ),
                {
                    "key": key,
                    "value": value,
                    "value_type": "int" if key.endswith("version") else "str",
                    "description": "安全日报配置发布状态",
                    "actor": actor,
                },
            )

    async def mark_configuration_publish_state(
        self,
        *,
        config_version: int,
        publish_state: str,
        operation_id: str | None = None,
        actor: str = "security-daily-config",
    ) -> None:
        engine = self._engine()
        async with engine.begin() as connection:
            await connection.execute(
                text("SELECT pg_advisory_xact_lock(:lock_id)"),
                {"lock_id": _DELIVERY_LOCK_ID},
            )
            current_result = await connection.execute(
                text(
                    "SELECT key, value FROM sys_config WHERE key IN ("
                    "'security_daily_config_version',"
                    "'security_daily_config_publish_state',"
                    "'security_daily_config_file_version'"
                    ") FOR UPDATE"
                )
            )
            current = {
                str(row["key"]): str(row["value"]) for row in current_result.mappings()
            }
            if "security_daily_config_version" in current:
                try:
                    current_version = int(current["security_daily_config_version"])
                except ValueError as error:
                    raise SecurityDailyConfigurationError("安全日报配置版本无效") from error
                if current_version != config_version:
                    return
            if (
                operation_id is None
                and current.get("security_daily_config_publish_state") == publish_state
                and (
                    publish_state != "file_committed"
                    or current.get("security_daily_config_file_version") == str(config_version)
                )
            ):
                return
            await self._upsert_publish_state(
                connection,
                config_version=config_version,
                publish_state=publish_state,
                operation_id=operation_id,
                actor=actor,
            )
            if publish_state == "file_committed":
                await bind_connection_system_audit(
                    connection,
                    actor_name=actor,
                    action="security_daily_config_update",
                )
                await connection.execute(
                    text(
                        """
                        INSERT INTO audit_log(
                          actor,actor_subject_kind,role,action,object_type,object_id,after_val
                        ) VALUES(
                          :actor,'system','system','security_daily_config_update',
                          'security_daily_config','default',CAST(:after AS jsonb)
                        )
                        """
                    ),
                    {
                        "actor": actor,
                        "after": json.dumps(
                            {
                                "config_version": config_version,
                                "publish_state": "file_committed",
                                "operation_ref": (
                                    audit_uuid_ref(UUID(operation_id))
                                    if operation_id is not None
                                    else None
                                ),
                            },
                            ensure_ascii=False,
                        ),
                    },
                )

    async def ingest_payload(
        self,
        payload: Mapping[str, object],
        *,
        recipient_count: int,
        force: bool = False,
        generation_source: GenerationSource = "auto",
    ) -> bool:
        """把外部证据采集器交付的脱敏日报原子写入事实表。

        自动路径按 report_date 每天最多一条 auto 记录（可从未 ready 修复为
        ready）；手动路径（force=True）始终新增一条记录，绝不覆盖历史。
        """

        validated = validate_security_daily_payload(payload)
        report_date = date.fromisoformat(str(validated["report_date"]))
        period_start = datetime.fromisoformat(str(validated["period_start"]))
        period_end = datetime.fromisoformat(str(validated["period_end"]))
        generated_at = datetime.fromisoformat(str(validated["generated_at"]))
        base_insert = """
            INSERT INTO security_daily_report(
              report_date,period_start,period_end,status,generation_status,
              generation_source,delivery_status,payload,generated_at,recipient_count,
              last_error,last_error_at,updated_at
            ) VALUES(
              :report_date,:period_start,:period_end,:status,'ready',
              :generation_source,'not_sent',CAST(:payload AS jsonb),:generated_at,
              :recipient_count,NULL,NULL,now()
            )
        """
        if force:
            statement = base_insert + " RETURNING id"
        else:
            conflict_update = """
                ON CONFLICT (report_date) WHERE generation_source='auto' DO UPDATE
                SET period_start=EXCLUDED.period_start,
                    period_end=EXCLUDED.period_end,
                    status=EXCLUDED.status,
                    generation_status='ready',
                    generation_source=EXCLUDED.generation_source,
                    payload=EXCLUDED.payload,
                    generated_at=EXCLUDED.generated_at,
                    recipient_count=EXCLUDED.recipient_count,
                    last_error=NULL,last_error_at=NULL,updated_at=now()
            """
            conflict_where = """
                WHERE security_daily_report.generation_status <> 'ready'
                  AND security_daily_report.last_error IS DISTINCT FROM EXCLUDED.last_error
            """
            statement = base_insert + conflict_update + conflict_where + " RETURNING id"
        engine = self._engine()
        async with engine.begin() as connection:
            result = await connection.execute(
                text(statement),
                {
                    "report_date": report_date,
                    "period_start": period_start,
                    "period_end": period_end,
                    "status": validated["status"],
                    "generation_source": generation_source,
                    "payload": json.dumps(validated, ensure_ascii=False),
                    "generated_at": generated_at,
                    "recipient_count": min(3, max(0, recipient_count)),
                },
            )
            row = result.mappings().one_or_none()
            if row is None:
                return False
            record_id = int(row["id"])
            await bind_connection_system_audit(
                connection,
                actor_name="security-report-collector",
                action="security_daily_generated",
            )
            await connection.execute(
                text(
                    """
                        INSERT INTO audit_log(
                          actor,actor_subject_kind,role,action,object_type,object_id,after_val
                        ) VALUES(
                          'security-report-collector','system','system',
                          'security_daily_generated','security_daily_report',
                          :object_id,CAST(:after AS jsonb)
                        )
                        """
                ),
                {
                    "object_id": str(record_id),
                    "after": json.dumps(
                        {
                            "status": validated["status"],
                            "generation_status": "ready",
                            "generation_source": generation_source,
                        },
                        ensure_ascii=False,
                    ),
                },
            )
            return True

    async def mark_unavailable(
        self,
        report_date: date,
        *,
        period_start: datetime,
        period_end: datetime,
        reason: str,
        generation_source: GenerationSource = "auto",
    ) -> bool:
        """证据源缺失时落明确 unavailable，不用 0 伪造指标。

        自动路径每天最多一条 auto 记录；手动路径每次新增一条记录。
        """

        base_insert = """
            INSERT INTO security_daily_report(
              report_date,period_start,period_end,status,generation_status,
              generation_source,delivery_status,payload,last_error,last_error_at,updated_at
            ) VALUES(
              :report_date,:period_start,:period_end,'attention','unavailable',
              :generation_source,'not_sent',NULL,:error,now(),now()
            )
        """
        if generation_source == "manual":
            statement = base_insert + " RETURNING id"
        else:
            statement = (
                base_insert
                + """
                ON CONFLICT (report_date) WHERE generation_source='auto' DO UPDATE
                SET generation_source=EXCLUDED.generation_source,
                    period_start=EXCLUDED.period_start,
                    period_end=EXCLUDED.period_end,
                    status='attention',generation_status='unavailable',
                    payload=NULL,delivery_status='not_sent',
                    last_error=EXCLUDED.last_error,last_error_at=now(),updated_at=now()
                WHERE security_daily_report.generation_status <> 'ready'
                RETURNING id
                """
            )
        engine = self._engine()
        async with engine.begin() as connection:
            result = await connection.execute(
                text(statement),
                {
                    "report_date": report_date,
                    "period_start": period_start,
                    "period_end": period_end,
                    "generation_source": generation_source,
                    "error": reason[:256],
                },
            )
            row = result.mappings().one_or_none()
            if row is None:
                return False
            record_id = int(row["id"])
            await bind_connection_system_audit(
                connection,
                actor_name="security-report-collector",
                action="security_daily_generation_unavailable",
            )
            await connection.execute(
                text(
                    """
                        INSERT INTO audit_log(
                          actor,actor_subject_kind,role,action,object_type,object_id,after_val
                        ) VALUES(
                          'security-report-collector','system','system',
                          'security_daily_generation_unavailable','security_daily_report',
                          :object_id,CAST(:after AS jsonb)
                        )
                        """
                ),
                {
                    "object_id": str(record_id),
                    "after": json.dumps(
                        {
                            "generation_status": "unavailable",
                            "generation_source": generation_source,
                        },
                        ensure_ascii=False,
                    ),
                },
            )
            return True
