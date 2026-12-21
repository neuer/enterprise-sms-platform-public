"""节拍恢复管道。预载、事实读取与投影分别以三个不同身份执行。"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections.abc import Mapping
from time import monotonic
from typing import cast
from uuid import UUID, uuid4

from redis.asyncio import Redis
from sqlalchemy import text

from app.channels.pacer import (
    LIMIT,
    MARKER,
    SCRIPT,
    SCRIPT_ID,
    Connection,
    PacerOffline,
    scoped_bucket,
)
from app.settings import get_settings

MAX_ROWS = 5000
MAX_BYTES = 1024 * 1024


def valid_nonce(nonce: object) -> str:
    if not isinstance(nonce, str) or not re.fullmatch("[0-9a-f]{32}", nonce):
        raise PacerOffline
    return nonce


def read() -> dict[str, object]:
    data = sys.stdin.buffer.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise PacerOffline
    packet = json.loads(data)
    if type(packet) is not dict:
        raise PacerOffline
    return packet


def send(**packet: object) -> None:
    print(json.dumps(packet, separators=(",", ":")), flush=True)


async def snapshot() -> None:
    """只读 PG 最后一分钟的实际开始事件，不允许读取凭据和密文列。"""
    from app.core.auth.notify import notify_pool
    from app.core.runtime_resources import close_runtime_resources
    from app.notify.release import HEAD_QUERY, NEW, unique_revision, verify_foundation

    nonce = valid_nonce(read().get("nonce"))
    try:
        async with notify_pool("accept").begin() as db:
            head = (await db.execute(text(HEAD_QUERY))).one()
            if unique_revision(head.cnt, head.rev) != NEW:
                raise PacerOffline
            await verify_foundation(db)
            rows = (
                await db.execute(
                    text("""
                SELECT provider_bucket_id,attempt_id,
                       floor(extract(epoch FROM invoke_started_at)*1000)::bigint AS ms,
                       invoke_started_at>statement_timestamp() AS future
                FROM notify_leg_attempt
                WHERE invoke_started_at>statement_timestamp()-interval '60 seconds'
                ORDER BY invoke_started_at,attempt_id LIMIT 5001
            """)
                )
            ).all()
            if len(rows) > MAX_ROWS or any(r.future for r in rows):
                raise PacerOffline
            starts = [[scoped_bucket(r.provider_bucket_id), str(r.attempt_id), r.ms] for r in rows]
        send(nonce=nonce, rows=starts, count=len(starts))
    finally:
        await close_runtime_resources()


async def _one(client: Connection, *args: str | bytes | int) -> object:
    async with asyncio.timeout(LIMIT):
        return await client.execute_command(*args)


async def _check(client: Connection, nonce: str) -> None:
    if await _one(client, "GET", MARKER) != ("rebuilding:" + nonce).encode():
        raise PacerOffline


async def project(client: Connection, packet: Mapping[str, object]) -> tuple[str, int]:
    """仅作单调补足。控制域若已持有更新的开始时刻，不得将其回拨。"""
    nonce = valid_nonce(packet.get("nonce"))
    rows = packet.get("rows")
    if (
        not isinstance(rows, list)
        or type(packet.get("count")) is not int
        or len(rows) != packet["count"]
        or len(rows) > MAX_ROWS
    ):
        raise PacerOffline
    await _check(client, nonce)
    seen = set()
    for row in rows:
        if not isinstance(row, list) or len(row) != 3:
            raise PacerOffline
        bucket, ref, ms = row
        if (
            not isinstance(bucket, str)
            or not re.fullmatch("[0-9a-f]{64}", bucket)
            or not isinstance(ref, str)
            or str(UUID(ref)) != ref
            or ref in seen
            or type(ms) is not int
            or ms <= 0
        ):
            raise PacerOffline
        seen.add(ref)
        key = "ch_rl:" + bucket
        if await _one(client, "ZADD", key, "GT", ms, ref) not in (0, 1):
            raise PacerOffline
        if await _one(client, "PEXPIRE", key, 120000) != 1:
            raise PacerOffline
    await _check(client, nonce)
    return nonce, len(rows)


async def _script(client: Connection) -> None:
    if await _one(client, "SCRIPT", "LOAD", SCRIPT) != SCRIPT_ID.encode():
        raise PacerOffline


async def run(op: str) -> None:
    """读取通道开关只靠 Redis 标记。失败不会发布新的可用标记。"""
    settings = get_settings()
    if op == "snapshot" and settings.sms_component == "api":
        await snapshot()
        return
    if (op, settings.sms_component) not in (
        ("begin", "channel-loader"),
        ("seal", "channel-loader"),
        ("project", "channel"),
    ):
        raise PacerOffline
    async with Redis.from_url(settings.redis_control_url) as conn:
        client = cast(Connection, conn)
        if op == "begin":
            nonce = uuid4().hex
            await _one(client, "SET", MARKER, "rebuilding:" + nonce)
            await _check(client, nonce)
            await _script(client)
            send(nonce=nonce)
        elif op == "project":
            started = monotonic()
            nonce, n = await project(client, read())
            send(nonce=nonce, verified=n, elapsed_ms=round((monotonic() - started) * 1000))
        else:
            packet = read()
            nonce = valid_nonce(packet.get("nonce"))
            size = packet.get("verified")
            elapsed = packet.get("elapsed_ms")
            if type(size) is not int or type(elapsed) is not int or not 0 <= size <= MAX_ROWS:
                raise PacerOffline
            await _script(client)
            await _check(client, nonce)
            await _one(client, "SET", MARKER, SCRIPT_ID)
            if await _one(client, "GET", MARKER) != SCRIPT_ID.encode():
                raise PacerOffline
            print("PACER RESTORED", size, "rows", elapsed, "ms")


if __name__ == "__main__":
    try:
        asyncio.run(run(sys.argv[1]))
    except Exception:
        raise SystemExit("channel pacer recovery unavailable") from None
