"""仅由预载作业恢复节拍。消费路径从未获得 SCRIPT LOAD 权限。"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol
from uuid import UUID

from redis.exceptions import RedisError

SCRIPT = Path(__file__).with_name("pacer.lua").read_bytes()
# Redis EVALSHA 协议中的脚本标识。不能由远端标记指定可执行脚本。
SCRIPT_ID = hashlib.sha1(SCRIPT, usedforsecurity=False).hexdigest()
MARKER = "ch_script:v1"
LIMIT = 0.2


class Connection(Protocol):
    async def execute_command(self, *args: str | bytes | int) -> object: ...


class PacerOffline(RuntimeError):
    """控制域未证实可用，调用方不得开始外呼。"""


def _matches(value: object) -> bool:
    return value in (SCRIPT_ID, SCRIPT_ID.encode("ascii"))


async def preload(loader: Connection, rebuild: Callable[[], Awaitable[None]]) -> None:
    """先封闭再预载，等 PG 近期尝试投影恢复成功才发布标记。"""
    async with asyncio.timeout(LIMIT):
        await loader.execute_command("SET", MARKER, "rebuilding")
        if not _matches(await loader.execute_command("SCRIPT", "LOAD", SCRIPT)):
            raise PacerOffline
    await rebuild()
    async with asyncio.timeout(LIMIT):
        await loader.execute_command("SET", MARKER, SCRIPT_ID)
        if not _matches(await loader.execute_command("GET", MARKER)):
            raise PacerOffline


async def reserve(ctrl: Connection, bucket: str, attempt: UUID) -> bool:
    """按全调用 200ms 截止。缺脚本、重建中或返回不明均暂停新增调用。"""
    if not re.fullmatch("[a-f0-9]{64}", bucket):
        raise ValueError("invalid channel bucket")
    deadline = asyncio.get_running_loop().time() + LIMIT
    try:
        async with asyncio.timeout_at(deadline):
            if not _matches(await ctrl.execute_command("GET", MARKER)):
                raise PacerOffline
            result = await ctrl.execute_command(
                "EVALSHA", SCRIPT_ID, 1, "ch_rl:" + bucket, str(attempt)
            )
            if type(result) is not int or result not in (0, 1):
                raise PacerOffline
            if not _matches(await ctrl.execute_command("GET", MARKER)):
                raise PacerOffline
            if asyncio.get_running_loop().time() >= deadline:
                raise PacerOffline
            return result == 1
    except (RedisError, OSError, TimeoutError) as exc:
        raise PacerOffline from exc


def scoped_bucket(bucket: str) -> str:
    if not bucket or len(bucket) > 64:
        raise ValueError("invalid provider bucket")
    return hashlib.sha256(bucket.encode()).hexdigest()
