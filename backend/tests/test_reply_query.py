from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from app.core.auth.accounts import SecurityPrincipal
from app.services.crypto import EncryptionContext
from app.services.reply_query import (
    ReplyNotFound,
    ReplyPage,
    ReplyQueryService,
    SqlReplyQueryRepository,
)
from tests.support.crypto_fixtures import make_rotated_crypto
from tests.support.fake_db import FakeConnection, FakeEngine, FakeResult

PRINCIPAL = SecurityPrincipal(2, 12, "operator01", "研发部", "operator")


def protected_reply(event_key: str, content: str) -> bytes:
    return make_rotated_crypto().encrypt_bound_packed_text(
        content,
        EncryptionContext(
            domain="reply-content",
            table="reply_event",
            column="content_enc",
            object_id=event_key,
        ),
    )


class FakeRepository:
    def __init__(self, *, found: bool = True) -> None:
        self.found = found
        self.list_calls: list[dict[str, Any]] = []
        self.optout_calls: list[dict[str, Any]] = []

    async def list_page(self, **values: Any) -> ReplyPage:
        self.list_calls.append(values)
        return ReplyPage(0, ())

    async def optout(self, reply_id: int, **values: Any) -> bool:
        self.optout_calls.append({"reply_id": reply_id, **values})
        return self.found


class FakeCache:
    def __init__(self) -> None:
        self.invalidations = 0

    async def invalidate(self) -> None:
        self.invalidations += 1

    async def mutate(self, callback: Any) -> bool:
        await self.invalidate()
        try:
            return bool(await callback())
        finally:
            await self.invalidate()


@pytest.mark.asyncio
async def test_phone_filter_becomes_all_hmac_candidates_before_repository() -> None:
    repository = FakeRepository()
    service = ReplyQueryService(repository, FakeCache(), make_rotated_crypto())

    await service.list_page(
        phone="13800138000",
        start=datetime.fromisoformat("2026-07-01T00:00:00+08:00"),
        end=datetime.fromisoformat("2026-07-31T23:59:59+08:00"),
        page=2,
        dept="研发部",
    )

    call = repository.list_calls[0]
    assert len(call["phone_hmacs"]) == 2
    assert "13800138000" not in str(call)
    assert call["dept"] == "研发部"
    assert call["page"] == 2


@pytest.mark.asyncio
async def test_naive_query_time_is_rejected() -> None:
    service = ReplyQueryService(FakeRepository(), FakeCache(), make_rotated_crypto())
    with pytest.raises(ValueError, match="timezone"):
        await service.list_page(
            phone=None,
            start=datetime(2026, 7, 1),
            end=None,
            page=1,
            dept=None,
        )


@pytest.mark.asyncio
async def test_optout_invalidates_cache_before_and_after_and_missing_raises() -> None:
    cache = FakeCache()
    repository = FakeRepository(found=False)
    service = ReplyQueryService(repository, cache, make_rotated_crypto())

    with pytest.raises(ReplyNotFound):
        await service.optout(
            4,
            dept="研发部",
            principal=PRINCIPAL,
            ip="10.0.0.8",
        )

    assert cache.invalidations == 2
    assert repository.optout_calls == [
        {
            "reply_id": 4,
            "dept": "研发部",
            "principal": PRINCIPAL,
            "ip": "10.0.0.8",
        }
    ]


