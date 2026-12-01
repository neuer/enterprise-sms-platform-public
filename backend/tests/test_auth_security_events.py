from __future__ import annotations

import json

import pytest

from app.core.auth.backends import SessionStateUnavailable
from app.core.auth.security_events import (
    AuthSecurityTransition,
    SqlAuthSecurityEventRepository,
)
from tests.support.fake_db import FakeConnection, FakeEngine

TRANSITION_ID = "8a5a77a4-286f-4d81-9a64-5379e30df986"


def transition() -> AuthSecurityTransition:
    return AuthSecurityTransition(
        action="auth_account_locked",
        transition_id=TRANSITION_ID,
        provider_code="local",
        result_code="ACCOUNT_LOCKED",
        count=5,
        remaining_ttl_seconds=900,
        ip="10.0.0.8",
    )


@pytest.mark.asyncio
async def test_security_transition_is_idempotent_and_contains_no_login_or_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.auth.security_events as security_events

    bound: list[tuple[str, str]] = []

    async def bind(
        _connection: object,
        *,
        actor_name: str,
        action: str,
        producer_domain: str = "api",
    ) -> None:
        bound.append((actor_name, action, producer_domain))

    monkeypatch.setattr(security_events, "bind_connection_system_audit", bind)
    connection = FakeConnection()
    repository = SqlAuthSecurityEventRepository()
    repository._engine = lambda: FakeEngine(connection)  # type: ignore[method-assign]

    await repository.ensure_transition(transition())

    assert bound == [("auth-system", "auth_account_locked", "api")]
    sql, params = connection.calls[0]
    assert "INSERT INTO audit_log" in sql
    assert "ON CONFLICT" not in sql
    assert params["transition_id"] == TRANSITION_ID
    assert params["ip"] == "10.0.0.8"
    assert json.loads(params["after"]) == {
        "count": 5,
        "provider_code": "local",
        "remaining_ttl_seconds": 900,
        "result_code": "ACCOUNT_LOCKED",
    }
    assert TRANSITION_ID not in params["after"]
    assert "password" not in repr(connection.calls).casefold()
    assert "token" not in repr(connection.calls).casefold()


@pytest.mark.asyncio
async def test_security_transition_only_swallows_postgres_unique_violation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.auth.security_events as security_events

    class UniqueViolation(Exception):
        sqlstate = "23505"

    async def bind(_connection: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(security_events, "bind_connection_system_audit", bind)
    repository = SqlAuthSecurityEventRepository()
    repository._engine = lambda: FakeEngine(  # type: ignore[method-assign]
        FakeConnection(failure=security_events.IntegrityError("sql", {}, UniqueViolation()))
    )

    await repository.ensure_transition(transition())


@pytest.mark.asyncio
async def test_security_transition_database_failure_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.auth.security_events as security_events

    async def bind(_connection: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(security_events, "bind_connection_system_audit", bind)
    repository = SqlAuthSecurityEventRepository()
    repository._engine = lambda: FakeEngine(  # type: ignore[method-assign]
        FakeConnection(failure=OSError("database unavailable"))
    )

    with pytest.raises(SessionStateUnavailable):
        await repository.ensure_transition(transition())


def test_security_event_repository_uses_auth_database_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[str] = []
    sentinel = object()

    class AuthOnlySettings:
        @property
        def database_url(self) -> str:
            raise AssertionError("must not read default database_url")

        def database_url_for(self, role: str) -> str:
            captured.append(role)
            return "postgresql+asyncpg://auth"

    monkeypatch.setattr(
        "app.core.sql_repository.database_engine",
        lambda url: (captured.append(str(url)), sentinel)[1],
    )
    repository = SqlAuthSecurityEventRepository(AuthOnlySettings())  # type: ignore[arg-type]
    assert repository._db_role == "auth"
    assert repository._engine() is sentinel
    assert captured == ["auth", "postgresql+asyncpg://auth"]


def test_security_transition_rejects_non_uuid_object_id() -> None:
    with pytest.raises(ValueError, match="转换无效"):
        AuthSecurityTransition(
            action="auth_ip_banned",
            transition_id="not-a-transition",
            provider_code="ad",
            result_code="RATE_LIMITED",
            count=20,
            remaining_ttl_seconds=900,
            ip="10.0.0.8",
        )
