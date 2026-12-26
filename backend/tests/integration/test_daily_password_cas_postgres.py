"""日常改密 security/credential version CAS 的真实 PostgreSQL 屏障合同。"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.auth.accounts import SecurityPrincipal
from app.core.auth.admin_authorization import AdminAuthorization
from app.core.auth.backends import InvalidCredentials
from app.core.auth.principal_context import audit_principal_scope
from app.core.auth.users import AuthContextChanged
from app.core.correlation import correlation_scope
from app.services.admin_step_up import admin_intent
from app.services.user_repository import SqlUserManagementRepository
from tests.integration.auth_flow_fixtures import (
    SECURITY_SESSION_POSTGRES_MARK,
    _create_local,
    _users,
)
from tests.integration.auth_flow_fixtures import (
    context as context,
)

pytestmark = SECURITY_SESSION_POSTGRES_MARK

AdminContext = tuple[AsyncEngine, SecurityPrincipal, int, str, Any]


@pytest.fixture
async def user_db() -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(
        make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"]), hide_parameters=True
    )
    try:
        yield engine
    finally:
        await engine.dispose()


async def _admin_reset_password(context: AdminContext, account_id: int, password_hash: str) -> None:
    """在合成管理员授权下调用实际仓储，由仓储负责版本、令牌和审计写入。"""
    _, principal, _, _, settings = context
    authorization = AdminAuthorization(
        principal.account_id,
        principal.identity_id,
        1,
        "local",
        admin_intent("user_password_reset", str(account_id), {"action": "reset"}),
    )
    with audit_principal_scope(principal), correlation_scope(uuid4()):
        await SqlUserManagementRepository(settings).reset_local_password(
            account_id,
            password_hash,
            authorization=authorization,
            actor=principal.login_name,
            ip="127.0.0.1",
        )


@pytest.mark.asyncio
async def test_admin_password_reset_wins_against_inflight_user_change(
    context: AdminContext,
) -> None:
    engine = context[0]
    users = _users()
    login_name = f"cas-admin-win-{os.getpid()}"
    account_id, identity_id, security_version, credential_version = await _create_local(
        engine, login_name
    )
    # 用户已取得旧版本。确定性地让管理员先提交，再用旧快照完成用户写入。
    await _admin_reset_password(context, account_id, "admin-temp-hash")
    with pytest.raises(AuthContextChanged):
        await users.change_local_password(
            account_id=account_id,
            identity_id=identity_id,
            password_hash="user-new-hash",
            actor=login_name,
            ip="10.0.0.8",
            expected_security_version=security_version,
            expected_credential_version=credential_version,
        )

    async with engine.connect() as connection:
        row = (
            (
                await connection.execute(
                    text(
                        """
                    SELECT password_hash,must_change_password,credential_version
                    FROM local_credential WHERE identity_id=:identity_id
                    """
                    ),
                    {"identity_id": identity_id},
                )
            )
            .mappings()
            .one()
        )
        audits = await connection.scalar(
            text(
                """
                SELECT COUNT(*) FROM audit_log
                WHERE action='local_password_change' AND object_id=:object_id
                """
            ),
            {"object_id": str(account_id)},
        )
    assert row["password_hash"] == "admin-temp-hash"
    assert row["must_change_password"] is True
    assert int(row["credential_version"]) == credential_version + 1
    assert int(audits) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["account", "identity", "provider"])
async def test_disabled_subject_blocks_stale_and_current_password_changes(
    user_db: AsyncEngine,
    target: str,
) -> None:
    disable_sql = {
        "account": "UPDATE user_account SET status=0 WHERE id=:account",
        "identity": "UPDATE auth_identity SET status=0 WHERE id=:identity",
        "provider": "UPDATE auth_provider SET enabled=FALSE WHERE code='local'",
    }[target]
    users = _users()
    login_name = f"cas-{target}-off-{os.getpid()}"
    account, identity, old_version, credential = await _create_local(user_db, login_name)

    async def change_password(expected_version: int) -> None:
        await users.change_local_password(
            account_id=account,
            identity_id=identity,
            password_hash="stale-hash",
            actor=login_name,
            ip="10.0.0.8",
            expected_security_version=expected_version,
            expected_credential_version=credential,
        )

    async with user_db.begin() as connection:
        await connection.execute(text(disable_sql), {"account": account, "identity": identity})
    try:
        async with user_db.connect() as connection:
            current = await connection.scalar(
                text("SELECT security_version FROM user_account WHERE id=:id"), {"id": account}
            )
        assert current == old_version + 1
        # 先提交停用前已取得的版本，再排除版本差异，单独证明停用状态会阻止写入。
        with pytest.raises(AuthContextChanged):
            await change_password(old_version)
        with pytest.raises(AuthContextChanged):
            await change_password(current)

        async with user_db.connect() as connection:
            row = (
                await connection.execute(
                    text("""
                    SELECT ua.security_version, lc.credential_version, lc.password_hash
                    FROM user_account ua JOIN local_credential lc ON lc.identity_id=:identity
                    WHERE ua.id=:account
                """),
                    {"account": account, "identity": identity},
                )
            ).one()
            audits = await connection.scalar(
                text(
                    "SELECT count(*) FROM audit_log "
                    "WHERE action='local_password_change' AND object_id=:account"
                ),
                {"account": str(account)},
            )
        assert tuple(row) == (current, credential, "old-hash")
        assert audits == 0
    finally:
        if target == "provider":
            async with user_db.begin() as connection:
                await connection.execute(
                    text("UPDATE auth_provider SET enabled=TRUE WHERE code='local'")
                )


@pytest.mark.asyncio
async def test_force_logout_security_version_change_blocks_inflight_password_change(
    user_db: AsyncEngine,
) -> None:
    engine = user_db
    users = _users()
    login_name = f"cas-force-logout-{os.getpid()}"
    account_id, identity_id, security_version, credential_version = await _create_local(
        engine, login_name
    )
    async with engine.begin() as connection:
        await connection.execute(
            text("UPDATE user_account SET security_version=security_version+1 WHERE id=:id"),
            {"id": account_id},
        )
    with pytest.raises(AuthContextChanged):
        await users.change_local_password(
            account_id=account_id,
            identity_id=identity_id,
            password_hash="stale-hash",
            actor=login_name,
            ip="10.0.0.8",
            expected_security_version=security_version,
            expected_credential_version=credential_version,
        )


@pytest.mark.asyncio
async def test_two_concurrent_daily_password_changes_have_exactly_one_winner(
    user_db: AsyncEngine,
) -> None:
    engine = user_db
    users = _users()
    login_name = f"cas-two-winners-{os.getpid()}"
    account_id, identity_id, security_version, credential_version = await _create_local(
        engine, login_name
    )
    barrier = asyncio.Barrier(2)

    async def attempt(hash_value: str) -> str:
        await barrier.wait()
        await users.change_local_password(
            account_id=account_id,
            identity_id=identity_id,
            password_hash=hash_value,
            actor=login_name,
            ip="10.0.0.8",
            expected_security_version=security_version,
            expected_credential_version=credential_version,
        )
        return hash_value

    results = await asyncio.gather(
        attempt("winner-a"),
        attempt("winner-b"),
        return_exceptions=True,
    )
    successes = [item for item in results if isinstance(item, str)]
    failures = [item for item in results if isinstance(item, AuthContextChanged)]
    assert len(successes) == 1
    assert len(failures) == 1
    async with engine.connect() as connection:
        current = await connection.scalar(
            text("SELECT password_hash FROM local_credential WHERE identity_id=:id"),
            {"id": identity_id},
        )
        audits = await connection.scalar(
            text(
                """
                SELECT COUNT(*) FROM audit_log
                WHERE action='local_password_change' AND object_id=:object_id
                """
            ),
            {"object_id": str(account_id)},
        )
    assert current in {"winner-a", "winner-b"}
    assert int(audits) == 1


@pytest.mark.asyncio
async def test_stale_password_change_does_not_clear_must_change_password(
    user_db: AsyncEngine,
) -> None:
    engine = user_db
    users = _users()
    login_name = f"cas-must-change-{os.getpid()}"
    account_id, identity_id, security_version, credential_version = await _create_local(
        engine, login_name
    )
    async with engine.begin() as connection:
        await connection.execute(
            text(
                """
                UPDATE local_credential
                SET must_change_password=TRUE,
                  temporary_password_expires_at=now()+interval '24 hours',
                  credential_version=credential_version+1
                WHERE identity_id=:id
                """
            ),
            {"id": identity_id},
        )
    with pytest.raises(AuthContextChanged):
        await users.change_local_password(
            account_id=account_id,
            identity_id=identity_id,
            password_hash="stale-hash",
            actor=login_name,
            ip="10.0.0.8",
            expected_security_version=security_version,
            expected_credential_version=credential_version,
        )
    async with engine.connect() as connection:
        flag = await connection.scalar(
            text("SELECT must_change_password FROM local_credential WHERE identity_id=:id"),
            {"id": identity_id},
        )
    assert flag is True


@pytest.mark.asyncio
async def test_credential_version_increments_on_every_password_mutation(
    context: AdminContext,
) -> None:
    engine = context[0]
    users = _users()
    login_name = f"cas-versions-{os.getpid()}"
    account_id, identity_id, security_version, credential_version = await _create_local(
        engine, login_name
    )
    await users.change_local_password(
        account_id=account_id,
        identity_id=identity_id,
        password_hash="first-hash",
        actor=login_name,
        ip="10.0.0.8",
        expected_security_version=security_version,
        expected_credential_version=credential_version,
    )
    await _admin_reset_password(context, account_id, "reset-hash")
    async with engine.connect() as connection:
        version = await connection.scalar(
            text("SELECT credential_version FROM local_credential WHERE identity_id=:id"),
            {"id": identity_id},
        )
    assert int(version) == credential_version + 2


@pytest.mark.asyncio
async def test_initial_password_token_is_invalidated_by_admin_reset(
    context: AdminContext,
) -> None:
    engine, principal, *_ = context
    users = _users()
    login_name = f"cas-token-revoked-{os.getpid()}"
    account_id, identity_id, security_version, credential_version = await _create_local(
        engine, login_name, must_change=True
    )
    subject: dict[str, Any] = {
        "account_id": account_id,
        "identity_id": identity_id,
        "provider_code": "local",
        "login_name": login_name,
    }
    available, processing = uuid4().hex * 2, uuid4().hex * 2
    for token_hash in (available, processing):
        await users.create_password_change_token(
            token_hash=token_hash,
            **subject,
            security_version=security_version,
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )
    claim = await users.claim_password_change_token(token_hash=processing, **subject)

    async def token_states() -> list[tuple[str, bool, bool]]:
        async with engine.connect() as connection:
            rows = await connection.execute(
                text("""
                    SELECT status, processing_lease_id IS NOT NULL,
                           processing_lease_expires_at IS NOT NULL
                    FROM password_change_token WHERE account_id=:account_id ORDER BY id
                """),
                {"account_id": account_id},
            )
            return [(status, leased, expires) for status, leased, expires in rows]

    assert await token_states() == [("available", False, False), ("processing", True, True)]
    await _admin_reset_password(context, account_id, "reset-hash")
    assert await token_states() == [("revoked", False, False), ("revoked", False, False)]

    with pytest.raises(InvalidCredentials):
        await users.claim_password_change_token(token_hash=available, **subject)
    with pytest.raises(InvalidCredentials):
        await users.consume_password_change_and_update(
            token_id=claim.token_id,
            lease_id=claim.lease_id,
            **subject,
            password_hash="stale-hash",
            actor=login_name,
            ip="10.0.0.8",
        )
    assert not await users.release_password_change_token(
        token_id=claim.token_id, lease_id=claim.lease_id
    )

    async with engine.connect() as connection:
        state = (
            await connection.execute(
                text("""
                SELECT ua.security_version, lc.credential_version,
                       lc.must_change_password, lc.password_hash
                FROM user_account ua JOIN local_credential lc ON lc.identity_id=:identity
                WHERE ua.id=:account
            """),
                {"account": account_id, "identity": identity_id},
            )
        ).one()
        audit = (
            await connection.execute(
                text("""
                SELECT actor_account_id, action, after_val FROM audit_log
                WHERE object_type='user_account' AND object_id=:target
                  AND action IN ('local_password_reset','local_password_change')
            """),
                {"target": str(account_id)},
            )
        ).one()
    assert tuple(state) == (security_version + 1, credential_version + 1, True, "reset-hash")
    assert tuple(audit) == (
        principal.account_id,
        "local_password_reset",
        {"provider_code": "local", "credential_change_required": True},
    )
