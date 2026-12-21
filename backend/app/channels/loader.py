"""一次性载入节拍脚本。只持控制域预载身份，不具备消费、外呼或读取 PG 的能力。"""

from __future__ import annotations

import asyncio

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.channels.pacer import LIMIT, MARKER, SCRIPT, SCRIPT_ID, PacerOffline
from app.settings import get_settings


async def stage() -> None:
    """预载先保持关闭，只有补齐 PG 最近调用投影才能发布可用标记。"""
    settings = get_settings()
    if settings.sms_component != "channel-loader":
        raise PacerOffline
    async with Redis.from_url(settings.redis_control_url) as client, asyncio.timeout(LIMIT):
        await client.execute_command("SET", MARKER, "rebuilding")
        if await client.execute_command("SCRIPT", "LOAD", SCRIPT) not in (
            SCRIPT_ID,
            SCRIPT_ID.encode(),
        ):
            raise PacerOffline


if __name__ == "__main__":
    try:
        asyncio.run(stage())
    except (PacerOffline, TimeoutError, RedisError, RuntimeError, OSError, ValueError):
        raise SystemExit("channel script unavailable") from None
