"""在隔离 PG 中改变旧批次来源，所有旧入口必须在实际动作时重新取证。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.notify.source import can_invoke, is_bridged
from app.services.batch_query import BatchAccessScope, BatchNotFound, BatchQueryService
from app.services.callback_batch_event import (
    FinishedRecoveryRejected,
    FinishedRecoveryService,
    enqueue_batch_finished,
)
from app.services.callback_repository import (
    CallbackTaskNotFound,
    SqlCallbackRepository,
    enqueue_message_report,
)
from app.services.export import ExportFilterSet
from app.services.export_repository import ExportClaim, SqlExportRepository
from app.services.resend import SqlResendRepository
from app.services.resend_eligibility import read_coverage
from app.services.uncertain_resolution import UncertainResolutionConflict
from tests.integration.test_resend_supplement_postgres import seed_legacy, service
from tests.integration.test_uncertain_approval_audit_postgres import _source
from tests.integration.uncertain_web_fixtures import (
    UNCERTAIN_WEB_POSTGRES_MARK,
    _approve,
    _system_app_id,
)
from tests.integration.uncertain_web_fixtures import env as env
from tests.integration.uncertain_web_fixtures import resend_env as resend_env

pytestmark = UNCERTAIN_WEB_POSTGRES_MARK


async def _mark(engine: Any, batch: int) -> None:
    """向旧样本注入受保护来源行，故意不补 leg 及 map，检验联表缺失时仍然隔离。"""
    app = await _system_app_id(engine)
    async with engine.begin() as c:
        await c.execute(
            text("""INSERT INTO notify_bridged_sms_batches(sms_batch_id,app_id,hard_expires_at)
            VALUES(:id,:app,clock_timestamp()+interval '1 hour')"""),
            {"id": batch, "app": app},
        )
        assert await is_bridged(c, batch)
        assert not await can_invoke(c, batch)


def _bound(service: Any, env: Any) -> Any:
    service._engine = lambda: env.engine
    return service


@pytest.mark.asyncio
async def test_filter_paging_preview_confirm_and_export(resend_env: Any) -> None:
    e = resend_env
    actor, batch, source, _ = await seed_legacy(e)
    scope = BatchAccessScope(dept="平台部")
    query = _bound(BatchQueryService(e.settings, e.crypto), e)
    export = _bound(SqlExportRepository(e.settings), e)
    resend = _bound(SqlResendRepository(e.settings), e)
    filters = ExportFilterSet(None, None, None, None, None, batch, (), scope.dept)

    async def counts(expected: int) -> None:
        result = await query.list_batches(
            scope=scope,
            category=None,
            statuses=None,
            channel=None,
            app_id=None,
            is_test=None,
            batch_no=batch,
            start=None,
            end=None,
            page=1,
            size=10,
        )
        assert (
            result["total"]
            == len(result["items"])
            == sum(result["status_counts"].values())
            == expected
        )
        items = await query.list_details(batch, scope, status=None, page=1, size=12)
        assert items["total"] == len(items["items"]) == expected * 2
        assert await export.count_rows(filters) == expected * 2
        for decrypted in (False, True):
            claim = ExportClaim(1, filters, decrypted, uuid4(), datetime.now(UTC))
            assert len([r async for r in export.rows(claim)]) == expected * 2

    await counts(1)
    assert (await query.get_batch(batch, scope))["batch_no"] == batch
    preview = await service(e).preview(batch, scope)
    async with e.engine.connect() as c:
        assert not await is_bridged(c, source)
        assert await can_invoke(c, source)
    await _mark(e.engine, source)
    await counts(0)

    async def forbidden(request: Any) -> Any:
        raise AssertionError("no send allowed")

    for call in (
        query.get_batch(batch, scope),
        resend.load(batch, scope),
        service(e).preview(batch, scope),
        service(e).confirm(batch, preview.intent_id, scope, actor=actor, accept=forbidden),
    ):
        with pytest.raises(BatchNotFound):
            await call
    assert await resend.existing_result(batch, scope, "web") is None
    async with e.engine.connect() as c:
        assert await read_coverage(c, batch, *scope.sql()) is None
        assert not await c.scalar(text("SELECT count(*) FROM outbox_event"))
        assert (
            await c.scalar(
                text("SELECT state FROM sms_resend_supplement WHERE id=:id"),
                {"id": preview.intent_id},
            )
            == "preview"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("point", ["propose", "confirm", "execute", "verify"])
async def test_unknown_proposal_confirmation_and_execution(env: Any, point: str) -> None:
    batch, chunk = await _source(env, 1)
    ops = env.service
    if point == "confirm":
        proposed = await ops.propose(chunk, "resend_new_batch", env.proposer)
    if point == "execute":
        approved = await _approve(ops, chunk, env.proposer, env.confirmer)
    await _mark(env.engine, batch)
    if point == "verify":
        current = await ops.propose(chunk, "confirm_accepted", env.proposer)
        confirmed = await ops.confirm(current.id, env.confirmer)
        assert (await ops.apply_effect(confirmed.id)).state == "closed"
    else:
        with pytest.raises(UncertainResolutionConflict):
            if point == "propose":
                await ops.propose(chunk, "resend_new_batch", env.proposer)
            if point == "confirm":
                await ops.confirm(proposed.id, env.confirmer)
            if point == "execute":
                await ops.apply_effect(approved)
    async with env.engine.connect() as c:
        assert await c.scalar(text("SELECT count(*) FROM sms_uncertain_child")) == 0
        assert (
            await c.scalar(
                text("SELECT count(*) FROM sms_batch WHERE resend_of=:id"), {"id": batch}
            )
            == 0
        )


@pytest.mark.asyncio
async def test_dead_recovery_and_final_callback_gate(resend_env: Any) -> None:
    e = resend_env
    actor, batch, source, ids = await seed_legacy(e)
    repo = _bound(SqlCallbackRepository(e.settings), e)
    nonce = uuid4().hex
    async with e.engine.begin() as c:
        app_id = await c.scalar(
            text("""INSERT INTO app(
               name,dept,api_key_hash,api_key_prefix,created_by,
            callback_url,callback_secret_enc)
        VALUES(:nonce,'synthetic',:digest,'isolated','test',
               'https://callback.invalid',:sealed) RETURNING id"""),
            dict(nonce=nonce, digest=nonce * 2, sealed=b"\x00\x01" + b"x" * 32),
        )

        async def task(state: str) -> int:
            return int(
                await c.scalar(
                    text("""INSERT INTO callback_task(
                app_id,event,batch_id,url,callback_secret_enc,
                callback_secret_key_version,status)
                VALUES(:app,'batch.finished',:batch,'https://callback.invalid',:sealed,
                  1,:state) RETURNING id"""),
                    dict(app=app_id, batch=source, sealed=b"\x00\x01" + b"x" * 32, state=state),
                )
            )

        task_id = await task("pending")
        dead = await task("dead")
        pending = await task("pending")
    async with e.engine.connect() as c:
        outbox_before = await c.scalar(text("SELECT count(*) FROM outbox_event"))
    assert task_id in await repo.due_ids()
    claim = await repo.claim(task_id)
    assert claim and await repo.acquire_authority(task_id, claim.lease_id)
    await _mark(e.engine, source)
    assert pending not in await repo.due_ids()
    assert await repo.claim(pending) is None
    assert not await repo.confirm_authority(task_id, claim.lease_id)
    assert await repo.load_material(task_id, claim.lease_id) is None
    assert not await repo.acquire_authority(task_id, claim.lease_id)
    with pytest.raises(CallbackTaskNotFound):
        await repo.manual_retry(dead, principal=actor)
    async with e.engine.begin() as c:
        with pytest.raises(FinishedRecoveryRejected) as exc:
            await FinishedRecoveryService(e.settings)._recover(c, dead, actor)
        assert exc.value.missing
        await enqueue_batch_finished(c, source)
        await enqueue_message_report(
            c, batch_id=source, message_id=ids[0], created_at=datetime.now(UTC), event_key=nonce * 2
        )
        assert (
            await c.scalar(
                text("SELECT count(*) FROM callback_task WHERE batch_id=:id"), {"id": source}
            )
            == 3
        )
        assert await c.scalar(text("SELECT count(*) FROM outbox_event")) == outbox_before
        assert not await c.scalar(
            text("SELECT count(*) FROM outbox_event WHERE event_type='callback.ready'")
        )
        assert not await c.scalar(text("SELECT count(*) FROM callback_report_event"))


@pytest.mark.asyncio
async def test_missing_view_never_assumed_old(resend_env: Any) -> None:
    e = resend_env
    _, batch, source, _ = await seed_legacy(e)
    async with e.engine.begin() as c:
        await c.execute(text("ALTER VIEW public.v_bridged_sms_batches RENAME TO isolated_missing"))
    try:
        with pytest.raises(DBAPIError):
            await service(e).preview(batch, BatchAccessScope(dept="平台部"))
        with pytest.raises(DBAPIError):
            await _bound(SqlExportRepository(e.settings), e).count_rows(
                ExportFilterSet(None, None, None, None, None, batch, (), None)
            )
        with pytest.raises(DBAPIError):
            await _bound(SqlCallbackRepository(e.settings), e).due_ids()
        with pytest.raises(DBAPIError):
            async with e.engine.begin() as c:
                await can_invoke(c, source)
    finally:
        async with e.engine.begin() as c:
            await c.execute(
                text("ALTER VIEW public.isolated_missing RENAME TO v_bridged_sms_batches")
            )
