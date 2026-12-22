"""只读核账命令。使用 api 容器既有受理角色和可见列，无通道连接。"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date
from typing import Never

from sqlalchemy.exc import SQLAlchemyError

from app.core.runtime_resources import close_runtime_resources
from app.services.notify.shadow import reconcile_day
from app.settings import get_settings


async def check(day: date) -> int:
    """输出聚合 JSON。退出码 2 表示仍有差异、未决或无样本，1 表示不可验证。"""
    try:
        cfg = get_settings()
        if (
            cfg.sms_component != "api"
            or cfg.is_production
            or not (cfg.channel_mock and cfg.vendor_mock)
        ):
            raise ValueError("isolated api only")
        result = await reconcile_day(day)
        print(
            json.dumps(
                {"environment": "MOCK", "read_only": True, **result.public()}, sort_keys=True
            )
        )
        return 0 if result.comparable else 2
    finally:
        await close_runtime_resources()


class _DayParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        # argparse 默认用 2 表示参数错误，本命令的 2 只留给已取得的快照。
        raise ValueError("invalid arguments")


def main() -> int:
    parser = _DayParser(description="按上海自然日核对隔离环境通知账务")
    parser.add_argument("day", metavar="YYYY-MM-DD")
    try:
        raw = parser.parse_args().day
        day = date.fromisoformat(raw)
        if day.isoformat() != raw or day == date.max:
            raise ValueError("invalid day")
    except ValueError:
        print("请提供一个有效的上海自然日（YYYY-MM-DD），且须能确定次日零点", file=sys.stderr)
        return 1
    try:
        return asyncio.run(check(day))
    except (SQLAlchemyError, ValueError, OSError, RuntimeError):
        print("隔离环境或快照不可验证，禁止判为核账通过", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
