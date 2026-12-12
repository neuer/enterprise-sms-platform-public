"""管理员在控制终端为新库的首个业务应用登记已经交付的 API Key。"""

from __future__ import annotations

import asyncio
import getpass
import hmac
import sys
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import partial

from pydantic import SecretStr
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app.api.admin_step_up import get_admin_step_up_service
from app.api.apps import get_app_management_service
from app.api.authorization import require_admin_actor
from app.core.audit import audited
from app.core.auth.admission import drain_login_admissions
from app.core.auth.admission_policy import get_admission_policy_runtime
from app.core.auth.jwt import JwtClaims
from app.core.auth.principal_context import audit_principal_scope
from app.core.auth.runtime import LoginSuccess, get_auth_facade
from app.core.auth.session_policy_sync import get_auth_session_policy_runtime
from app.core.correlation import correlation_scope
from app.core.errors import ApiError
from app.core.runtime_resources import close_runtime_resources
from app.services.admin_step_up import admin_intent
from app.services.app_contract import AppCreateRequest, extract_frequency_values
from app.services.app_management import AppCreate, AppNameConflict, InvalidAppConfig
from app.settings import get_settings

# 调用来自宿主控制终端，不接受操作人自行指定审计来源。
CONSOLE_IP = "127.0.0.1"


def _hidden(prompt: str) -> str:
    """终端无法关闭回显时中止，不回退到普通输入。"""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(prompt)


def _app_config() -> AppCreateRequest:
    """在终端收集应用的非凭据策略。"""
    name = input("业务应用名：").strip()
    dept = input("所属部门：").strip()
    categories = input("允许的短信类别（verify、notice、market，逗号分隔）：")
    allowed_ips = input("业务系统来源 IP 或 CIDR（逗号分隔）：")
    quota = int(input("每天允许的计费条数：").strip())
    if quota <= 0 or not allowed_ips.strip():
        raise InvalidAppConfig("首次导入需要明确来源白名单和正数日配额")
    return AppCreateRequest.model_validate({
        "name": name, "dept": dept, "daily_quota": quota,
        "allowed_categories": [item.strip() for item in categories.split(",")],
        "allowed_ips": [item.strip() for item in allowed_ips.split(",")],
    })


async def _on_capacity[T](authenticate: Callable[[], Awaitable[T]]) -> T:
    """仅按服务端准入提示重试尚未检查密码的认证请求。"""
    waited = 0
    for attempt in range(4):
        try:
            return await authenticate()
        except ApiError as error:
            detail = error.detail if isinstance(error.detail, dict) else {}
            delay = detail.get("retry_after_seconds")
            if not (
                error.status_code == 429 and error.code == "RATE_LIMITED"
                and detail.get("auth_admission_retry") is True
                and type(delay) is int and 1 <= delay <= 300
                and attempt < 3 and waited + delay <= 360
            ):
                raise
            await asyncio.sleep(delay)
            waited += delay
    raise RuntimeError("authentication capacity retry limit exceeded")


@asynccontextmanager
async def console_session() -> AsyncIterator[tuple[JwtClaims, str]]:
    """交互工具共用管理员登录、首次改密检查与最终注销。"""
    provider_text = await asyncio.to_thread(input, "管理员认证源（local / ad，默认 local）：")
    provider = provider_text.strip() or "local"
    if provider not in {"local", "ad"}:
        raise ValueError("invalid provider")
    username = (await asyncio.to_thread(input, "管理员用户名：")).strip()
    facade = get_auth_facade()
    password = await asyncio.to_thread(_hidden, "管理员密码：")
    session = await _on_capacity(partial(
        facade.login, provider, username, password, CONSOLE_IP, session_mode="access_only",
    ))
    del password
    if not isinstance(session, LoginSuccess):
        raise ApiError(403, "FORBIDDEN", "请先完成管理员首次改密", None)
    try:
        actor = await require_admin_actor(await facade.verify(session.token))
        yield actor, session.token
    finally:
        await facade.logout(session.token, CONSOLE_IP)


@audited("app_create")
async def enroll_first_app(config: AppCreateRequest | None = None) -> None:
    """复用登录、重认证、事务内授权与开户审计，只输出已提交的应用 ID。"""
    if config is None:
        config = await asyncio.to_thread(_app_config)
    parameters = {"config": config.model_dump(), "key_source": "existing"}
    intent = admin_intent("app_create", "new", parameters)
    async with console_session() as (actor, token):
        service = await get_app_management_service(actor)
        if await service.list():
            raise ApiError(409, "STATE_CONFLICT", "已有业务应用，不能再导入首个 Key", None)
        step_up = get_admin_step_up_service(actor, get_auth_facade())
        reauthentication = await asyncio.to_thread(_hidden, "再次输入管理员密码，确认登记原 Key：")
        grant = await _on_capacity(partial(
            step_up.issue, claims=actor, password=reauthentication, ip=CONSOLE_IP, intent=intent,
        ))
        del reauthentication
        supplied = SecretStr(await asyncio.to_thread(_hidden, "原业务 X-Api-Key（输入不显示）："))
        confirmation = await asyncio.to_thread(_hidden, "再次输入原业务 Key：")
        if not hmac.compare_digest(supplied.get_secret_value().encode(), confirmation.encode()):
            raise InvalidAppConfig("两次输入的 Key 不一致")
        authorization = await step_up.consume(
            grant, claims=actor, access_token=token, ip=CONSOLE_IP, intent=intent,
        )
        fields = config.model_dump(exclude={"allowed_categories", "allowed_ips", "freq_override"})
        created = await service.create(
            AppCreate(
                **fields, allowed_categories=frozenset(config.allowed_categories),
                allowed_ips=tuple(config.allowed_ips),
                freq_override=extract_frequency_values(config.freq_override),
            ),
            actor=actor.username, ip=CONSOLE_IP, authorization=authorization, existing_key=supplied,
        )
        print(f"已登记原 Key，应用 ID {created['id']}。", flush=True)


async def _run(operation: Callable[[], Awaitable[None]] = enroll_first_app) -> None:
    settings = get_settings()
    admission = get_admission_policy_runtime(settings)
    sessions = get_auth_session_policy_runtime(settings).reconciler
    admission.start()
    sessions.start()
    try:
        await asyncio.gather(admission.ensure_ready(), sessions.ensure_ready())
        with correlation_scope(), audit_principal_scope():
            await operation()
    finally:
        await asyncio.gather(admission.stop(), sessions.stop())
        await drain_login_admissions()
        await close_runtime_resources()


def main() -> int:
    if len(sys.argv) != 1 or not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("请从交互终端运行 enroll-first-app，所有输入均在终端完成。", file=sys.stderr)
        return 2
    try:
        asyncio.run(_run())
    except ApiError as error:
        print(f"操作中止：{error.code}，{error.message}", file=sys.stderr)
        return 1
    except (AppNameConflict, InvalidAppConfig) as error:
        print(f"操作中止：{error}", file=sys.stderr)
        return 1
    except (ValueError, RuntimeError, OSError, RedisError, SQLAlchemyError,
            getpass.GetPassWarning, EOFError, KeyboardInterrupt) as error:
        # 驱动和校验异常可能携带原始输入，只报告异常类型。
        print(f"操作中止（{type(error).__name__}）。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
