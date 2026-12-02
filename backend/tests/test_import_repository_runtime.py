from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest

import app.services.import_repository as repository_module
from app.core.auth.accounts import SecurityPrincipal
from app.services.import_repository import ImportParseClaim, SqlImportRepository
from app.services.imports import ImportPhone
from tests.support.fake_db import FakeConnection, FakeEngine, FakeResult


def repository(results: list[FakeResult]) -> tuple[SqlImportRepository, FakeConnection]:
    connection = FakeConnection(results)
    instance = SqlImportRepository()
    instance._engine = lambda: FakeEngine(connection)  # type: ignore[method-assign]
    return instance, connection


def principal() -> SecurityPrincipal:
    return SecurityPrincipal(11, 101, "operator01", "业务一部", "operator")


@pytest.mark.asyncio
async def test_registration_records_deterministic_source_before_file_staging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import_id = UUID("11111111-1111-4111-8111-111111111111")
    monkeypatch.setattr(repository_module, "uuid4", lambda: import_id)
    instance, connection = repository(
        [
            FakeResult(
                [
                    {
                        "import_id": import_id,
                        "expires_at": datetime(2026, 7, 29, tzinfo=UTC),
                    }
                ]
            ),
            FakeResult([{"database_user": "sms_accept", "txid": 7}]),
            FakeResult(),
            FakeResult(),
        ]
    )

    stored = await instance.register(
        principal=principal(),
        filename="phones.csv",
        source_size=12,
        expire_hours=24,
        ip="10.0.0.8",
    )

    sql, params = connection.calls[0]
    assert "'staging'" in sql
    assert "source_file,source_size,parse_status" in sql
    assert params["source_file"] == f"import-{import_id}.smsx"
    assert params["filename"] == "upload.csv"
    assert stored.status == "staging"
    assert stored.source_file == f"import-{import_id}.smsx"


@pytest.mark.asyncio
async def test_expired_third_attempt_is_failed_before_dispatch_scan() -> None:
    instance, connection = repository(
        [FakeResult(), FakeResult(scalars=["import-ready"])]
    )

    assert await instance.pending_parse_ids() == ["import-ready"]

    exhaustion_sql = connection.calls[0][0]
    scan_sql = connection.calls[1][0]
    assert "parse_attempts>=3" in exhaustion_sql
    assert "parse_status='failed'" in exhaustion_sql
    assert "parse_attempts<3" in scan_sql
    assert "parse_lease_expires_at<=now()" in scan_sql


@pytest.mark.asyncio
async def test_parse_batch_write_is_fenced_and_renews_lease() -> None:
    claim = ImportParseClaim(
        UUID("22222222-2222-4222-8222-222222222222"),
        UUID("33333333-3333-4333-8333-333333333333"),
        "phones.csv",
        "import.smsx",
        12,
    )
    instance, connection = repository([FakeResult(scalar=7), FakeResult()])
    phone = ImportPhone(b"cipher", "a" * 64, "138****8000", 1, 2)

    assert await instance.append_parse_batch(claim, (phone,)) is True

    renew_sql = connection.calls[0][0]
    insert_sql = connection.calls[1][0]
    assert "parse_lease_id=:lease_id" in renew_sql
    assert "parse_lease_expires_at>now()" in renew_sql
    assert "ON CONFLICT(import_task_id,phone_hmac) DO NOTHING" in insert_sql
    assert connection.calls[1][1][0]["phone_enc"] == b"cipher"


@pytest.mark.asyncio
async def test_permanent_parse_failure_deletes_partial_protected_rows() -> None:
    claim = ImportParseClaim(
        UUID("44444444-4444-4444-8444-444444444444"),
        UUID("55555555-5555-4555-8555-555555555555"),
        "phones.csv",
        "import.smsx",
        12,
    )
    instance, connection = repository(
        [FakeResult(scalar=9), FakeResult(), FakeResult()]
    )

    assert await instance.fail_parse(claim, "IMPORT_PARSE_FAILED") is True

    assert "RETURNING id" in connection.calls[0][0]
    assert "DELETE FROM import_phone" in connection.calls[1][0]
    assert connection.calls[1][1] == {"task_id": 9}
    outbox_sql, outbox_params = connection.calls[2]
    assert "UPDATE outbox_event SET" in outbox_sql
    assert "state IN ('pending','leased','published')" in outbox_sql
    assert "state='processing' AND lease_expires_at<=now()" in outbox_sql
    assert outbox_params == {"outbox_dedup_key": f"import.parse:{claim.import_id}"}


@pytest.mark.asyncio
async def test_finish_parse_settles_non_active_import_outbox_in_same_transaction() -> None:
    claim = ImportParseClaim(
        UUID("66666666-6666-4666-8666-666666666666"),
        UUID("77777777-7777-4777-8777-777777777777"),
        "phones.csv",
        "import.smsx",
        12,
    )
    instance, connection = repository(
        [
            FakeResult([{"id": 15}]),
            FakeResult([{"database_user": "sms_send", "txid": 99}]),
            FakeResult(),
            FakeResult(),
            FakeResult(),
        ]
    )

    assert (
        await instance.finish_parse(
            claim,
            valid=3,
            invalid=1,
            duplicate=0,
            blacklisted=0,
            invalid_file="removed.csv",
        )
        is True
    )

    assert "SET parse_status='ready'" in connection.calls[0][0]
    assert "INSERT INTO audit_log" in connection.calls[3][0]
    outbox_sql, outbox_params = connection.calls[4]
    assert "UPDATE outbox_event SET" in outbox_sql
    assert "completed_at=COALESCE(completed_at, now())" in outbox_sql
    assert "state='processing' AND lease_expires_at<=now()" in outbox_sql
    assert outbox_params == {"outbox_dedup_key": f"import.parse:{claim.import_id}"}
