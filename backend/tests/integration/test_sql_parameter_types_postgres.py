"""改期、回复加黑和敏感词审计在真实 asyncpg 与 sms_accept 下的参数类型回归。"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.auth.accounts import ApplicationPrincipal, SecurityPrincipal
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.services.batch_query import BatchAccessScope
from app.services.blacklist import BlacklistEntry, BlacklistUpsertResult
from app.services.blacklist_repository import SqlBlacklistRepository
from app.services.crypto import CryptoService, EncryptionContext
from app.services.operations_query import SqlOperationsQueryRepository
from app.services.pipeline_repository import SqlPipelineStore
from app.services.reply_query import ReplyDisposition, SqlReplyQueryRepository
from app.services.scheduling import SchedulingService, StateConflict
from app.services.scheduling_repository import SqlSchedulingRepository
from tests.integration.audit_fixtures import accept_runtime as accept_runtime
from tests.support.crypto_fixtures import make_crypto, make_rotated_crypto

pytestmark = pytest.mark.skipif(
    "SECURITY_SESSION_POSTGRES_DSN" not in os.environ,
    reason="requires isolated migrated PostgreSQL",
)


def _settings(url: URL) -> Any:
    return cast(Any, SimpleNamespace(database_url=url))


async def _admin(
    owner: AsyncEngine,
    login: str,
    *,
    role: str = "admin",
    dept: str = "平台部",
) -> SecurityPrincipal:
    async with owner.begin() as connection:
        account_id = int(
            (
                await connection.execute(
                    text(
                        """
                        INSERT INTO user_account(display_name,dept,role)
                        VALUES(:login,:dept,:role) RETURNING id
                        """
                    ),
                    {"login": login, "dept": dept, "role": role},
                )
            ).scalar_one()
        )
        provider_id = int(
            (
                await connection.execute(
                    text("SELECT id FROM auth_provider WHERE code='local'")
                )
            ).scalar_one()
        )
        identity_id = int(
            (
                await connection.execute(
                    text(
                        """
                        INSERT INTO auth_identity(
                          account_id,provider_id,login_name,
                          normalized_login_name,external_subject
                        ) VALUES(
                          :account_id,:provider_id,:login,:login,:external_subject
                        ) RETURNING id
                        """
                    ),
                    {
                        "account_id": account_id,
                        "provider_id": provider_id,
                        "login": login,
                        "external_subject": f"local:{login}",
                    },
                )
            ).scalar_one()
        )
    return SecurityPrincipal(account_id, identity_id, login, dept, role)  # type: ignore[arg-type]


def _content(crypto: CryptoService, batch_no: str, plain: str) -> tuple[bytes, bytes]:
    display = crypto.encrypt_bound_packed_text(
        plain,
        EncryptionContext(
            domain="sms-display-content",
            table="sms_batch",
            column="display_content_enc",
            object_id=batch_no,
        ),
    )
    send = crypto.encrypt_bound_packed_text(
        plain,
        EncryptionContext(
            domain="sms-content",
            table="sms_batch",
            column="send_content_enc",
            object_id=batch_no,
        ),
    )
    return display, send


async def _scheduled_batch(
    owner: AsyncEngine,
    crypto: CryptoService,
    *,
    channel: str,
    with_approval: bool,
) -> tuple[str, int, datetime]:
    batch_no = uuid4().hex
    display, send = _content(crypto, batch_no, "定时通知")
    original = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
    async with owner.begin() as connection:
        batch_id = int(
            (
                await connection.execute(
                    text(
                        """
                        INSERT INTO sms_batch(
                          batch_no,category,channel,dept,content,
                          display_content_enc,send_content_enc,status,scheduled_at
                        ) VALUES(
                          :batch_no,'notice',:channel,'平台部','[encrypted]',
                          :display,:send,'scheduled',:scheduled_at
                        ) RETURNING id
                        """
                    ),
                    {
                        "batch_no": batch_no,
                        "channel": channel,
                        "display": display,
                        "send": send,
                        "scheduled_at": original,
                    },
                )
            ).scalar_one()
        )
        await connection.execute(
            text(
                """
                INSERT INTO idempotency_record(
                  scope_kind,scope_id,biz_id,batch_id,expires_at
                ) VALUES('web','平台部',:biz_id,:batch_id,now()+interval '1 day')
                """
            ),
            {"biz_id": uuid4().hex[:16], "batch_id": batch_id},
        )
        if with_approval:
            await connection.execute(
                text(
                    """
                    INSERT INTO approval(
                      batch_id,applicant,dept,status,expires_at
                    ) VALUES(:batch_id,'applicant01','平台部','approved',now()+interval '1 day')
                    """
                ),
                {"batch_id": batch_id},
            )
    return batch_no, batch_id, original


@pytest.mark.asyncio
async def test_reschedule_writes_shanghai_audit_and_reopens_approval(
    accept_runtime: tuple[AsyncEngine, URL],
) -> None:
    owner, accept_url = accept_runtime
    crypto = make_crypto(b"k")
    principal = await _admin(owner, f"sched-{uuid4().hex[:8]}")
    batch_no, batch_id, _original = await _scheduled_batch(
        owner, crypto, channel="web", with_approval=True
    )
    scheduled_at = datetime.now(UTC).replace(microsecond=0) + timedelta(days=10)
    repository = SqlSchedulingRepository(_settings(accept_url))
    service = SchedulingService(repository, approval_expire_hours=6)
    try:
        with correlation_scope(), audit_principal_scope(principal):
            await service.reschedule(
                batch_no, BatchAccessScope(all_departments=True), scheduled_at
            )
        async with owner.connect() as connection:
            batch = (
                await connection.execute(
                    text(
                        """
                        SELECT status, scheduled_at
                        FROM sms_batch WHERE id=:batch_id
                        """
                    ),
                    {"batch_id": batch_id},
                )
            ).mappings().one()
            audit = (
                await connection.execute(
                    text(
                        """
                        SELECT actor, after_val->>'scheduled_at' AS scheduled_at
                        FROM audit_log
                        WHERE action='batch_reschedule' AND object_id=:batch_no
                        """
                    ),
                    {"batch_no": batch_no},
                )
            ).mappings().one()
            expires_at = (
                await connection.execute(
                    text("SELECT expires_at FROM idempotency_record WHERE batch_id=:batch_id"),
                    {"batch_id": batch_id},
                )
            ).scalar_one()
            approval = (
                await connection.execute(
                    text(
                        """
                        SELECT status, approver, expires_at, generation
                        FROM approval WHERE batch_id=:batch_id
                        """
                    ),
                    {"batch_id": batch_id},
                )
            ).mappings().one()
            pending = await connection.execute(
                text(
                    """
                    SELECT channels,detail FROM alert_log
                    WHERE alert_type='approval_pending' AND detail->>'batch_no'=:batch_no
                    """
                ),
                {"batch_no": batch_no},
            )
            assert [tuple(row) for row in pending] == [
                (
                    "log-sink",
                    {
                        "batch_no": batch_no,
                        "category": "notice",
                        "dept": "平台部",
                        "total": 0,
                        "generation": approval["generation"],
                    },
                )
            ]
        assert batch["status"] == "pending_approval"
        assert abs(batch["scheduled_at"].timestamp() - scheduled_at.timestamp()) < 0.001
        audited = datetime.fromisoformat(str(audit["scheduled_at"]))
        assert audited.utcoffset() == timedelta(hours=8)
        assert abs(audited.timestamp() - scheduled_at.timestamp()) < 0.001
        assert str(audit["actor"]) == principal.login_name
        assert abs((expires_at - (scheduled_at + timedelta(days=7))).total_seconds()) < 1
        assert approval["status"] == "pending"
        assert approval["generation"] == 2
        assert approval["approver"] is None
        assert approval["expires_at"] > datetime.now(UTC)
    finally:
        async with owner.begin() as connection:
            await connection.execute(
                text("DELETE FROM alert_log WHERE alert_type='approval_pending' "
                     "AND detail->>'batch_no'=:no"),
                {"no": batch_no},
            )
            await connection.execute(
                text("DELETE FROM approval WHERE batch_id=:id"), {"id": batch_id}
            )
            await connection.execute(
                text("DELETE FROM idempotency_record WHERE batch_id=:id"), {"id": batch_id}
            )
            await connection.execute(
                text("DELETE FROM audit_log WHERE actor_account_id=:account_id"),
                {"account_id": principal.account_id},
            )
            await connection.execute(text("DELETE FROM sms_batch WHERE id=:id"), {"id": batch_id})
            await connection.execute(
                text("DELETE FROM auth_identity WHERE id=:id"), {"id": principal.identity_id}
            )
            await connection.execute(
                text("DELETE FROM user_account WHERE id=:id"), {"id": principal.account_id}
            )


@pytest.mark.asyncio
async def test_api_reschedule_keeps_scheduled_without_reapproval(
    accept_runtime: tuple[AsyncEngine, URL],
) -> None:
    owner, accept_url = accept_runtime
    crypto = make_crypto(b"k")
    principal = await _admin(owner, f"api-sched-{uuid4().hex[:8]}")
    batch_no, batch_id, _original = await _scheduled_batch(
        owner, crypto, channel="api", with_approval=False
    )
    scheduled_at = (datetime.now(UTC) + timedelta(days=3)).replace(microsecond=0)
    service = SchedulingService(SqlSchedulingRepository(_settings(accept_url)))
    try:
        with correlation_scope(), audit_principal_scope(principal):
            await service.reschedule(
                batch_no, BatchAccessScope(all_departments=True), scheduled_at
            )
        async with owner.connect() as connection:
            status = (
                await connection.execute(
                    text("SELECT status FROM sms_batch WHERE id=:id"), {"id": batch_id}
                )
            ).scalar_one()
        assert status == "scheduled"
    finally:
        async with owner.begin() as connection:
            await connection.execute(
                text("DELETE FROM idempotency_record WHERE batch_id=:id"), {"id": batch_id}
            )
            await connection.execute(
                text("DELETE FROM audit_log WHERE actor_account_id=:account_id"),
                {"account_id": principal.account_id},
            )
            await connection.execute(text("DELETE FROM sms_batch WHERE id=:id"), {"id": batch_id})
            await connection.execute(
                text("DELETE FROM auth_identity WHERE id=:id"), {"id": principal.identity_id}
            )
            await connection.execute(
                text("DELETE FROM user_account WHERE id=:id"), {"id": principal.account_id}
            )


@pytest.mark.asyncio
async def test_scheduled_cancel_preserves_scope_and_releases_once(
    accept_runtime: tuple[AsyncEngine, URL],
) -> None:
    owner, accept_url = accept_runtime
    principal = await _admin(owner, f"cancel-{uuid4().hex[:8]}")
    batch_no, batch_id, _ = await _scheduled_batch(
        owner, make_crypto(b"k"), channel="web", with_approval=False,
    )
    service = SchedulingService(
        SqlSchedulingRepository(_settings(accept_url)),
        clock=lambda: datetime.now(UTC) - timedelta(minutes=1),
    )
    scope = BatchAccessScope(dept="平台部")
    try:
        with correlation_scope(), audit_principal_scope(principal):
            with pytest.raises(StateConflict):
                await service.cancel(batch_no, BatchAccessScope(dept="其他部门"))
            # 服务层时钟滞后时，数据库仍拒绝已经过去的新发送时刻。
            with pytest.raises(StateConflict):
                await service.reschedule(batch_no, scope, datetime.now(UTC) - timedelta(seconds=1))
            await service.cancel(batch_no, scope)
            with pytest.raises(StateConflict):
                await service.cancel(batch_no, scope)
        async with owner.connect() as connection:
            row = await connection.execute(
                text("""
                    SELECT b.status,
                      (SELECT count(*) FROM audit_log WHERE object_id=:batch_no
                         AND action='batch_cancel'),
                      (SELECT count(*) FROM outbox_event WHERE aggregate_id=:batch_no
                         AND event_type='quota.compensation')
                    FROM sms_batch b WHERE b.id=:id
                """),
                {"id": batch_id, "batch_no": batch_no},
            )
            assert tuple(row.one()) == ("cancelled", 1, 1)
    finally:
        async with owner.begin() as connection:
            await connection.execute(
                text("DELETE FROM outbox_event WHERE aggregate_id=:batch_no"),
                {"batch_no": batch_no},
            )
            await connection.execute(
                text("DELETE FROM idempotency_record WHERE batch_id=:id"), {"id": batch_id}
            )
            await connection.execute(
                text("DELETE FROM audit_log WHERE actor_account_id=:account"),
                {"account": principal.account_id},
            )
            await connection.execute(text("DELETE FROM sms_batch WHERE id=:id"), {"id": batch_id})
            await connection.execute(
                text("DELETE FROM auth_identity WHERE id=:id"), {"id": principal.identity_id}
            )
            await connection.execute(
                text("DELETE FROM user_account WHERE id=:id"), {"id": principal.account_id}
            )


async def _wait_for_row_lock(owner: AsyncEngine) -> None:
    import asyncio
    import time

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        async with owner.connect() as connection:
            waiting = int(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT count(*) FROM pg_stat_activity
                            WHERE state='active'
                              AND wait_event_type='Lock'
                              AND (query ILIKE '%FOR UPDATE%' OR query ILIKE '%UPDATE sms_batch%')
                              AND query ILIKE '%sms_batch%'
                            """
                        )
                    )
                ).scalar_one()
            )
        if waiting >= 1:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("改期事务没有在行锁上等待")


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "reschedule"])
@pytest.mark.parametrize("reached_due_time", [False, True])
async def test_schedule_change_rechecks_status_and_due_time_after_lock(
    accept_runtime: tuple[AsyncEngine, URL],
    action: str,
    reached_due_time: bool,
) -> None:
    import asyncio

    owner, accept_url = accept_runtime
    crypto = make_crypto(b"k")
    principal = await _admin(owner, f"expire-{uuid4().hex[:8]}")
    batch_no, batch_id, original = await _scheduled_batch(
        owner, crypto, channel="api", with_approval=False
    )
    scheduled_at = (datetime.now(UTC) + timedelta(days=4)).replace(microsecond=0)
    service = SchedulingService(SqlSchedulingRepository(_settings(accept_url)))

    async def change_schedule() -> None:
        with correlation_scope(), audit_principal_scope(principal):
            scope = BatchAccessScope(all_departments=True)
            if action == "cancel":
                await service.cancel(batch_no, scope)
            else:
                await service.reschedule(batch_no, scope, scheduled_at)

    holder = await owner.connect()
    transaction = await holder.begin()
    try:
        await holder.execute(
            text("SELECT id FROM sms_batch WHERE id=:id FOR UPDATE"), {"id": batch_id}
        )
        task = asyncio.create_task(change_schedule())
        await _wait_for_row_lock(owner)
        if reached_due_time:
            # 让到点时刻落在等待区间内，事务启动时刻 now() 此时已过时。
            original = (await holder.execute(
                text("UPDATE sms_batch SET scheduled_at=clock_timestamp() "
                     "WHERE id=:id RETURNING scheduled_at"),
                {"id": batch_id},
            )).scalar_one()
        else:
            await holder.execute(
                text("UPDATE sms_batch SET status='expired', updated_at=now() WHERE id=:id"),
                {"id": batch_id},
            )
        await transaction.commit()
        with pytest.raises(StateConflict, match="仅 scheduled"):
            await task
        async with owner.connect() as connection:
            row = (
                await connection.execute(
                    text("SELECT status, scheduled_at FROM sms_batch WHERE id=:id"),
                    {"id": batch_id},
                )
            ).mappings().one()
            audits = int(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT count(*) FROM audit_log
                            WHERE action IN ('batch_reschedule','batch_cancel')
                              AND object_id=:batch_no
                            """
                        ),
                        {"batch_no": batch_no},
                    )
                ).scalar_one()
            )
            assert not await connection.scalar(
                text("SELECT EXISTS(SELECT 1 FROM outbox_event WHERE aggregate_id=:batch_no)"),
                {"batch_no": batch_no},
            )
        assert row["status"] == ("scheduled" if reached_due_time else "expired")
        assert abs(row["scheduled_at"].timestamp() - original.timestamp()) < 0.001
        assert audits == 0
    finally:
        if transaction.is_active:
            await transaction.rollback()
        await holder.close()
        async with owner.begin() as connection:
            await connection.execute(
                text("DELETE FROM idempotency_record WHERE batch_id=:id"), {"id": batch_id}
            )
            await connection.execute(
                text("DELETE FROM audit_log WHERE actor_account_id=:account_id"),
                {"account_id": principal.account_id},
            )
            await connection.execute(text("DELETE FROM sms_batch WHERE id=:id"), {"id": batch_id})
            await connection.execute(
                text("DELETE FROM auth_identity WHERE id=:id"), {"id": principal.identity_id}
            )
            await connection.execute(
                text("DELETE FROM user_account WHERE id=:id"), {"id": principal.account_id}
            )


@pytest.mark.asyncio
async def test_reschedule_audit_failure_rolls_back_the_batch(
    accept_runtime: tuple[AsyncEngine, URL],
) -> None:
    owner, accept_url = accept_runtime
    crypto = make_crypto(b"k")
    principal = await _admin(owner, f"sched-fail-{uuid4().hex[:8]}")
    batch_no, batch_id, original = await _scheduled_batch(
        owner, crypto, channel="web", with_approval=True
    )
    service = SchedulingService(SqlSchedulingRepository(_settings(accept_url)))
    async with owner.begin() as connection:
        await connection.execute(text("REVOKE INSERT ON audit_log FROM sms_accept"))
    try:
        with (
            correlation_scope(),
            audit_principal_scope(principal),
            pytest.raises(DBAPIError),
        ):
            await service.reschedule(
                batch_no,
                BatchAccessScope(all_departments=True),
                (datetime.now(UTC) + timedelta(days=6)).replace(microsecond=0),
            )
        async with owner.connect() as connection:
            assert not await connection.scalar(
                text("SELECT 1 FROM alert_log WHERE alert_type='approval_pending' "
                     "AND detail->>'batch_no'=:no"),
                {"no": batch_no},
            )
            row = (
                await connection.execute(
                    text("SELECT status, scheduled_at FROM sms_batch WHERE id=:id"),
                    {"id": batch_id},
                )
            ).mappings().one()
            approval = (
                await connection.execute(
                    text("SELECT status FROM approval WHERE batch_id=:id"), {"id": batch_id}
                )
            ).scalar_one()
            audits = int(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT count(*) FROM audit_log
                            WHERE action='batch_reschedule' AND object_id=:batch_no
                            """
                        ),
                        {"batch_no": batch_no},
                    )
                ).scalar_one()
            )
        assert row["status"] == "scheduled"
        assert abs(row["scheduled_at"].timestamp() - original.timestamp()) < 0.001
        assert approval == "approved"
        assert audits == 0
    finally:
        async with owner.begin() as connection:
            await connection.execute(text("GRANT INSERT ON audit_log TO sms_accept"))
            await connection.execute(
                text("DELETE FROM approval WHERE batch_id=:id"), {"id": batch_id}
            )
            await connection.execute(
                text("DELETE FROM idempotency_record WHERE batch_id=:id"), {"id": batch_id}
            )
            await connection.execute(text("DELETE FROM sms_batch WHERE id=:id"), {"id": batch_id})
            await connection.execute(
                text("DELETE FROM auth_identity WHERE id=:id"), {"id": principal.identity_id}
            )
            await connection.execute(
                text("DELETE FROM user_account WHERE id=:id"), {"id": principal.account_id}
            )


