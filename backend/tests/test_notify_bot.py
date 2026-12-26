"""机器人只能使用获批的唯一底层账号。测试拒绝访问真实网络。"""

from __future__ import annotations

import os
import runpy
from pathlib import Path

import pytest

from app.channels import bot, wecom
from app.channels.invocation import DENIED, UNKNOWN, Material, PolicyError
from app.channels.transport import MockReply, MockWire
from app.notify.plan import encode
from tests.support.notify_transport import config as config
from tests.support.notify_transport import no_sockets as no_sockets
from tests.support.notify_transport import permit


def pace(values: list[int], count: int = 20) -> dict[str, object]:
    path = Path(__file__).resolve().parents[2] / "scripts" / "notify_pacing.py"
    return runpy.run_path(str(path))["measure"](values, count)


def test_rolling_exhaustive_and_stalled_samples() -> None:
    times = [1000000 + 3334000000 * i for i in range(20)]
    allowed = pace(times)
    assert allowed["max_in_60s"] == 18 and allowed["min_ns"] == 3334000000
    for invalid in (times[1:], times[:-1], times[::-1], times[:-1] + [times[-1] - 1], times * 2):
        with pytest.raises(ValueError):
            pace(invalid)
    assert pace(times[:5] + [t + 80000000000 for t in times[5:]])["max_in_60s"] == 15


async def test_bot_only_use_once(config, monkeypatch) -> None:
    monkeypatch.setattr(bot, "_CREDENTIALS", wecom._CREDENTIALS)
    wire = MockWire()
    ticket = permit(channel="wecom_bot", bucket=bot.bucket("oncall"))
    body = Material("oncall", "告警")
    assert await bot.deliver(config, ticket, Material("other", "告警"), wire) == DENIED
    result = await bot.deliver(config, ticket, body, wire)
    assert result.outcome == "accepted_by_provider"
    assert await bot.deliver(config, ticket, body, wire) == DENIED
    assert wire.operations == ["robot"]
    for denied in ("@all", "@所有人", "x" * (2048 + 1), "1" + "2" * 10, "x\u0000x"):
        trial = permit(channel="wecom_bot", bucket=bot.bucket("oncall"))
        assert (
            await bot.deliver(config, trial, Material("oncall", denied), wire) == wecom.POST_CHECK
        )
    for raw in ({"errcode": False}, {"errcode": 45009}, {"errcode": 0, "invaliduser": "fixture"}):
        other = MockWire([MockReply(body=encode(raw))])
        trial = permit(channel="wecom_bot", bucket=bot.bucket("oncall"))
        assert await bot.deliver(config, trial, body, other) == UNKNOWN
        assert other.operations == ["robot"]


def test_account_alias_split_forbidden(config, monkeypatch) -> None:
    monkeypatch.setattr(bot, "_CREDENTIALS", wecom._CREDENTIALS)
    key = os.urandom(24).hex()
    real = config.model_copy(update={"channel_mock": False})
    for tokens in ({"one": key, "two": key}, {"one": key, "two": key.upper()}, {"one": "bad"}):
        wecom._CREDENTIALS.write_bytes(encode({"bots": tokens}))
        with pytest.raises(PolicyError):
            bot._credential(real, "one")
    for bad in ("../other", "https://other", "", "Upper", "1" + "2" * 10, "account:other"):
        with pytest.raises(PolicyError):
            bot.bucket(bad)
