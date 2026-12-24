"""度量程序的合成反例，不能作为实测样本。"""

from __future__ import annotations

import io
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.test_notify_perf import samples

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from notify_capacity import Gauge, evaluate  # noqa: E402
from notify_resources import Sampler, summary  # noqa: E402
from perf_smoke import PerformanceFailure  # noqa: E402


def stamp(n: float) -> str:
    return (datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=n)).isoformat()


def mock_waves() -> list[dict]:
    def response() -> dict:
        return dict(status=200, ok=True, size=260, ms=50)

    return [
        dict(
            start=stamp(i),
            gauge=dict(
                start=stamp(i + 0.2),
                end=stamp(i + 0.25),
                http=[503, 503],
                media=["text/html"] * 2,
                size=[146, 146],
            ),
            release=stamp(i + 0.3),
            end=stamp(i + 0.4),
            rest_v2=[response() for _ in range(8)],
            mcp=[response() for _ in range(8)],
        )
        for i in range(120)
    ]


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "partial",
        "missing",
        "bypass",
        "fake",
        "empty",
        "overlap",
        "low",
        "gap",
        "absent",
        "v1",
        "v2",
        "failed",
        "budget",
        "error",
        "timezone",
    ],
)
def test_no_partial_wave_or_failed_call_can_pass(change: str) -> None:
    old = samples("stress")
    for i, k in enumerate(("acceptance", "mixed")):
        old["stages"][k].update(start=stamp(i * 60), end=stamp(i * 60 + 60))
    rows = mock_waves()
    if change == "none":
        result = evaluate(old, rows)
        assert result["mixed"]["double_full"] == 60
        assert result["mcp"]["accepted"] == 960
        return
    if change == "partial":
        rows[-1]["mcp"].pop()
    if change == "missing":
        rows[1]["rest_v2"] = []
    if change == "bypass":
        rows[55]["gauge"]["http"][1] = 401
    if change == "empty":
        rows[9]["gauge"]["size"][1] = 0
    if change == "fake":
        rows[27]["gauge"]["media"][0] = "application/json"
    if change == "overlap":
        rows[66]["start"] = rows[65]["start"]
    if change == "low":
        rows[:24] = []
    if change == "gap":
        rows[60:67] = []
    if change == "absent":
        rows = []
    if change == "v1":
        old["stages"]["mixed"]["samples_ms"].pop()
    if change == "v2":
        rows[5]["rest_v2"][3]["status"] = 429
    if change == "failed":
        rows[11]["mcp"][7]["ok"] = False
    if change == "budget":
        rows[25]["mcp"][3]["size"] = 7901
    if change == "error":
        rows[46]["rest_v2"][6]["status"] = 500
    if change == "timezone":
        rows[59]["start"] = stamp(59)[:-6]
    with pytest.raises(PerformanceFailure):
        evaluate(old, rows)


@pytest.mark.parametrize(
    "change", ["none", "auth", "accept", "sampling", "peak", "rss", "pg", "redis", "unstressed"]
)
def test_resource_ceiling_and_pool_evidence(change: str) -> None:
    rows = [
        dict(
            t=i,
            clients=30,
            active=5,
            blockers=0,
            old_work=15,
            new_work=0,
            old_age=0.7,
            new_age=0,
            busy_pool=3,
            accept_pool=4,
            auth_pool=2,
            control=(10, 80),
            broker=(50, 100),
        )
        for i in range(130)
    ]
    peak = 520 * 1024 * 1024
    if change == "none":
        result = summary(rows, peak, True)
        assert result["peak_MiB"] == 520 and result["maxima"]["control_max_fraction"] == 0.125
        return
    if change == "auth":
        rows[0]["auth_pool"] = 3
    if change == "accept":
        rows[12]["accept_pool"] = 5
    if change == "sampling":
        rows[11:19] = []
    if change == "peak":
        peak += 1
    if change == "rss":
        peak = 0
    if change == "pg":
        rows[-1]["clients"] = 0
    if change == "redis":
        rows[2]["broker"] = (21, 0)
    if change == "unstressed":
        for r in rows:
            r.update(busy_pool=0, accept_pool=0, auth_pool=0)
    with pytest.raises(PerformanceFailure):
        summary(rows, peak, True)


def test_datastore_probe_uses_only_the_mounted_domain() -> None:
    """采集器分域读取，启动参数和采集结果均无需传递密码。"""
    probe = Sampler("disposable")
    assert probe.broker[3] == "disposable-outbox-dispatcher-1"
    assert probe.control[3] == "disposable-api-1"
    assert probe.broker[-1] == "broker" and probe.control[-1] == "control"
    assert probe.control[-2] == probe.broker[-2]
    assert "redis://" not in " ".join(probe.broker + probe.control)


def test_gauge_distinguishes_empty_mcp_challenge_from_overflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MCP 401 挑战有空正文。只有两份非空的代理 503 才能证明满载。"""
    monkeypatch.setenv("SMS_INGRESS_SUBNET", "10.0.0.0/24")
    monkeypatch.setattr(
        "notify_capacity.g2_loopback.ingress_address",
        lambda project, second: "10.0.0.2" if second else "10.0.0.3",
    )
    origin = "10.0.0.4"

    def probe(body: list[int], status: int = 401) -> list[int]:
        media = "application/json" if status == 401 else "text/html"
        rows = [[origin, status, media, n] for n in body]
        meter = Gauge(io.StringIO(), io.StringIO(json.dumps(rows)), "mock")
        return meter.sample(status == 503)["http"]

    assert probe([68, 0]) == [401, 401]
    assert probe([120, 120], 503) == [503, 503]
    for sizes in ([0, 0], [68, 1], [4096, 0]):
        with pytest.raises(PerformanceFailure):
            probe(sizes)
    with pytest.raises(PerformanceFailure):
        probe([120, 0], 503)
