"""号码导入任务的数据契约、消费预留 CAS 与剔除清单路径复核辅助。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.auth.accounts import SecurityPrincipal
from app.core.runtime_resources import ManagedAsyncEngine
from app.services.imports import ImportPhone
from app.settings import Settings

_IMPORT_SUFFIXES = frozenset({".csv", ".xlsx"})


def canonical_import_filename(filename: str) -> str:
    """持久化仅保留解析所需的非敏感文件类型。"""

    suffix = Path(filename).suffix.casefold()
    if suffix not in _IMPORT_SUFFIXES:
        raise ValueError("unsupported import file type")
    return f"upload{suffix}"


class ImportStateConflict(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class StoredImport:
    import_id: str
    valid: int
    invalid: int
    duplicate: int
    blacklisted: int
    invalid_file: str | None
    expires_at: datetime
    status: str = "ready"
    error: str | None = None
    source_file: str | None = None


@dataclass(frozen=True, slots=True)
class ImportParseClaim:
    import_id: UUID
    lease_id: UUID
    filename: str
    source_file: str
    source_size: int


@dataclass(frozen=True, slots=True)
class ImportReservation:
    """导入包预留结果；consumed 重试只返回既有批次，不再读取号码。"""

    reservation_id: UUID
    expires_at: datetime
    phones: tuple[ImportPhone, ...] = ()
    consumed_batch_no: str | None = None


async def consume_import_reservation(
    connection: AsyncConnection,
    *,
    reservation_id: UUID,
    batch_id: int,
    principal: SecurityPrincipal,
) -> None:
    """在批次事务内把仍有效的预留原子固化到唯一批次。"""

    consumed = await connection.execute(
        text(
            """
            UPDATE import_task SET state='consumed',
              consumed_batch_id=:batch_id,consumed_at=now()
            WHERE reservation_id=CAST(:reservation_id AS uuid)
              AND state='reserved'
              AND reserved_by_account_id=:actor_account_id
              AND reservation_expires_at>now()
              AND consumed_batch_id IS NULL
            RETURNING id
            """
        ),
        {
            "reservation_id": str(reservation_id),
            "batch_id": batch_id,
            "actor_account_id": principal.account_id,
        },
    )
    if consumed.scalar_one_or_none() is None:
        raise ImportStateConflict("导入包预留已失效，请重试")


class _SqlImportReservationMixin:
    """封装号码导入包的发送预留、失败回退释放与无 PII 剔除清单读取。"""

    RESERVATION_LEASE_SECONDS: int
    settings: Settings

    def _engine(self) -> ManagedAsyncEngine:
        raise NotImplementedError

    async def reserve(
        self,
        import_id: str,
        *,
        principal: SecurityPrincipal,
    ) -> ImportReservation:
        """行锁串行预留；过期租约可抢占，已消费重试返回原批次。"""

        engine = self._engine()
        async with engine.begin() as connection:
            selected = await connection.execute(
                text(
                    """
                        SELECT t.id,t.state,t.reservation_id,
                          t.reservation_expires_at,
                          trim(b.batch_no) consumed_batch_no
                        FROM import_task t
                        LEFT JOIN sms_batch b ON b.id=t.consumed_batch_id
                        WHERE t.import_id=CAST(:import_id AS uuid)
                          AND t.creator_account_id=:actor_account_id
                          AND t.creator_identity_id IS NOT NULL
                          AND t.parse_status='ready'
                          AND (t.expires_at>now() OR t.state='consumed')
                        FOR UPDATE OF t
                        """
                ),
                {
                    "import_id": import_id,
                    "actor_account_id": principal.account_id,
                },
            )
            task = selected.mappings().one_or_none()
            if task is None:
                raise ImportStateConflict("导入包不存在或已过期")
            if task["state"] == "consumed":
                batch_no = task["consumed_batch_no"]
                reservation_id = task["reservation_id"]
                if batch_no is None or reservation_id is None:
                    raise ImportStateConflict("导入包历史状态不可重试")
                return ImportReservation(
                    UUID(str(reservation_id)),
                    task["reservation_expires_at"],
                    consumed_batch_no=str(batch_no),
                )
            import app.services.import_repository as _entry

            reservation_id = _entry.uuid4()
            reserved = await connection.execute(
                text(
                    """
                        UPDATE import_task SET state='reserved',
                          reservation_id=:reservation_id,
                          reserved_by_account_id=:actor_account_id,
                          reserved_at=now(),
                          reservation_expires_at=
                            now()+make_interval(secs=>:lease_seconds)
                        WHERE id=:id AND (
                          state='ready'
                          OR (
                            state='reserved'
                            AND reservation_expires_at<=now()
                          )
                        )
                        RETURNING id,reservation_expires_at
                        """
                ),
                {
                    "id": task["id"],
                    "reservation_id": str(reservation_id),
                    "actor_account_id": principal.account_id,
                    "lease_seconds": self.RESERVATION_LEASE_SECONDS,
                },
            )
            reserved_row = reserved.mappings().one_or_none()
            if reserved_row is None:
                raise ImportStateConflict("导入包正在被其他请求使用")
            result = await connection.execute(
                text(
                    """
                        SELECT phone_enc,phone_hmac,phone_mask,key_version,source_row
                        FROM import_phone WHERE import_task_id=:id ORDER BY source_row
                        """
                ),
                {"id": task["id"]},
            )
            return ImportReservation(
                reservation_id,
                reserved_row["reservation_expires_at"],
                tuple(ImportPhone(**dict(row)) for row in result.mappings()),
            )

    async def release(
        self,
        reservation_id: UUID,
        *,
        principal: SecurityPrincipal,
    ) -> bool:
        """校验/持久化失败时释放本人仍持有的预留；consumed 永不回退。"""

        engine = self._engine()
        async with engine.begin() as connection:
            released = await connection.execute(
                text(
                    """
                        UPDATE import_task SET state='ready',
                          reservation_id=NULL,reserved_by_account_id=NULL,
                          reserved_at=NULL,reservation_expires_at=NULL
                        WHERE reservation_id=CAST(:reservation_id AS uuid)
                          AND reserved_by_account_id=:actor_account_id
                          AND state='reserved' AND consumed_batch_id IS NULL
                        RETURNING id
                        """
                ),
                {
                    "reservation_id": str(reservation_id),
                    "actor_account_id": principal.account_id,
                },
            )
            return released.scalar_one_or_none() is not None

    async def invalid_file(
        self,
        import_id: str,
        *,
        principal: SecurityPrincipal,
    ) -> Path | None:
        """仅向创建人暴露仍在有效期内的无 PII 剔除清单。"""

        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    """
                        SELECT invalid_file FROM import_task
                        WHERE import_id=:import_id
                          AND creator_account_id=:actor_account_id
                          AND creator_identity_id IS NOT NULL
                          AND expires_at>now() AND invalid_file IS NOT NULL
                        """
                ),
                {
                    "import_id": import_id,
                    "actor_account_id": principal.account_id,
                },
            )
            relative = result.scalar_one_or_none()
        if relative is None:
            return None
        root = self.settings.import_storage_dir.resolve()
        candidate = (root / str(relative)).resolve()
        if candidate.parent != root or not candidate.is_file():
            return None
        return candidate
