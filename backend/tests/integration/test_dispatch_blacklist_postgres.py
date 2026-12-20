"""下发前黑名单走真实 SQL。不调用厂商，也不把 Redis 当唯一计数。"""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.services.dispatch_blacklist import (
    DispatchAction,
    _release_excluded,
    decide_dispatch,
    lock_blacklist_subjects,
)
from app.services.freq import FrequencyLimits
from app.services.usage_ledger import (
    FrequencyDecisionItem,
    UsageReservationConflict,
    commit_usage_reservation,
    shanghai_day,
)
from app.tasks.send import ChunkPayload
from tests.integration.pipeline_postgres_fixtures import BoundLedger, transaction_ledger
from tests.integration.pipeline_postgres_fixtures import (
    insert_dispatch_app as _insert_app,
)
from tests.integration.pipeline_postgres_fixtures import (
    prepare_partitioned_db as _prepare,
)
from tests.integration.pipeline_postgres_fixtures import (
    seed_dispatch_batch as _seed,
)
from tests.support.crypto_fixtures import make_crypto, make_rotated_crypto

pytestmark = pytest.mark.skipif(
    "OUTBOX_POSTGRES_DSN" not in os.environ,
    reason="requires isolated migrated PostgreSQL",
)


def _chunk(chunk_id: int, *, category: str, status: str = "pending") -> ChunkPayload:
    return ChunkPayload(
        chunk_id=chunk_id,
        batch_id=1,
        custom_id="c" * 32,
        phones=(),
        content="通知",
        template_id="",
        sign_name="",
        category=category,
        status=status,
    )


async def _blacklist(connection: Any, phone: str, *, rotated: bool = False) -> str:
    crypto = make_rotated_crypto(b"k", b"n") if rotated else make_crypto(b"k")
    protected = crypto.protect_phone(phone, table="blacklist")
    await connection.execute(
        text(
            """
            INSERT INTO blacklist(
              phone_hmac,phone_enc,phone_mask,key_version,source,created_by
            ) VALUES(:hmac,:enc,:mask,:version,'manual','test')
            """
        ),
        {
            "hmac": protected.phone_hmac,
            "enc": protected.phone_enc,
            "mask": protected.phone_mask,
            "version": protected.key_version,
        },
    )
    await connection.execute(
        text(
            """
            INSERT INTO blacklist_hmac_alias(
              blacklist_digest,hmac_key_version,hmac_digest
            ) VALUES(:hmac,:version,:hmac)
            """
        ),
        {
            "hmac": protected.phone_hmac,
            "version": protected.key_version if rotated else int(protected.key_version) + 1,
        },
    )
    return protected.phone_hmac


