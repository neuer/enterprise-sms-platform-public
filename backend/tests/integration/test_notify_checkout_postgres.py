"""原生短信受理热路径复用一次借出的连接。真实登录、锁、回滚和取消均在临时数据库验证。"""

from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.runtime_resources import ManagedAsyncEngine, close_runtime_resources, database_engine
from app.request_connections import accept_checkout
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK, set_role_login
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner

pytestmark = [SECURITY_SESSION_POSTGRES_MARK, pytest.mark.asyncio]


@pytest.fixture
async def api(flow_owner: AsyncEngine) -> AsyncIterator[ManagedAsyncEngine]:
    assert os.environ.get("SMS_ISOLATED_TEST_DATABASE")
    key = secrets.token_hex(24)
    async with flow_owner.begin() as c:
        role = (
            await c.execute(
                text("""SELECT rolcanlogin,rolpassword FROM pg_authid
             WHERE rolname='sms_accept'""")
            )
        ).one()
        await set_role_login(c, "sms_accept", key, True)
    try:
        yield database_engine(
            flow_owner.url.set(username="sms_accept", password=key), component="api"
        )
    finally:
        await close_runtime_resources()
        async with flow_owner.begin() as c:
            await set_role_login(c, "sms_accept", role.rolpassword, role.rolcanlogin)


async def test_independent_transaction_and_reset(api: ManagedAsyncEngine) -> None:
    assert api.accept_role
    async with accept_checkout():
        async with api.connect() as one:
            assert await one.scalar(text("SELECT current_user")) == "sms_accept"
            first = await one.scalar(text("SELECT txid_current()"))
            await one.execute(text("SET LOCAL sms.notify_test = 'first'"))
        assert not one.in_transaction()
        async with api.begin() as two:
            assert one is two and two.in_transaction()
            second = await two.scalar(text("SELECT txid_current()"))
            assert second != first and not await two.scalar(
                text("SELECT current_setting('sms.notify_test',true)")
            )
            async with api.connect() as nested:
                assert nested is not two
        assert not two.in_transaction()
        with pytest.raises(ValueError):
            async with api.begin() as three:
                assert three is one
                await three.execute(text("SET LOCAL sms.notify_test='reject'"))
                raise ValueError()
        assert one.closed
        async with api.connect() as clean:
            assert clean is not one
            assert not await clean.scalar(text("SELECT current_setting('sms.notify_test',true)"))
    assert one.closed and clean.closed


async def test_child_and_cancellation(api: ManagedAsyncEngine) -> None:
    entered = asyncio.Event()
    handles = []

    async def hold() -> None:
        async with accept_checkout():
            async with api.begin() as a:
                handles.append(a)
                await a.execute(text("SELECT 1"))

            async def child() -> None:
                async with api.connect() as b:
                    assert b is not a
                    handles.append(b)

            await asyncio.create_task(child())
            assert handles[-1].closed and not a.closed
            async with api.connect() as c:
                assert c is a
                await c.execute(text("SELECT 1"))
                entered.set()
                await asyncio.Event().wait()

    task = asyncio.create_task(hold())
    try:
        async with asyncio.timeout(10):
            await entered.wait()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(handles) == 2 and all(c.closed for c in handles)


async def test_spare_budget(api: ManagedAsyncEngine) -> None:
    release = asyncio.Event()
    started = [asyncio.Event() for _ in range(3)]
    outcomes = []

    async def hold(i: int) -> None:
        async with accept_checkout():
            async with api.connect() as c:
                await c.execute(text("SELECT 1"))
            outcomes.append(c.closed)
            started[i].set()
            await release.wait()
        assert c.closed

    tasks = []
    try:
        async with asyncio.timeout(10):
            for i in range(3):
                tasks.append(asyncio.create_task(hold(i)))
                await started[i].wait()
            assert outcomes == [False, False, True]
    finally:
        release.set()
        await asyncio.gather(*tasks)
