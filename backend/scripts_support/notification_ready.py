"""仅在当前 API 内复验唯一迁移头、暗态及完整数据库合同，不提供网络入口。"""

from __future__ import annotations

import asyncio
import sys

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.health import expected_migration_head
from app.notify import release
from app.settings import get_settings


async def verify(expected: str) -> None:
    """不使用缓存的健康结果，通过受理角色读取当前库。"""
    settings = get_settings()
    if (
        settings.sms_component != "api"
        or expected not in (release.OLD, release.NEW)
        or expected_migration_head() != release.NEW
        or release.access_mode(
            expected,
            settings.notify_flags,
            settings.notify_approved_flags,
            settings.is_production,
        )
        not in ("dark", "v1_only")
    ):
        raise RuntimeError("not a compatible dark API")
    engine = create_async_engine(settings.database_url_for("accept"), poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            row = (await connection.execute(text(release.HEAD_QUERY))).mappings().one()
            if release.unique_revision(row["cnt"], row["rev"]) != expected:
                raise RuntimeError("database revision mismatch")
            if expected == release.NEW:
                await release.verify_foundation(connection)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(verify(sys.argv[1]))
    except Exception:
        raise SystemExit("notification readiness rejected") from None
