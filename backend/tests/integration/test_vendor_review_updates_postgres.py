"""在实际 sms_send 权限及审计约束下验证厂商审核结果批量同步。"""

from __future__ import annotations

import asyncio
import os
from typing import Literal
from uuid import uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.correlation import correlation_scope
from app.services.sign_repository import SqlSignRepository
from app.services.template_repository import SqlTemplateRepository
from app.services.vendor_review import VendorStateUpdate
from app.settings import get_settings
from tests.integration.audit_fixtures import send_runtime as send_runtime

pytestmark = pytest.mark.skipif(
    not os.environ.get("SMS_ISOLATED_TEST_DATABASE"),
    reason="requires the disposable PostgreSQL gate",
)

Kind = Literal["sign", "template"]


async def _seed(
    owner: AsyncEngine, kind: Kind, count: int, start: int,
) -> list[tuple[int, str, int]]:
    """生成合成待审记录，保留收到厂商结果之前的版本快照。"""
    insert = (
        """
        INSERT INTO sms_sign(name,vendor_sign_id,created_by)
        SELECT 'sync-' || n,CAST(n AS text),'mock'
        FROM generate_series(CAST(:lo AS int),CAST(:hi AS int)) n
        RETURNING id,vendor_sign_id,xmin::text::bigint
        """
        if kind == "sign" else
        """
        INSERT INTO sms_template(name_enc,content_enc,dept,vendor_template_id,
                                 vendor_state,created_by)
        SELECT 'masked','encrypted','平台部',CAST(n AS text),'pending','mock'
        FROM generate_series(CAST(:lo AS int),CAST(:hi AS int)) n
        RETURNING id,vendor_template_id,xmin::text::bigint
        """
    )
    async with owner.begin() as connection:
        result = await connection.execute(
            text(insert),
            {"lo": start, "hi": start + count - 1},
        )
        return sorted((int(i), str(vendor), int(version)) for i, vendor, version in result)


def _repository(
    engine: AsyncEngine, kind: Kind, monkeypatch: pytest.MonkeyPatch,
) -> SqlSignRepository | SqlTemplateRepository:
    settings = get_settings().model_copy(update={"audit_producer_domain": "realtime"})
    monkeypatch.setattr("app.settings.get_settings", lambda: settings)
    repo = SqlSignRepository() if kind == "sign" else SqlTemplateRepository()
    monkeypatch.setattr(repo, "_engine", lambda: engine)
    return repo


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["sign", "template"])
async def test_sync_changes_only_matching_versions_with_bounded_round_trips(
    send_runtime: tuple[AsyncEngine, URL], monkeypatch: pytest.MonkeyPatch, kind: Kind,
) -> None:
    owner, url = send_runtime
    rows = await _seed(owner, kind, 27, 31000)
    expected = {i for i, _, _ in rows[3:]}
    engine = create_async_engine(url)
    repository = _repository(engine, kind, monkeypatch)
    calls = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def count_statements(*_args: object) -> None:
        nonlocal calls
        calls += 1

    # 一行改绑，一行原 ID 有新版本，一行未变化，均不得产生新审计。
    async with owner.begin() as connection:
        await connection.execute(
            text(f"UPDATE sms_{kind} SET vendor_{kind}_id='43000' WHERE id=:id"),
            {"id": rows[0][0]},
        )
        await connection.execute(
            text(f"UPDATE sms_{kind} SET vendor_state='approved' WHERE id=:id"),
            {"id": rows[1][0]},
        )
    digits = "1" + "2" * 10
    updates: list[VendorStateUpdate] = [
        (i, vendor, version, "pending" if i == rows[2][0] else "rejected", "回复" + digits)
        for i, vendor, version in reversed(rows)
    ]
    try:
        with correlation_scope() as correlation_id:
            assert await repository.apply_states(updates) == len(expected)
            first_calls = calls
            assert await repository.apply_states(updates) == 0
        async with owner.connect() as connection:
            stored = await connection.execute(
                text(f"SELECT id,vendor_state,vendor_reject_reason FROM sms_{kind} "
                     "WHERE id=ANY(CAST(:ids AS bigint[]))"),
                {"ids": [i for i, _, _ in rows]},
            )
            results = {i: (state, reason) for i, state, reason in stored}
            assert results[rows[0][0]] == results[rows[2][0]] == ("pending", None)
            assert results[rows[1][0]] == ("approved", None)
            assert all(results[i] == ("rejected", "回复" + "*" * 11) for i in expected)
            audits = (await connection.execute(
                text("""
                    SELECT object_id,after_val FROM audit_log
                    WHERE correlation_id=:correlation AND actor='vendor-state-sync'
                      AND actor_subject_kind='system' AND action=:action AND object_type=:kind
                """),
                {"correlation": correlation_id, "action": f"{kind}_sync", "kind": kind},
            )).all()
        assert len(audits) == len(expected)
        assert {int(ident) for ident, _ in audits} == expected
        assert all(after == {"vendor_state": "rejected"} for _, after in audits)
        assert first_calls <= 4
        assert calls - first_calls == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["sign", "template"])
async def test_opposite_order_syncs_keep_one_effect_and_one_audit_per_row(
    send_runtime: tuple[AsyncEngine, URL], monkeypatch: pytest.MonkeyPatch, kind: Kind,
) -> None:
    owner, url = send_runtime
    engine = create_async_engine(url)
    repository = _repository(engine, kind, monkeypatch)
    rows = await _seed(owner, kind, 8, 32000)
    correlation_id = uuid4()

    async def apply(order: list[tuple[int, str, int]], state: str) -> int:
        with correlation_scope(correlation_id):
            return await repository.apply_states([(i, v, x, state, None) for i, v, x in order])

    try:
        counts = await asyncio.gather(
            apply(rows, "approved"), apply(rows[::-1], "rejected")
        )
        assert sorted(counts) == [0, len(rows)]
        async with owner.connect() as connection:
            result = await connection.execute(
                text("""
                    SELECT count(*), count(DISTINCT object_id), count(DISTINCT after_val)
                    FROM audit_log WHERE correlation_id=:correlation
                """),
                {"correlation": correlation_id},
            )
            assert tuple(result.one()) == (len(rows), len(rows), 1)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["sign", "template"])
async def test_audit_failure_rolls_back_every_state_in_the_batch(
    send_runtime: tuple[AsyncEngine, URL], monkeypatch: pytest.MonkeyPatch, kind: Kind,
) -> None:
    """模拟系统审计签名缺失，验证状态与审计没有部分提交。"""
    owner, url = send_runtime
    engine = create_async_engine(url)
    repository = _repository(engine, kind, monkeypatch)
    rows = await _seed(owner, kind, 3, 33000)
    monkeypatch.setattr("app.core.runtime_resources._audit_context_key", lambda _name: None)
    try:
        with correlation_scope() as correlation_id, pytest.raises(
            IntegrityError, match="system audit context signature is invalid"
        ):
            await repository.apply_states([(i, v, x, "approved", None) for i, v, x in rows])
        async with owner.connect() as connection:
            result = await connection.execute(
                text(f"SELECT vendor_state FROM sms_{kind} WHERE id=ANY(CAST(:ids AS bigint[]))"),
                {"ids": [i for i, _, _ in rows]},
            )
            assert result.scalars().all() == ["pending"] * len(rows)
            assert not await connection.scalar(
                text("SELECT count(*) FROM audit_log WHERE correlation_id=:correlation"),
                {"correlation": correlation_id},
            )
    finally:
        await engine.dispose()
