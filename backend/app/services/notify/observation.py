"""隔离演练的七日判据。只返回模拟决策，不改运行配置，无生产放行路径。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

from app.services.notify.shadow import Snapshot

type Stage = Literal["frozen", "shadow", "pilot", "backup"]

# 只对父单自身的创建日核总数。跨日桥接按物理消息创建日计算，不能直接与父单数相减。
_TERMINAL = (
    "delivered_orders",
    "provider_accepted_orders",
    "partial_orders",
    "failed_orders",
    "unknown_orders",
    "rejected_orders",
    "cancelled_orders",
    "expired_orders",
)


@dataclass(frozen=True, slots=True)
class MockObservation:
    day: date
    sample: Snapshot
    acknowledged: bool


@dataclass(frozen=True, slots=True)
class MockGate:
    checked: int
    stage: Stage
    reason: str

    def public(self) -> dict[str, object]:
        return {
            "mode": "MOCK",
            "passed_days": self.checked,
            "stage": self.stage,
            "reason": self.reason,
            "would_enable_backup": self.stage == "backup",
            "production_authorized": False,
        }


def simulate(
    start: date,
    rows: list[MockObservation],
    *,
    approved_app: int | None = None,
    active_apps: tuple[int, ...] = (),
    budget: int = 0,
    approved_limit: int = 0,
    separate_approval: bool = False,
    shutdown: bool = False,
) -> MockGate:
    """每次按完整窗口重算，缺日、差异、未知或无独立模拟回执立即关闭备用。"""
    if shutdown is not False:
        return MockGate(0, "frozen", "closed")
    if (
        type(start) is not date
        or start > date.max - timedelta(days=6)
        or type(rows) is not list
        or len(rows) > 7
    ):
        return MockGate(0, "frozen", "window")
    for n in range(7):
        if len(rows) <= n:
            return MockGate(n, "frozen", "missing")
        row = rows[n]
        if type(row) is not MockObservation or type(row.sample) is not Snapshot:
            return MockGate(n, "frozen", "source")
        sample = row.sample
        if row.day != start + timedelta(days=n) or sample.day != row.day:
            return MockGate(n, "frozen", "date")
        if row.acknowledged is not True:
            return MockGate(n, "frozen", "alarm")
        c = sample.counts
        if type(c) is not dict:
            return MockGate(n, "frozen", "malformed")
        try:
            if any(type(value) is not int or value < 0 for value in c.values()):
                return MockGate(n, "frozen", "malformed")
            if not sample.comparable or c["unknown_orders"] or c["unknown_sms"]:
                return MockGate(n, "frozen", "mismatch")
            # 此演练额外要求每天均有可勾稽的桥接实耗，不能拿空白财务明细放行。
            if not (
                sum(c[name] for name in _TERMINAL) == c["orders"]
                and c["legs"] >= c["orders"]
                and 0 < c["sms_legs"] == c["bridges"] <= c["batches"]
                and c["sms_legs"] <= c["billed"] <= c["physical_segments"]
                and c["delivered_sms"] + c["failed_sms"] == c["sms_legs"]
            ):
                return MockGate(n, "frozen", "no_evidence")
        except (KeyError, TypeError, ValueError):
            return MockGate(n, "frozen", "malformed")
    if approved_app is None and not active_apps and not budget and separate_approval is False:
        return MockGate(7, "shadow", "shadow_only")
    if (
        type(approved_app) is not int
        or approved_app <= 0
        or active_apps != (approved_app,)
        or type(active_apps[0]) is not int
        or type(budget) is not int
        or type(approved_limit) is not int
        or not 0 < budget <= approved_limit
    ):
        return MockGate(7, "frozen", "scope")
    if separate_approval is not True:
        return MockGate(7, "pilot", "pilot_only")
    return MockGate(7, "backup", "mock_only")
