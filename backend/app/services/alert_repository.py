"""统一告警路由配置与 PostgreSQL 原子去重仓储。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TypedDict

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.runtime_resources import ManagedAsyncEngine
from app.core.sql_repository import SqlRepositoryBase
from app.services.alert import AlertRouting, AlertService, SmtpRouting, safe_alert_routing
from app.services.outbox import OutboxEventSpec
from app.services.outbox_repository import enqueue_outbox
from app.services.sensitive_config import AlertCredentialCipher, decrypt_wecom_webhook
from app.settings import Settings, get_settings


class AlertEventRow(TypedDict):
    """alert_log 中供渠道投递重建事件的列；detail 已在入库前通过 PII 校验。"""

    id: int
    alert_type: str
    level: str
    title: str
    detail: dict[str, object] | None
    dedup_key: str | None


@asynccontextmanager
async def alert_transaction(engine: ManagedAsyncEngine) -> AsyncIterator[AsyncConnection]:
    """为独立告警和带业务写入的告警提供相同的去重隔离级别。"""

    async with engine.connect() as connection:
        connection = await connection.execution_options(isolation_level="READ COMMITTED")
        async with connection.begin():
            yield connection


class TransactionalAlertRepository:
    """复用当前事务，只登记告警和渠道投递事件，不读取凭据或外呼。"""

    def __init__(self, connection: AsyncConnection) -> None:
        self.connection = connection

    async def load_channel_availability(self) -> tuple[bool, bool]:
        """只读取渠道是否配置，不向告警生产者暴露 reusable credential。"""

        result = await self.connection.execute(
            text(
                "SELECT wecom_configured,smtp_configured "
                "FROM alert_channel_availability()"
            )
        )
        row = result.mappings().one()
        return bool(row["wecom_configured"]), bool(row["smtp_configured"])

    async def claim(
        self,
        *,
        alert_type: str,
        level: str,
        title: str,
        detail: dict[str, object],
        channels: str,
        dedup_key: str,
        dedup_hours: int,
    ) -> int | None:
        """先取得事务咨询锁，再在 READ COMMITTED 新快照上插入去重告警。

        锁与 NOT EXISTS 必须分成两条语句。放在同一条 INSERT/CTE 里时，
        语句快照在加锁前就已取定，并发声明会各插入一行。只有插入胜者
        才在同一事务写入告警 Outbox。
        """

        connection = self.connection
        await connection.execute(
            text(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended(:dedup_key, 0))"
            ),
            {"dedup_key": dedup_key},
        )
        result = await connection.execute(
            text(
                """
                    INSERT INTO alert_log (
                      alert_type,level,title,detail,channels,dedup_key
                    )
                    SELECT :alert_type,:level,:title,CAST(:detail AS jsonb),
                           :channels,CAST(:dedup_key AS varchar(128))
                    WHERE NOT EXISTS (
                      SELECT 1 FROM alert_log
                      WHERE dedup_key = CAST(:dedup_key AS varchar(128))
                        AND created_at > now()
                          - make_interval(hours => :dedup_hours)
                    )
                    RETURNING id
                    """
            ),
            {
                "alert_type": alert_type,
                "level": level,
                "title": title,
                "detail": json.dumps(detail, ensure_ascii=False, sort_keys=True),
                "channels": channels,
                "dedup_key": dedup_key,
                "dedup_hours": dedup_hours,
            },
        )
        claimed = result.scalar_one_or_none()
        if claimed is not None:
            for channel in ("wecom", "smtp"):
                if channel not in channels.split(","):
                    continue
                await enqueue_outbox(
                    connection,
                    OutboxEventSpec(
                        event_type="alert.delivery",
                        aggregate_type="alert_log",
                        aggregate_id=str(claimed),
                        task_name="app.tasks.outbox.deliver_alert",
                        queue="callback",
                        args=(int(claimed), channel),
                        dedup_key=f"alert:{claimed}:{channel}",
                    ),
                )
        return int(claimed) if claimed is not None else None


class SqlAlertRepository(SqlRepositoryBase):
    """以 alert_log 为事实源，四小时内同 dedup_key 仅声明一次。"""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        credential_cipher: AlertCredentialCipher | None = None,
    ) -> None:
        super().__init__(settings)
        self.credential_cipher = credential_cipher

    def _credential_cipher(self) -> AlertCredentialCipher:
        if self.credential_cipher is None:
            self.credential_cipher = AlertCredentialCipher.from_private_file(
                self.settings.alert_credential_private_key_file
            )
        return self.credential_cipher

    async def load_channel_availability(self) -> tuple[bool, bool]:
        """只读取渠道是否配置，不向告警生产者暴露 reusable credential。"""

        async with self._engine().connect() as connection:
            return await TransactionalAlertRepository(connection).load_channel_availability()

    async def load_routing(self) -> AlertRouting:
        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    """
                        SELECT key,value FROM sys_config WHERE key IN (
                          'alert_wecom_webhook','alert_mail_to','alert_smtp_host',
                          'alert_smtp_port','alert_mail_from'
                        )
                        """
                )
            )
            values = {str(row["key"]): str(row["value"]) for row in result.mappings()}
        stored_webhook = values.get("alert_wecom_webhook", "").strip()
        if stored_webhook:
            try:
                wecom_webhook = decrypt_wecom_webhook(
                    stored_webhook,
                    self._credential_cipher(),
                )
            except ValueError:
                wecom_webhook = ""
        else:
            wecom_webhook = ""
        recipients = tuple(
            address.strip()
            for address in values.get("alert_mail_to", "").split(",")
            if address.strip()
        )
        smtp = None
        if recipients:
            try:
                port = int(values.get("alert_smtp_port", "25"))
            except ValueError:
                port = 0
            if 1 <= port <= 65_535:
                smtp = SmtpRouting(
                    host=values.get("alert_smtp_host", "smtp").strip() or "smtp",
                    port=port,
                    sender=values.get("alert_mail_from", "sms-platform@localhost").strip()
                    or "sms-platform@localhost",
                    recipients=recipients,
                )
        return safe_alert_routing(
            AlertRouting(
                wecom_webhook=wecom_webhook,
                smtp=smtp,
            ),
            self.settings.alert_smtp_allowed_host_set,
        )

    async def claim(
        self,
        *,
        alert_type: str,
        level: str,
        title: str,
        detail: dict[str, object],
        channels: str,
        dedup_key: str,
        dedup_hours: int,
    ) -> int | None:
        async with alert_transaction(self._engine()) as connection:
            return await TransactionalAlertRepository(connection).claim(
                alert_type=alert_type,
                level=level,
                title=title,
                detail=detail,
                channels=channels,
                dedup_key=dedup_key,
                dedup_hours=dedup_hours,
            )

    async def load_event(self, alert_id: int) -> AlertEventRow | None:
        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    """
                        SELECT id,alert_type,level,title,detail,dedup_key
                        FROM alert_log WHERE id=:alert_id
                        """
                ),
                {"alert_id": alert_id},
            )
            row = result.mappings().one_or_none()
            if row is None:
                return None
            return {
                "id": row["id"],
                "alert_type": row["alert_type"],
                "level": row["level"],
                "title": row["title"],
                "detail": row["detail"],
                "dedup_key": row["dedup_key"],
            }


class SqlAlertService(AlertService):
    """使用 PostgreSQL 配置与 alert_log 的默认统一告警服务。"""

    def __init__(self, settings: Settings | None = None) -> None:
        selected = settings or get_settings()
        super().__init__(SqlAlertRepository(selected))
