"""厂商尝试记录的加锁查询、原子完成与无 PII 审计插入。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.tasks.send_repository.contracts import SendTransactionEngine
from app.vendor.routing import VendorAttempt


class _VendorAttemptRecordsMixin:
    """提供 sms_vendor_attempt 的查询、CAS 完成与单条记录持久化。"""

    if TYPE_CHECKING:
        def _engine(self) -> SendTransactionEngine: ...

    async def _load_attempts_for_update(
        self,
        connection: AsyncConnection,
        chunk_id: int,
    ) -> tuple[VendorAttempt, ...]:
        rows = (
            (
                await connection.execute(
                    text(
                        """
                    SELECT id, vendor_id, generation, outcome,
                           safe_to_failover, vendor_code
                    FROM sms_vendor_attempt
                    WHERE chunk_id=:chunk_id
                    ORDER BY generation,id
                    FOR UPDATE
                    """
                    ),
                    {"chunk_id": chunk_id},
                )
            )
            .mappings()
            .all()
        )
        return tuple(
            VendorAttempt(
                str(row["vendor_id"]),
                int(row["generation"]),
                str(row["outcome"]),
                bool(row["safe_to_failover"]),
                int(row["vendor_code"]) if row["vendor_code"] is not None else None,
            )
            for row in rows
        )

    async def complete_vendor_attempt(
        self,
        attempt_id: int,
        *,
        outcome: str,
        safe_to_failover: bool = False,
        vendor_code: int | None = None,
    ) -> bool:
        """把 invoking 行 CAS 到终态；败者不得再次调用供应商。"""

        engine = self._engine()
        async with engine.begin() as connection:
            updated = (
                await connection.execute(
                    text(
                        """
                            UPDATE sms_vendor_attempt
                            SET outcome=:outcome,
                                safe_to_failover=:safe_to_failover,
                                vendor_code=:vendor_code,
                                updated_at=now()
                            WHERE id=:id AND outcome='invoking'
                            RETURNING id
                            """
                    ),
                    {
                        "id": attempt_id,
                        "outcome": outcome,
                        "safe_to_failover": safe_to_failover,
                        "vendor_code": vendor_code,
                    },
                )
            ).scalar_one_or_none()
            return updated is not None

    async def record_vendor_attempt(
        self,
        chunk_id: int,
        *,
        vendor_id: str,
        generation: int,
        outcome: str,
        safe_to_failover: bool = False,
        vendor_code: int | None = None,
    ) -> None:
        """记录一次无 PII 的供应商副作用，供路由对账与指标聚合。"""

        engine = self._engine()
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                        INSERT INTO sms_vendor_attempt (
                          chunk_id, vendor_id, generation, outcome,
                          safe_to_failover, vendor_code
                        ) VALUES (
                          :chunk_id, :vendor_id, :generation, :outcome,
                          :safe_to_failover, :vendor_code
                        )
                        """
                ),
                {
                    "chunk_id": chunk_id,
                    "vendor_id": vendor_id,
                    "generation": generation,
                    "outcome": outcome,
                    "safe_to_failover": safe_to_failover,
                    "vendor_code": vendor_code,
                },
            )
            await connection.execute(
                text(
                    """
                        UPDATE sms_chunk SET
                          selected_vendor=:vendor_id,
                          route_generation=:generation
                        WHERE id=:chunk_id
                        """
                ),
                {
                    "chunk_id": chunk_id,
                    "vendor_id": vendor_id,
                    "generation": generation,
                },
            )