async def _reply(
    owner: AsyncEngine,
    crypto: CryptoService,
    *,
    phone: str,
    dept: str,
) -> tuple[int, str]:
    protected = crypto.protect_phone(phone, table="reply_event")
    batch_no = uuid4().hex
    event_key = uuid4().hex + uuid4().hex
    display, send = _content(crypto, batch_no, "上行所属批次")
    content = crypto.encrypt_bound_packed_text(
        "退订",
        EncryptionContext(
            domain="reply-content",
            table="reply_event",
            column="content_enc",
            object_id=event_key,
        ),
    )
    async with owner.begin() as connection:
        batch_id = int(
            (
                await connection.execute(
                    text(
                        """
                        INSERT INTO sms_batch(
                          batch_no,category,channel,dept,content,
                          display_content_enc,send_content_enc,status
                        ) VALUES(
                          :batch_no,'notice','web',:dept,'[encrypted]',
                          :display,:send,'completed'
                        ) RETURNING id
                        """
                    ),
                    {
                        "batch_no": batch_no,
                        "dept": dept,
                        "display": display,
                        "send": send,
                    },
                )
            ).scalar_one()
        )
        await connection.execute(
            text(
                """
                INSERT INTO reply_event(
                  event_key,event_key_version,vendor_task_id,phone_enc,phone_hmac,
                  phone_mask,key_version,content,content_enc,is_optout,reply_time
                ) VALUES(
                  CAST(:event_key AS char(64)),1,CAST(:vendor_task_id AS varchar(64)),
                  :phone_enc,:phone_hmac,:phone_mask,:key_version,
                  '[encrypted]',:content_enc,TRUE,timestamptz '2026-07-15 09:00:00+08'
                )
                """
            ),
            {
                "event_key": event_key,
                "vendor_task_id": event_key,
                "phone_enc": protected.phone_enc,
                "phone_hmac": protected.phone_hmac,
                "phone_mask": protected.phone_mask,
                "key_version": protected.key_version,
                "content_enc": content,
            },
        )
        reply_id = int(
            (
                await connection.execute(
                    text(
                        """
                        INSERT INTO sms_reply(
                          event_key,batch_id,phone_enc,phone_hmac,phone_mask,key_version,
                          content,reply_time,created_at
                        ) VALUES(
                          :event_key,:batch_id,:phone_enc,:phone_hmac,:phone_mask,:key_version,
                          '[encrypted]',timestamptz '2026-07-15 09:00:00+08',
                          timestamptz '2026-07-15 09:00:00+08'
                        ) RETURNING id
                        """
                    ),
                    {
                        "event_key": event_key,
                        "batch_id": batch_id,
                        "phone_enc": protected.phone_enc,
                        "phone_hmac": protected.phone_hmac,
                        "phone_mask": protected.phone_mask,
                        "key_version": protected.key_version,
                    },
                )
            ).scalar_one()
        )
    return reply_id, protected.phone_hmac


