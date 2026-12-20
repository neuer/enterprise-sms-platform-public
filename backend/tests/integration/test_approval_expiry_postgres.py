"""审批过期必须跳过忙记录，且状态、额度和告警只能一起提交。"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.services.approval_repository import SqlApprovalRepository
from app.tasks import approval as approval_task
from tests.integration.audit_fixtures import send_runtime as send_runtime

pytestmark = pytest.mark.skipif(
    not os.environ.get("SMS_ISOLATED_TEST_DATABASE"),
    reason="requires the disposable PostgreSQL gate",
)


@pytest.fixture
async def runtime(
    send_runtime: tuple[AsyncEngine, URL], monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AsyncEngine, SqlApprovalRepository]]:
    owner, send_url = send_runtime
    engine = create_async_engine(send_url)
    repository = SqlApprovalRepository()
    monkeypatch.setattr(repository, "_engine", lambda: engine)
    try:
        yield owner, repository
    finally:
        await engine.dispose()


async def _seed(owner: AsyncEngine, status: str = "pending_approval") -> tuple[int, str]:
    """在本模块的一次性数据库中创建使用旧配额回补路径的逾期 Web 申请。"""
    batch_no = uuid4().hex.translate(str.maketrans("0123456789", "abcdefabcd"))
    async with owner.begin() as connection:
        result = await connection.execute(
            text("""
                WITH batch AS (
                    INSERT INTO sms_batch(batch_no,channel,dept,display_content_enc,
                                          send_content_enc,status,quota_cost)
                    VALUES (:batch_no,'web','平台部',:ciphertext,:ciphertext,:status,5)
                    RETURNING id
                )
                INSERT INTO approval(batch_id,applicant,dept,expires_at,generation)
                SELECT id,'applicant','平台部',now()-interval '1 hour',3 FROM batch
                RETURNING id
            """),
            {"batch_no": batch_no, "ciphertext": b"encrypted", "status": status},
        )
        return int(result.scalar_one()), batch_no


async def _facts(owner: AsyncEngine, approval_id: int) -> tuple[object, ...]:
    async with owner.connect() as connection:
        result = await connection.execute(
            text("""
                SELECT p.status,b.status,p.decided_at IS NOT NULL,
                  (SELECT count(*) FROM outbox_event
                   WHERE dedup_key=concat_ws(':','approval',p.id,'expired')),
                  (SELECT count(*) FROM alert_log
                   WHERE dedup_key='approval_expired:' || trim(b.batch_no))
                FROM approval p JOIN sms_batch b ON b.id=p.batch_id
                WHERE p.id=:id
            """),
            {"id": approval_id},
        )
        return tuple(result.one())


@pytest.mark.asyncio
async def test_expiry_skips_busy_pairs_and_preserves_other_batch_states(
    runtime: tuple[AsyncEngine, SqlApprovalRepository],
) -> None:
    owner, repository = runtime
    busy_batch, _ = await _seed(owner)
    busy_approval, _ = await _seed(owner)
    other, _ = await _seed(owner, "queued")
    ready, _ = await _seed(owner)
    async with owner.begin() as holder:
        await holder.execute(
            text("SELECT b.id FROM sms_batch b JOIN approval p ON p.batch_id=b.id "
                 "WHERE p.id=:id FOR UPDATE OF b"),
            {"id": busy_batch},
        )
        await holder.execute(
            text("SELECT id FROM approval WHERE id=:id FOR UPDATE"),
            {"id": busy_approval},
        )
        done = await asyncio.wait_for(repository.expire_due(), timeout=3)
        assert [(c.approval_id, c.status, c.batch_status, c.generation) for c in done] == [
            (ready, "expired", "expired", 3),
        ]
        for pending in (busy_batch, busy_approval):
            assert await _facts(owner, pending) == ("pending", "pending_approval", False, 0, 0)
        assert await _facts(owner, ready) == ("expired", "expired", True, 1, 1)
        assert await _facts(owner, other) == ("pending", "queued", False, 0, 0)
    scans = await asyncio.gather(repository.expire_due(), repository.expire_due())
    assert sorted(c.approval_id for scan in scans for c in scan) == [busy_batch, busy_approval]
    for closed in (busy_batch, busy_approval, ready):
        assert await _facts(owner, closed) == ("expired", "expired", True, 1, 1)


@pytest.mark.asyncio
async def test_alert_failure_rolls_back_only_its_approval_and_is_retryable(
    runtime: tuple[AsyncEngine, SqlApprovalRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, repository = runtime
    retry, batch_no = await _seed(owner)
    ready, _ = await _seed(owner)
    # 在隔离库临时拒绝一个告警的 INSERT，模拟落库故障；不会向外投递。
    async with owner.begin() as connection:
        await connection.exec_driver_sql(
            f"ALTER TABLE alert_log ADD CONSTRAINT reject_one_expiry "
            f"CHECK (dedup_key <> 'approval_expired:{batch_no}')"
        )
    try:
        done = await repository.expire_due()
        assert [c.approval_id for c in done] == [ready]
        assert await _facts(owner, retry) == ("pending", "pending_approval", False, 0, 0)
        assert await _facts(owner, ready) == ("expired", "expired", True, 1, 1)
    finally:
        async with owner.begin() as connection:
            await connection.exec_driver_sql(
                "ALTER TABLE alert_log DROP CONSTRAINT reject_one_expiry"
            )
    monkeypatch.setattr(approval_task, "SqlApprovalRepository", lambda _settings: repository)
    assert await approval_task._expire() == 1
    assert await approval_task._expire() == 0
    assert await _facts(owner, retry) == ("expired", "expired", True, 1, 1)


@pytest.mark.asyncio
async def test_expiry_queues_only_configured_delivery_with_an_alert_reference(
    runtime: tuple[AsyncEngine, SqlApprovalRepository],
) -> None:
    """仅核对一次性数据库中的投递意图，不启动消费者或访问 SMTP。"""
    owner, repository = runtime
    approval_id, batch_no = await _seed(owner)
    async with owner.begin() as connection:
        await connection.execute(
            text("UPDATE sys_config SET value='mock@example.invalid' WHERE key='alert_mail_to'")
        )
    try:
        assert [c.approval_id for c in await repository.expire_due()] == [approval_id]
        assert await repository.expire_due() == []
        async with owner.connect() as connection:
            result = await connection.execute(
                text("""
                    SELECT a.id,a.channels,e.state,e.queue,e.args FROM alert_log a
                    JOIN outbox_event e ON e.aggregate_id=CAST(a.id AS text)
                      AND e.event_type='alert.delivery'
                    WHERE a.dedup_key=:key
                """),
                {"key": f"approval_expired:{batch_no}"},
            )
            alert_id, channels, state, queue, args = result.one()
            assert (channels, state, queue) == ("log-sink,smtp", "pending", "callback")
            assert args == [alert_id, "smtp"]
    finally:
        async with owner.begin() as connection:
            await connection.execute(
                text("UPDATE sys_config SET value='' WHERE key='alert_mail_to'")
            )