async def _cleanup(
    engine: Any,
    *,
    app_id: int | None,
    batch_ids: list[int],
    hmacs: list[str],
) -> None:
    async with engine.begin() as connection:
        if batch_ids:
            await connection.execute(
                text(
                    """
                    DELETE FROM outbox_event
                    WHERE aggregate_id IN (
                      SELECT usage_reservation_id::text FROM sms_batch
                      WHERE id=ANY(:ids) AND usage_reservation_id IS NOT NULL
                    )
                    """
                ),
                {"ids": batch_ids},
            )
            await connection.execute(
                text("DELETE FROM sms_dispatch_exclusion WHERE batch_id=ANY(:ids)"),
                {"ids": batch_ids},
            )
            await connection.execute(
                text(
                    "DELETE FROM audit_log WHERE object_id IN "
                    "(SELECT trim(batch_no) FROM sms_batch WHERE id=ANY(:ids))"
                ),
                {"ids": batch_ids},
            )
            await connection.execute(
                text("DELETE FROM sms_message WHERE batch_id=ANY(:ids)"),
                {"ids": batch_ids},
            )
            await connection.execute(
                text("DELETE FROM usage_chunk_allocation WHERE batch_id=ANY(:ids)"),
                {"ids": batch_ids},
            )
            await connection.execute(
                text("DELETE FROM sms_chunk WHERE batch_id=ANY(:ids)"),
                {"ids": batch_ids},
            )
            reservations = await connection.execute(
                text(
                    """
                    SELECT usage_reservation_id FROM sms_batch
                    WHERE id=ANY(:ids) AND usage_reservation_id IS NOT NULL
                    """
                ),
                {"ids": batch_ids},
            )
            reservation_ids = [value for value in reservations.scalars()]
            await connection.execute(
                text("DELETE FROM sms_batch WHERE id=ANY(:ids)"),
                {"ids": batch_ids},
            )
            if reservation_ids:
                await connection.execute(
                    text(
                        """
                        DELETE FROM usage_projection
                        WHERE dimension_key IN (
                          SELECT projection_key FROM usage_quota_entry
                          WHERE reservation_id=ANY(:ids)
                        )
                        """
                    ),
                    {"ids": reservation_ids},
                )
                await connection.execute(
                    text("DELETE FROM usage_quota_entry WHERE reservation_id=ANY(:ids)"),
                    {"ids": reservation_ids},
                )
                await connection.execute(
                    text("DELETE FROM usage_reservation WHERE id=ANY(:ids)"),
                    {"ids": reservation_ids},
                )
        if app_id is not None:
            await connection.execute(text("DELETE FROM app WHERE id=:id"), {"id": app_id})
        if hmacs:
            await connection.execute(
                text("DELETE FROM blacklist_hmac_alias WHERE blacklist_digest=ANY(:hmacs)"),
                {"hmacs": hmacs},
            )
            await connection.execute(
                text("DELETE FROM blacklist WHERE phone_hmac=ANY(:hmacs)"),
                {"hmacs": hmacs},
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("match", ["original", "rotated", "canonical_only", "old_alias"])
async def test_notice_recheck_releases_only_the_unsent_number_once(match: str) -> None:
    crypto = (
        make_rotated_crypto(b"k", b"n")
        if match in {"rotated", "canonical_only"}
        else make_crypto(b"k")
    )
    engine = create_async_engine(make_url(os.environ["OUTBOX_POSTGRES_DSN"]))
    app_id = None
    batch_ids: list[int] = []
    hmacs: list[str] = []
    try:
        await _prepare(engine)
        nonce = uuid4().hex
        async with engine.begin() as connection:
            app_id = await _insert_app(connection, nonce, blacklist_check=True)
            blocked = "13800138001"
            owner = await _blacklist(connection, blocked, rotated=match != "original")
            hmacs.append(owner)
            if match == "canonical_only":
                await connection.execute(
                    text("DELETE FROM blacklist_hmac_alias WHERE blacklist_digest=:owner"),
                    {"owner": owner},
                )
            elif match == "old_alias":
                await connection.execute(
                    text(
                        "INSERT INTO blacklist_hmac_alias("
                        "blacklist_digest,hmac_key_version,hmac_digest) VALUES(:owner,1,:digest)"
                    ),
                    {"owner": owner, "digest": crypto.phone_hmac(blocked)},
                )
            batch_id, chunk_id, batch_no = await _seed(
                connection,
                app_id=app_id,
                category="notice",
                status="pending",
                phones=["13800138000", blocked],
                reservation=True,
            )
            batch_ids.append(batch_id)
        async with engine.begin() as connection:
            first = await decide_dispatch(connection, crypto, _chunk(chunk_id, category="notice"))
        assert first.action is DispatchAction.SEND
        assert first.excluded_count == 1
        assert len(first.eligible_phones) == 1
        assert first.eligible_phones[0] == "13800138000"
        async with engine.begin() as connection:
            amount = int(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT amount FROM usage_quota_entry e
                            JOIN sms_batch b ON b.usage_reservation_id=e.reservation_id
                            WHERE b.id=:batch_id
                            """
                        ),
                        {"batch_id": batch_id},
                    )
                ).scalar_one()
            )
            statuses = [
                str(value)
                for value in (
                    await connection.execute(
                        text("SELECT status FROM sms_message WHERE batch_id=:id ORDER BY id"),
                        {"id": batch_id},
                    )
                ).scalars()
            ]
            exclusions = int(
                (
                    await connection.execute(
                        text("SELECT count(*) FROM sms_dispatch_exclusion WHERE batch_id=:id"),
                        {"id": batch_id},
                    )
                ).scalar_one()
            )
            audit_count = int(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT count(*) FROM audit_log
                            WHERE action='dispatch_excluded' AND object_id=:batch_no
                            """
                        ),
                        {"batch_no": batch_no},
                    )
                ).scalar_one()
            )
        assert amount == 1
        assert statuses == ["pending", "other"]
        assert exclusions == 1
        assert audit_count == 1
        async with engine.begin() as connection:
            second = await decide_dispatch(connection, crypto, _chunk(chunk_id, category="notice"))
            amount_again = int(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT amount FROM usage_quota_entry e
                            JOIN sms_batch b ON b.usage_reservation_id=e.reservation_id
                            WHERE b.id=:batch_id
                            """
                        ),
                        {"batch_id": batch_id},
                    )
                ).scalar_one()
            )
        assert second.excluded_count == 0
        assert second.eligible_phones == ("13800138000",)
        assert amount_again == 1
    finally:
        await _cleanup(engine, app_id=app_id, batch_ids=batch_ids, hmacs=hmacs)
        await engine.dispose()


async def _notice_with_usage(
    connection: Any, phones: list[str], blocked: int
) -> tuple[ChunkPayload, UUID, BoundLedger]:
    """构造同一事务内可回滚的真实通知配额、分片分摊及轮换后的黑名单。"""
    app_id = await _insert_app(connection, uuid4().hex, blacklist_check=True)
    batch, chunk, _ = await _seed(
        connection,
        app_id=app_id,
        category="notice",
        status="pending",
        phones=phones,
        reservation=False,
    )
    crypto = make_crypto(b"k")
    for phone in phones[:blocked]:
        await _blacklist(connection, phone, rotated=True)
    now = datetime.now(UTC)
    day, _, expires = shanghai_day(now)
    ledger = transaction_ledger(connection, now)
    reservation = await ledger.start_reservation(
        request_key=f"acceptance:{uuid4()}", app_id=app_id, dept="平台部", category="notice"
    )
    rid = reservation.reservation_id
    accepted = await ledger.allow_frequency_many(
        rid,
        "notice",
        app_id=app_id,
        items=[
            FrequencyDecisionItem(crypto.phone_hmac(p), crypto.hmac_candidates(p)) for p in phones
        ],
        limits=FrequencyLimits(1, 10),
    )
    assert all(accepted) and len(accepted) == len(phones)
    await ledger.reserve_quota(
        rid,
        app_id=app_id,
        dept="平台部",
        category="notice",
        date_key=day,
        cost=2 * len(phones),
        app_limit=0,
        dept_limit=0,
        expires_at=expires,
    )
    await connection.execute(
        text("UPDATE sms_batch SET usage_reservation_id=:id,segments=2 WHERE id=:batch"),
        {"id": rid, "batch": batch},
    )
    await commit_usage_reservation(connection, reservation_id=rid, batch_id=batch)
    await connection.execute(
        text(
            "INSERT INTO usage_chunk_allocation "
            "(chunk_id,batch_id,reservation_id,recipient_count,segment_count) "
            "VALUES (:chunk,:batch,:id,:total,:cost)"
        ),
        {"chunk": chunk, "batch": batch, "id": rid, "total": len(phones), "cost": 2 * len(phones)},
    )
    payload = replace(
        _chunk(chunk, category="notice"), batch_id=batch, content="通知" * 34, sign_name="【平台】"
    )
    return payload, rid, ledger


@pytest.mark.parametrize("blocked", [1, 31, 32])
async def test_dispatch_releases_bulk_recipients_once_in_bounded_sql(blocked: int) -> None:
    engine = create_async_engine(make_url(os.environ["OUTBOX_POSTGRES_DSN"]))
    try:
        await _prepare(engine)
        async with engine.connect() as connection:
            phones = [f"16{i:09d}" for i in range(32)]
            chunk, rid, ledger = await _notice_with_usage(connection, phones, blocked)
            crypto = make_rotated_crypto(b"k", b"n")
            queries: list[str] = []

            def record(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
                queries.append(sql)

            event.listen(connection.sync_connection, "before_cursor_execute", record)
            try:
                result = await decide_dispatch(connection, crypto, chunk)
            finally:
                event.remove(connection.sync_connection, "before_cursor_execute", record)
            remaining = len(phones) - blocked
            assert result.eligible_phones == tuple(phones[blocked:])
            assert result.excluded_count == blocked
            assert result.action == (DispatchAction.SEND if remaining else DispatchAction.EMPTY)
            again = await decide_dispatch(connection, crypto, chunk)
            assert again.excluded_count == 0
            await ledger.publish_projection(rid)
            quota = await connection.execute(
                text(
                    "SELECT projection_key,amount FROM usage_quota_entry WHERE reservation_id=:id"
                ),
                {"id": rid},
            )
            amounts = quota.all()
            assert len(amounts) == 3
            for key, amount in amounts:
                assert amount == int(await ledger.redis.get(key)) == 2 * remaining
            counts = await connection.execute(
                text(
                    "SELECT projection_key,counted FROM usage_frequency_entry "
                    "WHERE reservation_id=:id"
                ),
                {"id": rid},
            )
            assert counts.all() == []  # 通知计配额，不产生号码频控
            allocation = await connection.execute(
                text(
                    "SELECT recipient_count,segment_count FROM usage_chunk_allocation "
                    "WHERE chunk_id=:id"
                ),
                {"id": chunk.chunk_id},
            )
            assert allocation.one() == (remaining, 2 * remaining)
            assert (
                await connection.scalar(
                    text(
                        "SELECT count(*) FROM outbox_event WHERE aggregate_id=:id "
                        "AND event_type='usage.projection'"
                    ),
                    {"id": str(rid)},
                )
                == 1
            )
            assert len(queries) <= 28
    finally:
        await engine.dispose()


async def test_missing_projection_rolls_back_entire_dispatch_exclusion() -> None:
    """配额投影缺失时，整批复核不得留下部分剔除、退款或投递事件。"""
    engine = create_async_engine(make_url(os.environ["OUTBOX_POSTGRES_DSN"]), hide_parameters=True)
    try:
        await _prepare(engine)
        async with engine.connect() as connection:
            phones = [f"16{i:09d}" for i in range(5)]
            chunk, rid, _ = await _notice_with_usage(connection, phones, len(phones))
            await connection.execute(
                text(
                    "DELETE FROM usage_projection WHERE dimension_key=("
                    "SELECT projection_key FROM usage_quota_entry "
                    "WHERE reservation_id=:id LIMIT 1)"
                ),
                {"id": rid},
            )
            with pytest.raises(UsageReservationConflict, match="projection batch"):
                async with connection.begin_nested():
                    await decide_dispatch(connection, make_rotated_crypto(b"k", b"n"), chunk)
            result = await connection.execute(
                text(
                    """
                    SELECT
                      (SELECT count(*) FROM sms_message WHERE batch_id=:b AND status='pending'),
                      (SELECT count(*) FROM sms_dispatch_exclusion WHERE batch_id=:b),
                      (SELECT count(*) FROM usage_frequency_entry
                       WHERE reservation_id=:r AND counted),
                      (SELECT sum(amount) FROM usage_quota_entry WHERE reservation_id=:r),
                      (SELECT segment_count FROM usage_chunk_allocation WHERE chunk_id=:c),
                      (SELECT count(*) FROM outbox_event WHERE aggregate_id=:key)
                    """
                ),
                {"b": chunk.batch_id, "r": rid, "c": chunk.chunk_id, "key": str(rid)},
            )
            assert result.one() == (5, 0, 0, 30, 10, 0)
    finally:
        await engine.dispose()


async def test_partial_release_skips_only_missing_expired_frequency() -> None:
    """验证部分回补的两种频控窗口，不复活已清理的旧频控投影。"""
    engine = create_async_engine(make_url(os.environ["OUTBOX_POSTGRES_DSN"]), hide_parameters=True)
    try:
        await _prepare(engine)
        async with engine.connect() as connection:
            app_id = await _insert_app(connection, uuid4().hex, blacklist_check=True)
            ledger = transaction_ledger(connection, datetime.now(UTC))
            reservation = await ledger.start_reservation(
                request_key=f"acceptance:{uuid4()}", app_id=app_id, dept="平台部", category="verify"
            )
            rid = reservation.reservation_id
            crypto = make_crypto(b"k")
            phones = [f"16{i:09d}" for i in range(3)]
            digests = [crypto.phone_hmac(phone) for phone in phones]
            assert await ledger.allow_frequency_many(
                rid,
                "verify",
                app_id=app_id,
                items=[FrequencyDecisionItem(d, {1: d}) for d in digests],
                limits=FrequencyLimits(1, 10),
            ) == [True, True, True]
            removed_key = await connection.scalar(
                text(
                    """
                    WITH expired AS (
                      UPDATE usage_frequency_entry e SET expires_at=now()-interval '1 day'
                      FROM usage_frequency_alias a
                      WHERE e.reservation_id=:r AND e.subject_id=a.subject_id
                        AND a.phone_hmac=:digest AND e.window_kind='day'
                      RETURNING e.projection_key
                    )
                    DELETE FROM usage_projection USING expired
                    WHERE dimension_key=expired.projection_key RETURNING dimension_key
                    """
                ),
                {"r": rid, "digest": digests[0]},
            )
            assert removed_key
            assert await _release_excluded(
                connection, reservation_id=rid, phone_hmacs=digests[:2], segments=2
            )
            assert not await _release_excluded(
                connection, reservation_id=rid, phone_hmacs=digests[:2], segments=2
            )
            summary = await connection.execute(
                text(
                    """
                    SELECT
                      (SELECT count(*) FROM usage_projection WHERE dimension_key=:key),
                      (SELECT count(*) FROM usage_frequency_entry
                       WHERE reservation_id=:r AND counted),
                      (SELECT count(*) FROM usage_quota_entry WHERE reservation_id=:r)
                    """
                ),
                {"key": removed_key, "r": rid},
            )
            assert summary.one() == (0, 2, 0)
    finally:
        await engine.dispose()


async def test_two_chunks_excluding_concurrently_settle_the_same_batch() -> None:
    """让第二个分片等在批次行锁上，验证它会看到第一个分片刚提交的剔除。"""
    engine = create_async_engine(make_url(os.environ["OUTBOX_POSTGRES_DSN"]), hide_parameters=True)
    crypto = make_crypto(b"k")
    app_id = None
    batch_ids: list[int] = []
    hmacs: list[str] = []
    try:
        await _prepare(engine)
        async with engine.begin() as connection:
            app_id = await _insert_app(connection, uuid4().hex, blacklist_check=True)
            phones = [f"17{i:09d}" for i in range(4)]
            batch, first, _ = await _seed(
                connection,
                app_id=app_id,
                category="notice",
                status="pending",
                phones=phones,
                reservation=False,
            )
            batch_ids.append(batch)
            for phone in phones[::2]:
                hmacs.append(await _blacklist(connection, phone))
            second = int(
                await connection.scalar(
                    text(
                        "INSERT INTO sms_chunk(batch_id,chunk_no,custom_id,phone_count,status) "
                        "VALUES(:b,2,:key,2,'pending') RETURNING id"
                    ),
                    {"b": batch, "key": uuid4().hex},
                )
            )
            await connection.execute(
                text("UPDATE sms_chunk SET phone_count=2 WHERE id=:c"), {"c": first}
            )
            await connection.execute(
                text(
                    "UPDATE sms_message SET chunk_id=:c WHERE batch_id=:b "
                    "AND phone_hmac=ANY(:digests)"
                ),
                {"b": batch, "c": second, "digests": [crypto.phone_hmac(p) for p in phones[2:]]},
            )

        async with engine.begin() as waiter:
            pid = await waiter.scalar(text("SELECT pg_backend_pid()"))
            async with asyncio.TaskGroup() as group, engine.begin() as holder:
                one = await decide_dispatch(holder, crypto, _chunk(first, category="notice"))
                assert one.eligible_phones == (phones[1],)
                two = group.create_task(
                    decide_dispatch(waiter, crypto, _chunk(second, category="notice"))
                )
                async with asyncio.timeout(5):
                    while not await holder.scalar(
                        text("SELECT pg_backend_pid()=ANY(pg_blocking_pids(:pid))"),
                        {"pid": pid},
                    ):
                        assert not two.done()
                        await asyncio.sleep(0.01)
            assert two.result().eligible_phones == (phones[3],)
            summary = await waiter.execute(
                text(
                    "SELECT active_message_count, "
                    "(SELECT count(*) FROM sms_message WHERE batch_id=:b AND status='pending') "
                    "FROM sms_batch WHERE id=:b"
                ),
                {"b": batch},
            )
            assert summary.one() == (2, 2)
    finally:
        await _cleanup(engine, app_id=app_id, batch_ids=batch_ids, hmacs=hmacs)
        await engine.dispose()


@pytest.mark.asyncio
async def test_recheck_matches_the_locked_batch_and_complete_message_key() -> None:
    """创建时间不同的同 ID 记录及其他批次不可互相剔除或授权。"""

    engine = create_async_engine(make_url(os.environ["OUTBOX_POSTGRES_DSN"]))
    try:
        await _prepare(engine)
        async with engine.connect() as connection:
            app_id = await _insert_app(connection, uuid4().hex, blacklist_check=True)
            blocked, allowed, unrelated = (f"15{n:09d}" for n in (1, 2, 3))
            await _blacklist(connection, blocked)
            batch_id, chunk_id, _ = await _seed(
                connection,
                app_id=app_id,
                category="notice",
                status="pending",
                phones=[allowed, blocked],
                reservation=True,
            )
            other_id, _, _ = await _seed(
                connection,
                app_id=app_id,
                category="notice",
                status="pending",
                phones=[unrelated],
                reservation=False,
            )
            await connection.execute(
                text(
                    """
                    UPDATE sms_message SET
                      id=(SELECT min(id) FROM sms_message WHERE batch_id=:batch),
                      created_at=created_at+interval '1 second'
                    WHERE batch_id=:batch
                      AND id=(SELECT max(id) FROM sms_message WHERE batch_id=:batch)
                    """
                ),
                {"batch": batch_id},
            )
            await connection.execute(
                text("UPDATE sms_message SET chunk_id=:chunk WHERE batch_id=:other"),
                {"chunk": chunk_id, "other": other_id},
            )
            decision = await decide_dispatch(
                connection, make_crypto(b"k"), _chunk(chunk_id, category="notice")
            )
            assert decision.excluded_count == 1
            assert len(decision.eligible_phones) == 1
            assert decision.eligible_phones[0] == allowed
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_submitted_and_verify_do_not_release() -> None:
    engine = create_async_engine(make_url(os.environ["OUTBOX_POSTGRES_DSN"]))
    app_id = None
    batch_ids: list[int] = []
    hmacs: list[str] = []
    try:
        await _prepare(engine)
        nonce = uuid4().hex
        async with engine.begin() as connection:
            app_id = await _insert_app(connection, nonce, blacklist_check=False)
            hmacs.append(await _blacklist(connection, "13800138009"))
            verify_batch, verify_chunk, _batch_no = await _seed(
                connection,
                app_id=app_id,
                category="verify",
                status="pending",
                phones=["13800138009"],
                reservation=True,
            )
            submitted_batch, submitted_chunk, _submitted_no = await _seed(
                connection,
                app_id=app_id,
                category="notice",
                status="submitted",
                phones=["13800138009"],
                reservation=True,
            )
            batch_ids.extend([verify_batch, submitted_batch])
        async with engine.begin() as connection:
            verify = await decide_dispatch(
                connection, make_crypto(b"k"), _chunk(verify_chunk, category="verify")
            )
            frozen = await decide_dispatch(
                connection,
                make_crypto(b"k"),
                _chunk(submitted_chunk, category="notice", status="submitted"),
            )
        assert verify.action is DispatchAction.SEND
        assert verify.excluded_count == 0
        assert verify.eligible_phones == ("13800138009",)
        assert frozen.action is DispatchAction.FROZEN
        assert frozen.eligible_phones == ()
        async with engine.begin() as connection:
            amounts = [
                int(value)
                for value in (
                    await connection.execute(
                        text(
                            """
                            SELECT amount FROM usage_quota_entry e
                            JOIN sms_batch b ON b.usage_reservation_id=e.reservation_id
                            WHERE b.id=ANY(:ids) ORDER BY b.id
                            """
                        ),
                        {"ids": batch_ids},
                    )
                ).scalars()
            ]
        assert amounts == [1, 1]
    finally:
        await _cleanup(engine, app_id=app_id, batch_ids=batch_ids, hmacs=hmacs)
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("bulk", [False, True])
async def test_subject_lock_blocks_until_the_holder_commits(bulk: bool) -> None:
    engine = create_async_engine(make_url(os.environ["OUTBOX_POSTGRES_DSN"]), hide_parameters=True)
    digest = "ab" * 32
    subjects = [digest, *(f"{index:064x}" for index in range(49_999))] if bulk else [digest]
    try:
        async with engine.begin() as holder:
            await lock_blacklist_subjects(holder, subjects)
            if bulk:
                locks = await holder.scalar(
                    text(
                        "SELECT count(*) FROM pg_locks WHERE pid=pg_backend_pid() "
                        "AND locktype='advisory'"
                    )
                )
                assert locks == 1
            else:
                async with engine.begin() as other:
                    await asyncio.wait_for(lock_blacklist_subjects(other, ["cd" * 32]), 2)
            with pytest.raises(TimeoutError):
                async with engine.begin() as waiter:
                    await asyncio.wait_for(lock_blacklist_subjects(waiter, [digest]), 0.2)
        async with engine.begin() as after:
            await asyncio.wait_for(lock_blacklist_subjects(after, [digest]), 2)
    finally:
        await engine.dispose()
