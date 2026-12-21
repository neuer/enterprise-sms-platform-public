"""性能门槛用原始请求分母和完整同组样本验证。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from notify_perf import EXPECTED, PerformanceFailure, compare, validate  # noqa: E402


def samples(group: str, milliseconds: int = 100) -> dict:
    return {
        "group": group,
        "run": "isolated",
        "project": "fixture",
        "source": {"build": "v1"},
        "settings": {
            "cleanup_workers": 4,
            "drain_timeout_s": 480,
            "acceptance_rps": 30,
            "acceptance_seconds": 60,
            "mixed_seconds": 60,
        },
        "images": dict.fromkeys(
            ("web", "postgres", "redis", "worker-realtime", "mock-vendor"), "v1"
        ),
        "status": "ok",
        "http": dict(EXPECTED),
        "rejected": {},
        "by_source": [1921, 1920],
        "result": {"cancelled_scheduled_batches": 1800, "drain_seconds": 1},
        "stages": {
            name: {
                "elapsed_seconds": 60,
                "expected": n,
                "issued": n,
                "samples": k,
                "largest_lag_ms": 5,
                "samples_ms": [milliseconds] * k,
                "latency_ms": {"p95": milliseconds},
            }
            for name, n, k in (("acceptance", 1800, 1800), ("mixed", 240, 60))
        },
    }


@pytest.mark.parametrize(
    "kind",
    ["one-source", "missing", "5xx", "429", "2000", "lag", "p95", "timing", "settings"],
)
def test_full_group_rejects_degradation_and_lost_samples(kind: str) -> None:
    batch = [samples(name) for name in ("before", "during", "after")]
    assert compare(batch)["rounds"] == 1
    mid = batch[1]
    if kind == "one-source":
        mid["by_source"] = [3841, 0]
    if kind in ("5xx", "429"):
        mid["http"]["scheduled_notice." + kind] = 1
    if kind == "missing":
        mid["stages"]["mixed"]["samples_ms"].pop()
    if kind == "lag":
        mid["stages"]["mixed"]["largest_lag_ms"] = 251
    if kind == "timing":
        mid["stages"]["mixed"]["elapsed_seconds"] = 55
    if kind == "settings":
        mid["settings"]["acceptance_rps"] = 29
    if kind == "p95":
        batch[1] = samples("during", 101)
    if kind == "2000":
        batch[1] = samples("during", 2000)
        with pytest.raises(PerformanceFailure):
            validate(batch[1])
    with pytest.raises(PerformanceFailure):
        compare(batch)
    with pytest.raises(PerformanceFailure):
        compare(batch[:-1])


def test_secondary_origin_does_not_copy_business_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两路各一次，不重试，不保留远端自报的明文。"""
    from notify_perf import ObservedClient
    from perf_smoke import HttpResponse, JsonHttpClient

    seen: list[str] = []

    def rejected(
        _client: object, method: str, path: str, **kwargs: object
    ) -> HttpResponse:
        seen.append(path)
        key = "untrusted" if len(seen) == 1 else "DEPENDENCY_UNAVAILABLE"
        return HttpResponse(503, {"code": key, "detail": "private"})

    monkeypatch.setattr(JsonHttpClient, "request", rejected)
    client = ObservedClient("http://127.0.0.1:18000", 18001)
    try:
        for _ in range(2):
            assert client.request("GET", "/test").status == 503
        assert client.issued == [1, 1] and seen == [
            "/test",
            "http://127.0.0.1:18001/test",
        ]
        assert client.rejected == {"other_error": 1, "DEPENDENCY_UNAVAILABLE": 1}
        assert client.counts == {"other.503": 2}
    finally:
        client.close()


def test_scheduled_pool_respects_unchanged_per_app_caps() -> None:
    """按固定事件索引分配业务主体，多个并发请求不能共享随机游标或密钥。"""
    from collections import Counter

    from notify_perf import ScheduledPool
    from perf_smoke import build_acceptance_events

    routes = [ScheduledPool.scheduled_app(ev) for ev in build_acceptance_events(30, 60)]
    totals = Counter(routes)
    assert len(totals) == 15 and set(totals.values()) == {120}
    assert all(
        name.startswith("app-iam-" if i % 5 == 0 else "app-oa-")
        for i, name in enumerate(routes)
    )
    assert "app-iam" not in totals
    keys = {
        label: f"mock-{i}" for i, label in enumerate([*totals, "app-iam", "app-oa"])
    }
    ScheduledPool.check_keys(keys)
    with pytest.raises(PerformanceFailure):
        ScheduledPool.check_keys({**keys, "app-iam": keys[routes[0]]})
    del keys[routes[2]]
    with pytest.raises(PerformanceFailure):
        ScheduledPool.check_keys(keys)
