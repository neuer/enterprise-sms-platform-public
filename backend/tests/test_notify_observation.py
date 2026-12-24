"""逐项剔除证据，绝不允许以历史样本复用现场授权。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

import pytest

from app.services.notify.observation import MockObservation, simulate
from app.services.notify.shadow import _DIFFERENCES, Snapshot

START = date(2006, 10, 8)
CAP = dict(approved_app=751, active_apps=(751,), budget=2, approved_limit=3)


def rows():
    facts = {
        **dict.fromkeys(_DIFFERENCES, 0),
        "sms_legs": 1,
        "bridges": 1,
        "batches": 1,
        "delivered_sms": 1,
        "failed_sms": 0,
        "unknown_sms": 0,
        "orders": 1,
        "legs": 1,
        "pending": 0,
        "unknown_orders": 0,
        "provider_accepted_orders": 0,
        "partial_orders": 0,
        "delivered_orders": 1,
        "failed_orders": 0,
        "cancelled_orders": 0,
        "rejected_orders": 0,
        "expired_orders": 0,
        "ledger_segments": 2,
        "billed": 2,
        "physical_segments": 2,
        "snapshot_segments": 2,
    }
    dates = [START + timedelta(days=i) for i in range(7)]
    return [MockObservation(day, Snapshot(day, dict(facts)), True) for day in dates]


@pytest.mark.parametrize("day", range(7))
@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "duplicate",
        "wrong_day",
        "no_ack",
        "blank",
        "unknown",
        "open",
        "unmatched",
        "mismatch",
        "missing_key",
        "bad_type",
        "historical",
        "zero_physical",
        "missing_batch",
        "missing_leg",
        "duplicate_origin",
        "underbilled",
        "missing_parent_total",
        "overstated_delivery",
        "missing_terminal",
        "conflicting_terminal",
        "malformed_counts",
    ],
)
def test_any_missing_or_bad_day_stops_mock_backup(day, case):
    week = rows()
    entry = week[day]
    if case == "missing":
        del week[day]
    elif case == "duplicate":
        week[day] = week[(day - 1) % 7]
    elif case == "wrong_day":
        week[day] = replace(entry, day=entry.day + timedelta(days=10))
    elif case == "no_ack":
        week[day] = replace(entry, acknowledged=False)
    elif case == "missing_key":
        del entry.sample.counts["billed"]
    elif case == "missing_parent_total":
        del entry.sample.counts["provider_accepted_orders"]
    elif case == "malformed_counts":
        week[day] = replace(entry, sample=Snapshot(entry.day, []))
    elif case == "historical":
        week[day] = entry.sample
    else:
        changes = {
            "zero_physical": {"physical_segments": 0, "snapshot_segments": 0},
            "missing_batch": {"batches": 0},
            "missing_leg": {"orders": 2},
            "duplicate_origin": {"bridges": 2, "batches": 2},
            "underbilled": {"sms_legs": 3, "batches": 3, "bridges": 3, "delivered_sms": 3},
            "overstated_delivery": {"delivered_orders": 2},
            "missing_terminal": {"delivered_orders": 0},
            "conflicting_terminal": {"cancelled_orders": 1},
            "blank": {"orders": 0},
            "unknown": {"unknown_sms": 1},
            "open": {"pending": 2},
            "unmatched": {"unmatched": 1},
            "mismatch": {"billed": 3},
            "bad_type": {"legs": True},
        }
        entry.sample.counts.update(changes[case])
    result = simulate(START, week, **CAP, separate_approval=True)
    assert result.checked == day and result.stage == "frozen"
    assert result.public()["would_enable_backup"] is False


def test_pilot_cannot_grant_or_elevate():
    good = rows()
    assert simulate(START, good, **CAP, separate_approval=True, shutdown=True).stage == "frozen"
    assert simulate(START, good).stage == "shadow"
    assert simulate(START, good, **CAP).stage == "pilot"
    result = simulate(START, good, **CAP, separate_approval=True)
    assert result.stage == "backup" and result.public()["production_authorized"] is False
    for changes in [
        dict(approved_app=11),
        dict(active_apps=()),
        dict(approved_limit=0),
        dict(active_apps=(751, 752)),
        dict(budget=4),
        dict(approved_app=None),
        dict(budget=True),
    ]:
        assert simulate(START, good, **{**CAP, **changes}, separate_approval=True).stage == "frozen"
    assert simulate(START, good + good[:1]).stage == "frozen"


def test_native_sms_and_cross_day_physical_activity_do_not_inflate_order_count():
    samples = rows()
    # 物理日有前一天创建的父单和一个原生批次。当日业务订单数无需等于物理批次数。
    for sample in samples:
        sample.sample.counts.update(
            sms_legs=2,
            delivered_sms=2,
            bridges=2,
            batches=3,
            physical_segments=5,
            snapshot_segments=5,
            billed=4,
            ledger_segments=4,
        )
    assert simulate(START, samples, **CAP, separate_approval=True).stage == "backup"


def test_unrepresentable_or_invalid_calendar_cannot_grant() -> None:
    assert simulate(date.max, rows(), **CAP).stage == "frozen"
    assert simulate(START, None, **CAP).stage == "frozen"
    assert simulate(START, tuple(rows()), **CAP).stage == "frozen"
