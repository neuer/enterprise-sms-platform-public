"""业务量只认原生来源与通知父单，财务实耗保留短信桥接。"""

from datetime import date

import pytest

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


def test_closed_view_separates_unknown_from_success_denominator() -> None:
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