async def _blacklist_count(owner: AsyncEngine, phone_hmac: str) -> int:
    async with owner.connect() as connection:
        return int(
            (
                await connection.execute(
                    text("SELECT count(*) FROM blacklist WHERE trim(phone_hmac)=:hmac"),
                    {"hmac": phone_hmac},
                )
            ).scalar_one()
        )


@pytest.mark.asyncio
async def test_blacklist_bulk_rotation_preserves_row_alignment_and_retires_old_aliases(
    accept_runtime: tuple[AsyncEngine, URL],
) -> None:
    owner, accept_url = accept_runtime
    principal = await _admin(owner, f"blocked-{uuid4().hex[:8]}")
    repository = SqlBlacklistRepository(_settings(accept_url))
    original = make_crypto(b"k")
    rotated = make_rotated_crypto(b"k", b"n")

    def entry(index: int, crypto: CryptoService) -> BlacklistEntry:
        phone = f"15{index:09d}"
        protected = crypto.protect_phone(phone, table="blacklist")
        return BlacklistEntry(
            protected.phone_hmac,
            protected.phone_enc,
            protected.phone_mask,
            protected.key_version,
            "import",
            f"第{index}条" if index % 2 else None,
            hmac_candidates=tuple(crypto.hmac_candidates(phone).items()),
        )

    async def write(items: list[BlacklistEntry]) -> BlacklistUpsertResult:
        with correlation_scope(), audit_principal_scope(principal):
            return await repository.upsert_many(
                items, principal=principal, ip="127.0.0.1", source="import"
            )

    prior = [entry(index, original) for index in (1, 3)]
    current = [entry(index, rotated) for index in range(1, 515)]
    try:
        assert await write(prior) == BlacklistUpsertResult(2, 0)
        assert await write(current) == BlacklistUpsertResult(512, 2)
        assert await write(current) == BlacklistUpsertResult(0, 514)
        async with owner.connect() as connection:
            rows = await connection.execute(
                text(
                    """
                    SELECT phone_hmac,phone_enc,phone_mask,key_version,remark
                    FROM blacklist WHERE created_by=:actor
                    """
                ),
                {"actor": principal.login_name},
            )
            actual = {
                row.phone_hmac: (row.phone_enc, row.phone_mask, row.key_version, row.remark)
                for row in rows
            }
        assert len(actual) == len(current)
        for expected in current:
            assert actual[expected.phone_hmac] == (
                expected.phone_enc,
                expected.phone_mask,
                expected.key_version,
                expected.remark,
            )
        assert await write(prior) == BlacklistUpsertResult(0, 2)
        async with owner.begin() as connection:
            await connection.execute(
                text("DELETE FROM blacklist_hmac_alias WHERE blacklist_digest=:canonical"),
                {"canonical": prior[0].phone_hmac},
            )
        hmacs = await repository.all_hmacs()
        assert all(item.phone_hmac in hmacs for item in prior)
        assert current[0].phone_hmac not in hmacs and current[2].phone_hmac not in hmacs
        assert all(digest in hmacs for _, digest in current[1].hmac_candidates)
    finally:
        async with owner.begin() as connection:
            await connection.execute(
                text("DELETE FROM blacklist WHERE created_by=:actor"),
                {"actor": principal.login_name},
            )
            await connection.execute(
                text("DELETE FROM audit_log WHERE actor_account_id=:account_id"),
                {"account_id": principal.account_id},
            )
            await connection.execute(
                text("DELETE FROM auth_identity WHERE id=:id"), {"id": principal.identity_id}
            )
            await connection.execute(
                text("DELETE FROM user_account WHERE id=:id"), {"id": principal.account_id}
            )


