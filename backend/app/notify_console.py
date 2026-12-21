"""在 API 容器的受控终端执行一笔通知配置。禁止参数、管道及无人认证入口。"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial

from app.api.admin_step_up import get_admin_step_up_service
from app.core.auth.jwt import JwtClaims
from app.core.auth.notify import denied
from app.core.auth.runtime import LoginSuccess, get_auth_facade
from app.first_app_cli import CONSOLE_IP, _hidden, _on_capacity, _run, console_session
from app.services.admin_step_up import admin_intent
from app.services.notify.config import Handover, parse_command
from app.services.notify.management import configure, parameters


@asynccontextmanager
async def approver_session() -> AsyncIterator[JwtClaims]:
    """交接两次分别重新登录，用户名从有效会话获得。"""
    provider = (await asyncio.to_thread(input, "审批人认证源 local / ad ")).strip()
    if provider not in ("local", "ad"):
        raise denied()
    name = (await asyncio.to_thread(input, "审批人账号 ")).strip()
    password = await asyncio.to_thread(_hidden, "审批人密码 ")
    facade = get_auth_facade()
    session = await _on_capacity(
        partial(facade.login, provider, name, password, CONSOLE_IP, session_mode="access_only")
    )
    del password
    if not isinstance(session, LoginSuccess):
        raise denied()
    try:
        actor = await facade.verify(session.token)
        if actor.role != "approver":
            raise denied()
        yield actor
    finally:
        await facade.logout(session.token, CONSOLE_IP)


async def operate() -> None:
    """凭据只允许提交后向当前控制终端即时显示一次，禁止落盘。"""
    change = parse_command(
        (await asyncio.to_thread(_hidden, "单次配置 JSON（隐藏输入） ")).encode()
    )
    print(f"应用 {change.app_id} 操作 {change.op}", flush=True)
    if isinstance(change, Handover):
        print(f"主体 {change.principal_id} 新负责人账号 ID {change.owner_id}", flush=True)
        async with approver_session() as actor:
            await configure(actor, change, None)
    else:
        intent = admin_intent("notify_configure", str(change.app_id), parameters(change))
        async with console_session() as (actor, token):
            step_up = get_admin_step_up_service(actor, get_auth_facade())
            password = await asyncio.to_thread(_hidden, "再次输入管理员密码确认此项变更 ")
            grant = await _on_capacity(
                partial(
                    step_up.issue, claims=actor, password=password, ip=CONSOLE_IP, intent=intent
                )
            )
            del password
            authorization = await step_up.consume(
                grant, claims=actor, access_token=token, ip=CONSOLE_IP, intent=intent
            )
            result = await configure(actor, change, authorization)
            if result is not None:
                print("新凭据仅显示一次", result.get_secret_value(), flush=True)
    print("配置已提交", flush=True)


def main() -> int:
    if len(sys.argv) != 1 or not all(x.isatty() for x in (sys.stdin, sys.stdout, sys.stderr)):
        print("请在受控交互终端运行，不接收参数或重定向。", file=sys.stderr)
        return 2
    try:
        asyncio.run(_run(operate))
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - 终端边界禁止异常回显配置
        print(f"操作中止（{type(exc).__name__}），请按审计核对，不要重复提交。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
