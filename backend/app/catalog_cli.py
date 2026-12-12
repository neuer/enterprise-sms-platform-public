"""接收端一次性容器入口，仅在管理员控制终端执行。"""

from __future__ import annotations

import asyncio
import getpass
import sys
from functools import partial
from pathlib import Path

from cryptography.exceptions import InvalidSignature, InvalidTag
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app import first_app_cli as console
from app.api.admin_step_up import get_admin_step_up_service
from app.api.apps import get_app_management_service
from app.catalog_bundle import MAX_BYTES
from app.catalog_import import Transfer, restore_catalog
from app.core.auth.runtime import get_auth_facade
from app.core.errors import ApiError


def load_transfer() -> Transfer:
    """从一次性只读挂载接收密封文件与独立验签材料。"""
    folder = Path("/run/secrets")
    with (folder / "catalog_target").open("rb") as handle:
        material = handle.read(129)
    if len(material) != 128:
        raise ValueError("invalid target material")
    with (folder / "catalog_blob").open("rb") as handle:
        blob = handle.read(MAX_BYTES + 1)
    return Transfer(blob, material[:64], material[64:96], material[96:])


async def import_catalog() -> None:
    """登录并将一次授权绑定到不可变的已验签配置包。"""
    transfer = await asyncio.to_thread(load_transfer)
    catalog = transfer.decode()
    intent = transfer.intent()
    async with console.console_session() as (actor, token):
        service = await get_app_management_service(actor)
        print(f"待核对签名 {len(catalog.signs)} 条、模板 {len(catalog.templates)} 条。")
        step_up = get_admin_step_up_service(actor, get_auth_facade())
        password = await asyncio.to_thread(console._hidden, "再次输入管理员密码，确认导入：")
        grant = await console._on_capacity(partial(
            step_up.issue, claims=actor, password=password, ip=console.CONSOLE_IP, intent=intent,
        ))
        del password
        authorization = await step_up.consume(
            grant, claims=actor, access_token=token, ip=console.CONSOLE_IP, intent=intent,
        )
        changed = await restore_catalog(transfer, actor, service, authorization)
        print("导入并核对完成。" if changed else "已导入，复核一致。", flush=True)


def main() -> int:
    if len(sys.argv) != 1 or not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("请从交互终端运行 catalog-import。", file=sys.stderr)
        return 2
    try:
        asyncio.run(console._run(import_catalog))
    except (ApiError, ValueError, RuntimeError, OSError, EOFError, KeyboardInterrupt, RedisError,
            SQLAlchemyError, InvalidSignature, InvalidTag, getpass.GetPassWarning) as error:
        print(f"导入中止（{type(error).__name__}）。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
