"""回执和上行回复共用的密文入库、索引和处理租约。"""

from __future__ import annotations

import re
from datetime import datetime
from typing import ClassVar, Literal

from sqlalchemy import text

from app.core.sql_repository import SqlRepositoryBase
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
    persist_column_values,
)
from app.settings import Settings

_CUSTOM_ID_RE = re.compile(r"^[A-Za-z0-9]{32}$")


# 来源仅由具体仓储指定。两条固定语句在导入时构造，调用方的 payload 不能改变来源。
_INSERT_RAW = {
    source: text(
        f"""
            INSERT INTO raw_vendor_log (
              source,payload_enc,payload_sha256,key_version,http_status,
              content_encoding,custom_ids,item_count,processing_started_at,
              capture_state,parse_state,replay_eligibility,
              {PERSIST_LEASE_COLUMNS.strip()}
            ) VALUES (
              '{source}',:payload_enc,:payload_sha256,:key_version,:http_status,
              :content_encoding,
              CAST(:custom_ids AS text[]),:item_count,
              {PERSIST_STARTED_AT_SQL.strip()},
              COALESCE(:capture_state,'complete'),
              COALESCE(:parse_state,'unattempted'),
              COALESCE(:replay_eligibility,'manual'),
              {PERSIST_LEASE_VALUES.strip()}
            ) RETURNING id
            """
    )
    for source in ("report", "reply")
}
_SOURCE_FILTER = {"report": " AND source='report'", "reply": " AND source='reply'"}


class SqlRawRepository(SqlRepositoryBase):
    _source: ClassVar[Literal["report", "reply"]]

    def __init__(self, settings: Settings | None = None) -> None:
        super().__init__(settings)
        self._leases: dict[int, RawProcessingLease] = {}

    def remember_lease(self, lease: RawProcessingLease) -> None:
        self._leases[lease.raw_id] = lease

    def _lease_for(self, raw_id: int, lease: RawProcessingLease | None) -> RawProcessingLease:
        return require_lease(lease or self._leases.get(raw_id), raw_id)

    async def persist_raw(self, **payload: object) -> int:
        """独立事务提交原报文密文，返回后才允许解析。"""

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
            result = await connection.execute(_INSERT_RAW[self._source], payload)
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
            FENCED_METADATA_SQL + _SOURCE_FILTER[self._source],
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

    async def mark_processed(
        self,
        raw_id: int,
        *,
        lease: RawProcessingLease | None = None,
        system_audit_intent: bool = False,
    ) -> None:
        await self._mark_raw(
            raw_id,
            error=None,
            parse_state=PARSE_PROCESSED,
            replay_eligibility=ELIGIBILITY_NEVER,
            lease=lease,
            system_audit_intent=system_audit_intent,
        )

    async def _mark_raw(
        self,
        raw_id: int,
        *,
        error: str | None,
        parse_state: str,
        replay_eligibility: str,
        lease: RawProcessingLease | None = None,
        system_audit_intent: bool = False,
    ) -> None:
        token = self._lease_for(raw_id, lease)
        engine = self._engine()
        params: dict[str, object] = {
            "id": raw_id,
            "processed": error is None,
            "error": error,
            "parse_state": parse_state,
            "replay_eligibility": replay_eligibility,
            "lease_id": str(token.lease_id),
            "epoch": token.epoch,
        }
        if system_audit_intent:
            params["system_replay_audit_state"] = SYSTEM_REPLAY_AUDIT_PENDING
        await commit_fenced_raw_update(
            engine,
            fenced_terminal_sql(system_audit_intent=system_audit_intent)
            + _SOURCE_FILTER[self._source],
            params,
            lease=token,
        )
        self._leases.pop(raw_id, None)