def bind(repository: SqlReplyQueryRepository, connection: FakeConnection) -> None:
    repository._engine = lambda: FakeEngine(connection)  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_sql_query_filters_hmac_time_department_and_returns_mask_only() -> None:
    repository = SqlReplyQueryRepository(crypto=make_rotated_crypto())
    moment = datetime.fromisoformat("2026-07-12T08:00:00+08:00")
    connection = FakeConnection(
        [
            FakeResult(scalar=1),
            FakeResult(
                rows=[
                    {
                        "id": 5,
                        "phone_mask": "138****8000",
                        "event_key": "e" * 64,
                        "content_enc": protected_reply("e" * 64, "TD"),
                        "batch_no": "BATCH-1",
                        "reply_time": moment,
                        "blacklisted": False,
                    }
                ]
            ),
        ]
    )
    bind(repository, connection)

    page = await repository.list_page(
        phone_hmacs=("a" * 64,),
        start=None,
        end=None,
        page=1,
        dept="研发部",
    )

    assert page.items[0].phone_mask == "138****8000"
    assert page.items[0].content == "TD"
    assert page.items[0].blacklisted is False
    assert all("phone_enc" not in sql for sql, _ in connection.calls)
    assert "phone_hmac = ANY" in connection.calls[0][0]
    assert "b.dept=CAST(:dept AS text)" in connection.calls[0][0]
    rows_sql = connection.calls[1][0]
    assert "ORDER BY reply_time DESC,r.created_at DESC,r.id DESC" in rows_sql
    assert all("COALESCE(r.reply_time,r.created_at)" in sql for sql, _ in connection.calls)
    assert "EXISTS" in rows_sql and "blacklist" in rows_sql
    assert "ba.hmac_digest=r.phone_hmac" in rows_sql


@pytest.mark.asyncio
async def test_disposition_is_forwarded_to_repository() -> None:
    repository = FakeRepository()
    service = ReplyQueryService(repository, FakeCache(), make_rotated_crypto())

    await service.list_page(
        phone=None,
        start=None,
        end=None,
        page=1,
        dept=None,
        disposition="pending_optout",
    )

    assert repository.list_calls[0]["disposition"] == "pending_optout"


@pytest.mark.asyncio
async def test_sql_disposition_predicates_apply_to_count_and_rows() -> None:
    repository = SqlReplyQueryRepository()
    connection = FakeConnection([FakeResult(scalar=0), FakeResult(rows=[])])
    bind(repository, connection)

    await repository.list_page(
        phone_hmacs=(),
        start=None,
        end=None,
        page=1,
        dept=None,
        disposition="pending_optout",
    )

    for sql, _ in connection.calls:
        assert "fe.event_key=r.event_key AND fe.is_optout" in sql
        assert "NOT EXISTS" in sql
        assert sql.count("ba.hmac_digest=r.phone_hmac") == 1
    assert "FALSE AS blacklisted" in connection.calls[1][0]


@pytest.mark.asyncio
async def test_sql_blacklisted_disposition_checks_membership_once_without_optout() -> None:
    repository = SqlReplyQueryRepository()
    connection = FakeConnection([FakeResult(scalar=0), FakeResult(rows=[])])
    bind(repository, connection)

    await repository.list_page(
        phone_hmacs=(),
        start=None,
        end=None,
        page=1,
        dept=None,
        disposition="blacklisted",
    )

    for sql, _ in connection.calls:
        assert "fe.is_optout" not in sql
        assert "AND EXISTS(" in sql
        assert sql.count("ba.hmac_digest=r.phone_hmac") == 1
    assert "TRUE AS blacklisted" in connection.calls[1][0]


@pytest.mark.asyncio
async def test_unrecognized_disposition_does_not_broaden_the_reply_query() -> None:
    repository = SqlReplyQueryRepository()
    connection = FakeConnection([])
    bind(repository, connection)
    with pytest.raises(ValueError, match="disposition"):
        await repository.list_page(
            phone_hmacs=(),
            start=None,
            end=None,
            page=1,
            dept=None,
            disposition="unrecognized",  # type: ignore[arg-type]
        )
    assert not connection.calls


@pytest.mark.asyncio
async def test_sql_query_casts_nullable_filters_for_asyncpg() -> None:
    repository = SqlReplyQueryRepository()
    connection = FakeConnection([FakeResult(scalar=0), FakeResult(rows=[])])
    bind(repository, connection)

    await repository.list_page(
        phone_hmacs=(),
        start=None,
        end=None,
        page=1,
        dept=None,
    )

    sql = connection.calls[0][0]
    assert "CAST(:dept AS text) IS NULL" in sql
    assert "CAST(:start AS timestamptz) IS NULL" in sql
    assert "CAST(:end AS timestamptz) IS NULL" in sql
    assert "blacklist" not in sql
    assert "ba.hmac_digest=r.phone_hmac" in connection.calls[1][0]