@pytest.mark.asyncio
async def test_optout_admin_and_department_reencrypt_without_cross_department_write(
    accept_runtime: tuple[AsyncEngine, URL],
) -> None:
    owner, accept_url = accept_runtime
    crypto = make_crypto(b"k")
    admin = await _admin(owner, f"opt-admin-{uuid4().hex[:8]}")
    operator = await _admin(
        owner, f"opt-user-{uuid4().hex[:8]}", role="operator", dept="研发部"
    )
    admin_reply, admin_hmac = await _reply(owner, crypto, phone="13800138000", dept="研发部")
    dept_reply, dept_hmac = await _reply(owner, crypto, phone="13900139000", dept="研发部")
    repository = SqlReplyQueryRepository(_settings(accept_url), crypto)
    try:
        with correlation_scope():
            assert (
                await repository.optout(
                    admin_reply, dept="财务部", principal=operator, ip="10.0.0.8"
                )
                is False
            )
        assert await _blacklist_count(owner, admin_hmac) == 0
        async with owner.connect() as connection:
            audits = int(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT count(*) FROM audit_log
                            WHERE action='reply_optout' AND object_id=:reply_id
                            """
                        ),
                        {"reply_id": str(admin_reply)},
                    )
                ).scalar_one()
            )
        assert audits == 0
        with correlation_scope():
            assert (
                await repository.optout(admin_reply, dept=None, principal=admin, ip="10.0.0.8")
                is True
            )
            assert (
                await repository.optout(admin_reply, dept=None, principal=admin, ip="10.0.0.8")
                is True
            )
            assert (
                await repository.optout(
                    dept_reply, dept="研发部", principal=operator, ip="10.0.0.9"
                )
                is True
            )
        assert await _blacklist_count(owner, admin_hmac) == 1
        assert await _blacklist_count(owner, dept_hmac) == 1
        # 历史主记录可能没有对应版本的别名。列表、筛选和时间线必须与下发复核一致。
        async with owner.begin() as connection:
            await connection.execute(
                text("DELETE FROM blacklist_hmac_alias WHERE blacklist_digest=:hmac"),
                {"hmac": admin_hmac},
            )
        dispositions: tuple[tuple[ReplyDisposition, int], ...] = (
            ("all", 1), ("blacklisted", 1), ("pending_optout", 0)
        )
        for disposition, expected in dispositions:
            page = await repository.list_page(
                phone_hmacs=(admin_hmac,),
                start=None,
                end=None,
                page=1,
                dept="研发部",
                disposition=disposition,
            )
            assert page.total == len(page.items) == expected
            assert all(item.blacklisted for item in page.items)
        operations = SqlOperationsQueryRepository(_settings(accept_url), crypto)
        for dept, visible in (("研发部", True), ("财务部", False)):
            timeline = await operations.timeline(
                phone_hmacs=(admin_hmac,), start=None, end=None, scope=BatchAccessScope(dept=dept)
            )
            assert timeline.badge.blacklisted is visible
            assert timeline.badge.blacklist_source == ("reply_optout" if visible else None)
        async with owner.connect() as connection:
            stored = (
                await connection.execute(
                    text(
                        """
                        SELECT phone_enc, phone_hmac, phone_mask, key_version
                        FROM blacklist WHERE trim(phone_hmac)=:hmac
                        """
                    ),
                    {"hmac": admin_hmac},
                )
            ).mappings().one()
            reply_enc = (
                await connection.execute(
                    text("SELECT phone_enc FROM sms_reply WHERE id=:id"),
                    {"id": admin_reply},
                )
            ).scalar_one()
        assert bytes(stored["phone_enc"]) != bytes(reply_enc)
        assert "13800138000" not in bytes(stored["phone_enc"]).decode("utf-8", "ignore")
        assert (
            crypto.decrypt_phone(
                bytes(stored["phone_enc"]),
                int(stored["key_version"]),
                str(stored["phone_hmac"]).strip(),
                table="blacklist",
            )
            == "13800138000"
        )
        assert str(stored["phone_mask"]) == "138****8000"
    finally:
        async with owner.begin() as connection:
            await connection.execute(text("DELETE FROM blacklist_hmac_alias"))
            await connection.execute(text("DELETE FROM blacklist"))
            await connection.execute(text("DELETE FROM sms_reply"))
            await connection.execute(text("DELETE FROM reply_event"))
            await connection.execute(text("DELETE FROM audit_log WHERE action='reply_optout'"))
            await connection.execute(
                text("DELETE FROM sms_batch WHERE dept IN ('研发部','平台部')")
            )
            for principal in (admin, operator):
                await connection.execute(
                    text("DELETE FROM auth_identity WHERE id=:id"),
                    {"id": principal.identity_id},
                )
                await connection.execute(
                    text("DELETE FROM user_account WHERE id=:id"),
                    {"id": principal.account_id},
                )


@pytest.mark.asyncio
async def test_optout_audit_failure_does_not_keep_a_blacklist_row(
    accept_runtime: tuple[AsyncEngine, URL],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, accept_url = accept_runtime
    crypto = make_crypto(b"k")
    admin = await _admin(owner, f"opt-fail-{uuid4().hex[:8]}")
    reply_id, phone_hmac = await _reply(owner, crypto, phone="13700137000", dept="研发部")
    repository = SqlReplyQueryRepository(_settings(accept_url), crypto)

    async def fail(_connection: object, _event: object) -> None:
        raise RuntimeError("synthetic audit failure")

    monkeypatch.setattr("app.services.blacklist_repository.insert_audit", fail)
    try:
        with correlation_scope(), pytest.raises(RuntimeError, match="synthetic"):
            await repository.optout(reply_id, dept=None, principal=admin, ip="10.0.0.8")
        assert await _blacklist_count(owner, phone_hmac) == 0
    finally:
        async with owner.begin() as connection:
            await connection.execute(text("DELETE FROM blacklist_hmac_alias"))
            await connection.execute(text("DELETE FROM blacklist"))
            await connection.execute(text("DELETE FROM sms_reply"))
            await connection.execute(text("DELETE FROM reply_event"))
            await connection.execute(text("DELETE FROM sms_batch WHERE dept='研发部'"))
            await connection.execute(
                text("DELETE FROM auth_identity WHERE id=:id"), {"id": admin.identity_id}
            )
            await connection.execute(
                text("DELETE FROM user_account WHERE id=:id"), {"id": admin.account_id}
            )


@pytest.mark.asyncio
async def test_sensitive_hit_audit_stores_integer_and_failure_leaves_no_row(
    accept_runtime: tuple[AsyncEngine, URL],
) -> None:
    owner, accept_url = accept_runtime
    store = SqlPipelineStore(_settings(accept_url))
    async with owner.begin() as connection:
        app_id = int(
            (
                await connection.execute(
                    text(
                        """
                        INSERT INTO app(
                          name,dept,api_key_hash,api_key_prefix,created_by
                        ) VALUES(
                          :name,'平台部',:api_key_hash,'12345678','integration'
                        ) RETURNING id
                        """
                    ),
                    {
                        "name": f"sens-{uuid4().hex[:12]}",
                        "api_key_hash": uuid4().hex + uuid4().hex,
                    },
                )
            ).scalar_one()
        )
    principal = ApplicationPrincipal(app_id, "sens-app", "平台部")
    async with owner.begin() as connection:
        await connection.execute(text("REVOKE INSERT ON audit_log FROM sms_accept"))
    try:
        with (
            correlation_scope(),
            audit_principal_scope(principal),
            pytest.raises(DBAPIError),
        ):
            await store.audit_sensitive_hit(principal, 4)
        async with owner.connect() as connection:
            failed = int(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT count(*) FROM audit_log
                            WHERE action='sensitive_hit' AND actor_app_id=:app_id
                            """
                        ),
                        {"app_id": app_id},
                    )
                ).scalar_one()
            )
        assert failed == 0
    finally:
        async with owner.begin() as connection:
            await connection.execute(text("GRANT INSERT ON audit_log TO sms_accept"))
    try:
        with correlation_scope(), audit_principal_scope(principal):
            await store.audit_sensitive_hit(principal, 3)
        async with owner.connect() as connection:
            row = (
                await connection.execute(
                    text(
                        """
                        SELECT jsonb_typeof(after_val->'hit_count') AS kind,
                          after_val
                        FROM audit_log
                        WHERE action='sensitive_hit' AND actor_app_id=:app_id
                        """
                    ),
                    {"app_id": app_id},
                )
            ).mappings().one()
        assert row["kind"] == "number"
        assert row["after_val"] == {"hit_count": 3}
        assert isinstance(row["after_val"]["hit_count"], int)
    finally:
        async with owner.begin() as connection:
            await connection.execute(
                text("DELETE FROM audit_log WHERE actor_app_id=:app_id"), {"app_id": app_id}
            )
            await connection.execute(text("DELETE FROM app WHERE id=:id"), {"id": app_id})


@pytest.mark.asyncio
async def test_sensitive_audit_web_principal_matches_authenticated_context(
    accept_runtime: tuple[AsyncEngine, URL],
) -> None:
    owner, accept_url = accept_runtime
    principal = await _admin(owner, f"sens-web-{uuid4().hex[:10]}")
    store = SqlPipelineStore(_settings(accept_url))
    with correlation_scope(), audit_principal_scope(principal):
        await store.audit_sensitive_hit(principal, 2)
    async with owner.connect() as connection:
        row = (await connection.execute(text("""
            SELECT actor_subject_kind,actor_account_id,actor_identity_id,
              actor_app_id,role,after_val
            FROM audit_log WHERE action='sensitive_hit' AND actor_account_id=:account
        """), {"account": principal.account_id})).mappings().one()
    assert dict(row) == {
        "actor_subject_kind": "human", "actor_account_id": principal.account_id,
        "actor_identity_id": principal.identity_id, "actor_app_id": None,
        "role": "admin", "after_val": {"hit_count": 2},
    }
