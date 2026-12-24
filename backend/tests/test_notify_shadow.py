"""业务量只认原生来源与通知父单，财务实耗保留短信桥接。"""

import json
import sys
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import SQLAlchemyError

from app import notify_shadow
from app.services.anomaly import GatewaySample
from app.services.notify.shadow import _DIFFERENCES, Snapshot
from app.services.stats import notification_business_total


def test_physical_sms_is_not_a_second_business_order() -> None:
    assert notification_business_total(1, 1, 1) == 1
    assert notification_business_total(0, 2, 1) == 1
    assert notification_business_total(0, 1, 1) == 0
    assert notification_business_total(5, 7, 3) == 9
    for args in [(-1, 0, 0), (3, 1, 2), (True, 1, 1)]:
        with pytest.raises(ValueError):
            notification_business_total(*args)


def _counts() -> dict[str, int]:
    counts = dict.fromkeys(_DIFFERENCES, 0)
    counts.update(
        orders=30,
        legs=30,
        pending=0,
        batches=30,
        bridges=30,
        unknown_orders=26,
        billed=30,
        ledger_segments=30,
        physical_segments=30,
        snapshot_segments=30,
        delivered_orders=1,
        failed_orders=3,
        delivered_sms=2,
        failed_sms=2,
        unknown_sms=26,
    )
    return counts


def test_closed_view_separates_unknown_from_success_denominator() -> None:
    counts = _counts()
    clean = Snapshot(date(2026, 12, 22), counts)
    assert clean.comparable
    assert clean.public()["business"] == 30
    assert clean.public()["order_success_rate"] == 0.25
    assert clean.public()["sms_success_rate"] == 0.5
    for change in (*_DIFFERENCES, "pending", "billed", "snapshot_segments"):
        assert not Snapshot(clean.day, {**counts, change: 1}).comparable


@pytest.mark.parametrize(
    ("age", "unknown", "stale", "expected"),
    [
        (59, 0, 0, ()),
        (60, 0, 0, ("notify_queue_age",)),
        (1, 1, 0, ("notify_unknown",)),
        (0, 0, 1, ("notify_heartbeat",)),
        (88, 1, 4, ("notify_queue_age", "notify_unknown", "notify_heartbeat")),
    ],
)
def test_queue_age_and_unknown_rate(age, unknown, stale, expected):
    sample = GatewaySample(20000, unknown, age, 60, stale)
    assert sample.problems() == expected
    assert sample.unknown_bps == int(bool(unknown))
    assert not GatewaySample(0, 0, 0, 60, 0).problems()
    with pytest.raises(ValueError):
        GatewaySample(0, 1, 0, 60, 0)


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["20261222"],
        ["2026-W52-2"],
        ["2026-02-29"],
        ["9999-12-31"],
        ["2026-12-22", "extra-argument"],
    ],
)
def test_shadow_cli_invalid_day_is_never_evidence(monkeypatch, capsys, args) -> None:
    """格式错误和越界不能当成已做核账的退出码 2，也不应回显任意参数。"""
    monkeypatch.setattr(sys, "argv", ["notify_shadow", *args])
    probe = AsyncMock(return_value=0)
    monkeypatch.setattr(notify_shadow, "check", probe)
    assert notify_shadow.main() == 1
    probe.assert_not_awaited()
    out = capsys.readouterr()
    assert not out.out and "YYYY-MM-DD" in out.err and "extra-argument" not in out.err


@pytest.mark.parametrize(
    "override",
    [
        {"is_production": True},
        {"sms_component": "worker"},
        {"vendor_mock": False},
        {"channel_mock": False},
        {},
    ],
)
def test_shadow_cli_unavailable_never_emits_a_snapshot(monkeypatch, capsys, override) -> None:
    cfg = dict(sms_component="api", is_production=False, channel_mock=True, vendor_mock=True)
    monkeypatch.setattr(sys, "argv", ["notify_shadow", "2024-02-29"])
    monkeypatch.setattr(notify_shadow, "get_settings", lambda: SimpleNamespace(**(cfg | override)))
    read = AsyncMock(side_effect=SQLAlchemyError("private driver detail"))
    close = AsyncMock()
    monkeypatch.setattr(notify_shadow, "reconcile_day", read)
    monkeypatch.setattr(notify_shadow, "close_runtime_resources", close)
    assert notify_shadow.main() == 1
    if override:
        read.assert_not_awaited()
    else:
        read.assert_awaited_once_with(date(2024, 2, 29))
    close.assert_awaited_once()
    out = capsys.readouterr()
    assert not out.out and "不可验证" in out.err and "private driver detail" not in out.err


@pytest.mark.parametrize(("pending", "code"), [(0, 0), (1, 2)])
def test_shadow_cli_emits_only_aggregate_evidence(monkeypatch, capsys, pending, code) -> None:
    cfg = SimpleNamespace(
        sms_component="api", is_production=False, channel_mock=True, vendor_mock=True
    )
    monkeypatch.setattr(sys, "argv", ["notify_shadow", "2024-02-29"])
    monkeypatch.setattr(notify_shadow, "get_settings", lambda: cfg)
    snapshot = Snapshot(date(2024, 2, 29), {**_counts(), "pending": pending})
    read = AsyncMock(return_value=snapshot)
    close = AsyncMock()
    monkeypatch.setattr(notify_shadow, "reconcile_day", read)
    monkeypatch.setattr(notify_shadow, "close_runtime_resources", close)
    assert notify_shadow.main() == code
    read.assert_awaited_once_with(snapshot.day)
    close.assert_awaited_once()
    out = capsys.readouterr()
    assert not out.err
    assert json.loads(out.out) == {"environment": "MOCK", "read_only": True, **snapshot.public()}