@pytest.mark.asyncio
async def test_sql_optout_reprotects_phone_and_persists_all_hmac_aliases() -> None:
    service_crypto = make_rotated_crypto()
    protected = service_crypto.protect_phone("13800138000", table="reply_event")
    repository = SqlReplyQueryRepository(crypto=service_crypto)
    connection = FakeConnection(
        [
            FakeResult(
                rows=[
                    {
                        "phone_enc": protected.phone_enc,
                        "phone_hmac": protected.phone_hmac,
                        "phone_mask": protected.phone_mask,
                        "key_version": protected.key_version,
                    }
                ]
            ),
            FakeResult(),
            FakeResult(rows=[]),
            FakeResult(),
            FakeResult(),
            FakeResult(rows=[{"database_user": "sms_accept", "txid": 7}]),
            FakeResult(),
            FakeResult(),
        ],
        scalar_values=[1],
    )
    bind(repository, connection)

    assert (
        await repository.optout(
            5,
            dept="研发部",
            principal=PRINCIPAL,
            ip="10.0.0.8",
        )
        is True
    )

    sql, params = connection.calls[0]
    assert "JOIN reply_event" in sql
    assert "batch_id IS NOT NULL" not in sql
    assert "CAST(:dept AS varchar(128)) IS NULL" in sql
    assert "b.dept=CAST(:dept AS varchar(128))" in sql
    assert params == {"reply_id": 5, "dept": "研发部"}
    assert any("INSERT INTO blacklist(" in call[0] for call in connection.calls)
    alias_call = next(
        call for call in connection.calls if "INSERT INTO blacklist_hmac_alias" in call[0]
    )
    assert isinstance(alias_call[1], dict)
    assert alias_call[1]["version"] == [1, 2]
    assert len(alias_call[1]["digest"]) == 2
    audit_call = connection.calls[-1]
    assert "INSERT INTO audit_log" in audit_call[0]
    assert "phone" not in str(audit_call[1].get("after"))


@pytest.mark.asyncio
async def test_sql_optout_types_null_department_and_keeps_the_constraint() -> None:
    repository = SqlReplyQueryRepository(crypto=make_rotated_crypto())
    connection = FakeConnection([FakeResult(rows=[])])
    bind(repository, connection)

    assert (
        await repository.optout(
            8,
            dept=None,
            principal=PRINCIPAL,
            ip="10.0.0.8",
        )
        is False
    )

    sql, params = connection.calls[0]
    assert "CAST(:dept AS varchar(128)) IS NULL" in sql
    assert "b.dept=CAST(:dept AS varchar(128))" in sql
    assert params == {"reply_id": 8, "dept": None}
    assert len(connection.calls) == 1
    assert "INSERT INTO blacklist(" not in sql


@pytest.mark.asyncio
async def test_sql_optout_audit_failure_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service_crypto = make_rotated_crypto()
    protected = service_crypto.protect_phone("13800138000", table="reply_event")
    repository = SqlReplyQueryRepository(crypto=service_crypto)
    connection = FakeConnection(
        [
            FakeResult(
                rows=[
                    {
                        "phone_enc": protected.phone_enc,
                        "phone_hmac": protected.phone_hmac,
                        "phone_mask": protected.phone_mask,
                        "key_version": protected.key_version,
                    }
                ]
            ),
            FakeResult(),
            FakeResult(rows=[]),
            FakeResult(),
            FakeResult(),
            FakeResult(rows=[{"database_user": "sms_accept", "txid": 7}]),
            FakeResult(),
        ],
        scalar_values=[1],
    )
    bind(repository, connection)

    async def fail(_connection: object, _event: object) -> None:
        raise RuntimeError("synthetic audit failure")

    monkeypatch.setattr("app.services.blacklist_repository.insert_audit", fail)

    with pytest.raises(RuntimeError, match="synthetic audit failure"):
        await repository.optout(
            5,
            dept="研发部",
            principal=PRINCIPAL,
            ip="10.0.0.8",
        )
