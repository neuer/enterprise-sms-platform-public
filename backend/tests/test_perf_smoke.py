from __future__ import annotations

import json
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from threading import Lock
from typing import Any

import httpx
import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from perf_smoke import (  # noqa: E402
    ACCEPTANCE_P95_LIMIT_SECONDS,
    CommandRunner,
    DrainProbe,
    DrainSnapshot,
    HttpResponse,
    JsonHttpClient,
    LoadEvent,
    PerformanceConfig,
    PerformanceFailure,
    PerformanceSuite,
    build_acceptance_events,
    build_mixed_events,
    main,
    percentile,
    percentile95,
    run_open_loop,
)


def test_json_http_client_keepalive_and_safe_error_parsing() -> None:
    seen_headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers)
        if request.url.path == "/network-error":
            raise httpx.ConnectError("connection failed", request=request)
        if request.url.path == "/send":
            return httpx.Response(422, content=b'{"code":"INVALID_PARAM"}')
        if request.url.path == "/bad":
            return httpx.Response(500, content=b"not-json")
        if request.url.path == "/item":
            return httpx.Response(204, content=b"")
        if request.url.path == "/text":
            return httpx.Response(200, content=b"plain", headers={"content-type": "text/plain"})
        return httpx.Response(
            200,
            content=b'{"status":"ok"}',
            headers={"content-type": "application/json; charset=utf-8"},
        )

    default_client = JsonHttpClient("http://performance.test")
    try:
        pool = default_client._client._transport._pool  # type: ignore[attr-defined]
        assert pool._max_connections == 64
        assert pool._max_keepalive_connections == 64
    finally:
        default_client.close()

    mock_client = JsonHttpClient(
        "http://performance.test",
        transport=httpx.MockTransport(handler),
    )
    try:
        responses = [mock_client.request("GET", "/readyz") for _ in range(3)]
        assert responses == [HttpResponse(200, {"status": "ok"})] * 3
        assert len(seen_headers) == 3
        assert mock_client.request("POST", "/send", payload={}) == HttpResponse(
            422, {"code": "INVALID_PARAM"}
        )
        assert mock_client.request("GET", "/bad") == HttpResponse(500, None)
        assert mock_client.request("DELETE", "/item") == HttpResponse(204, None)
        assert mock_client.request("GET", "/text") == HttpResponse(200, "plain")
        with pytest.raises(PerformanceFailure, match="unavailable"):
            mock_client.request("GET", "/network-error")
    finally:
        mock_client.close()


class FakeRunner:
    def __init__(self, *, active: bytes = b"0\n", queues: bytes = b"0\n0\n0\n0\n") -> None:
        self.active = active
        self.queues = queues
        self.calls: list[list[str]] = []

    def run(self, command: Sequence[str], *, cwd: Path | None = None) -> bytes:
        argv = list(command)
        self.calls.append(argv)
        if "vendor_qps" in " ".join(argv):
            return b"5|2\n"
        return self.active if "psql" in argv else self.queues


def test_percentiles_events_and_open_loop_bounds() -> None:
    assert percentile95([v / 1000 for v in range(1, 101)]) == 0.095
    with pytest.raises(PerformanceFailure, match="samples"):
        percentile95([])
    with pytest.raises(ValueError, match="percentage"):
        percentile([1.0], 0.0)

    acc_events = build_acceptance_events(30, 60)
    assert len(acc_events) == 1800
    assert Counter(e.kind for e in acc_events) == {"verify": 360, "notice": 540, "market": 900}

    mix_events = build_mixed_events(60)
    assert len(mix_events) == 240
    assert Counter(e.kind for e in mix_events) == {"verify": 60, "bulk": 180}

    assert run_open_loop([LoadEvent(0, 0.0, "notice")], lambda e: e.index) == [0]
    now = [0.0]
    with pytest.raises(PerformanceFailure, match="PERF-00"):
        run_open_loop(
            [LoadEvent(0, 0.1, "notice")],
            lambda e: e.index,
            clock=lambda: now[0],
            sleeper=lambda d: now.__setitem__(0, now[0] + d + 1.0),
        )


def test_drain_probe_and_command_runner(tmp_path: Path) -> None:
    runner = FakeRunner()
    probe = DrainProbe(runner, compose_file=tmp_path / "compose.yml", repository_root=tmp_path)
    snap = probe.snapshot()
    assert snap.empty and snap.queues == {
        "realtime": 0,
        "realtime-report": 0,
        "bulk": 0,
        "callback": 0,
    }
    assert probe.worker_config() == (5, 2)

    for active, queues in ((b"bad", b"0\n0\n0\n0\n"), (b"0\n", b"0\n1\n"), (b"0\n", b"0\n0\n1\n")):
        with pytest.raises(PerformanceFailure, match="PERF-03"):
            DrainProbe(
                FakeRunner(active=active, queues=queues),
                compose_file=tmp_path / "compose.yml",
                repository_root=tmp_path,
            ).snapshot()

    cmd_runner = CommandRunner()
    assert cmd_runner.run([sys.executable, "-c", "print('ok')"]).strip() == b"ok"
    with pytest.raises(PerformanceFailure, match="PERF-03"):
        cmd_runner.run([sys.executable, "-c", "raise SystemExit(3)"])


class FakeApi:
    def __init__(self, *, cancel_status: int = 200) -> None:
        self.calls: list[tuple[str, str, dict[str, Any] | None, Mapping[str, str] | None]] = []
        self.sent_prefixes: list[str] = []
        self.scheduled_keys: dict[str, str] = {}
        self.cancelled: list[tuple[str, object]] = []
        self.cancel_status = cancel_status
        self.sequence = 0
        self._lock = Lock()

    def request(
        self,
        method: str,
        path: str,
        *,
        payload: object = None,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResponse:
        typed = payload if isinstance(payload, dict) else None
        with self._lock:
            self.calls.append((method, path, typed, headers))
        if path == "/api/v1/web/auth/login":
            return HttpResponse(200, {"token": "operator-token"})
        if path == "/api/v1/web/messages/send":
            return HttpResponse(200, {"status": "queued", "batch_no": "b" * 32})
        if path == "/api/v1/messages/send":
            assert typed is not None and headers is not None
            with self._lock:
                self.sequence += 1
                bno = f"{self.sequence:032x}"
                if "scheduled_at" in typed:
                    self.scheduled_keys[bno] = headers["X-Api-Key"]
                    return HttpResponse(200, {"status": "scheduled", "batch_no": bno})
                self.sent_prefixes.append(bno[:24])
                return HttpResponse(200, {"status": "queued", "batch_no": bno})
        if method == "POST" and path.endswith("/cancel"):
            with self._lock:
                self.cancelled.append((path, headers))
            return HttpResponse(self.cancel_status, None)
        raise AssertionError(path)


class FakeMock:
    def __init__(self, api: FakeApi, *, fail_reset: bool = False) -> None:
        self.api = api
        self.fail_reset = fail_reset

    def request(
        self,
        method: str,
        path: str,
        *,
        payload: object = None,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResponse:
        assert path == "/_mock/state"
        if method == "POST":
            if self.fail_reset:
                return HttpResponse(500, None)
            self.api.sent_prefixes.clear()
        return HttpResponse(
            200,
            {"send_calls": [{"customId": f"{p}00000001"} for p in self.api.sent_prefixes]},
        )


class FakeProbe:
    def __init__(self, *, qps: tuple[int, int] = (5, 2), busy_once: bool = False) -> None:
        self.qps = qps
        self.busy_once = busy_once
        self.calls = 0

    def worker_config(self) -> tuple[int, int]:
        return self.qps

    def snapshot(self) -> DrainSnapshot:
        self.calls += 1
        active = 1 if self.busy_once and self.calls == 1 else 0
        return DrainSnapshot(
            active,
            {"realtime": active, "realtime-report": 0, "bulk": 0, "callback": 0},
        )


def immediate_scheduler(
    events: Sequence[LoadEvent], handler: Callable[[LoadEvent], Any]
) -> list[Any]:
    return [handler(event) for event in events]


def test_performance_suite_phases_cleanup_and_fail_closed(tmp_path: Path) -> None:
    clock_val = [0.0]

    def step_clock() -> float:
        clock_val[0] += 0.01
        return clock_val[0]

    api = FakeApi()
    probe = FakeProbe(busy_once=True)
    keys = {"app-iam": "iam-key", "app-oa": "oa-key", "app-mkt": "mkt-key"}
    res = PerformanceSuite(
        api,
        FakeMock(api),
        probe,
        keys,
        config=PerformanceConfig(10, 1, 1, 2),
        scheduler=immediate_scheduler,
        clock=step_clock,
        sleeper=lambda _: None,
        run_id="fixed",
    ).run()

    assert res.acceptance_requests == 10
    assert res.verify_requests == 1 and res.bulk_requests == 3
    assert res.cancelled_scheduled_batches == 10
    assert res.acceptance_p95_s < ACCEPTANCE_P95_LIMIT_SECONDS
    assert probe.calls >= 3

    # Phase failure still cleans up scheduled batches.
    api2 = FakeApi()
    with pytest.raises(PerformanceFailure, match="mock reset failed"):
        PerformanceSuite(
            api2,
            FakeMock(api2, fail_reset=True),
            FakeProbe(),
            keys,
            config=PerformanceConfig(4, 1, 1, 2),
            scheduler=immediate_scheduler,
            clock=step_clock,
            sleeper=lambda _: None,
        ).run()
    assert len(api2.cancelled) == 4

    # Cleanup failure never leaks keys or batch IDs.
    api3 = FakeApi(cancel_status=500)
    with pytest.raises(PerformanceFailure, match="PERF-04") as exc_info:
        PerformanceSuite(
            api3,
            FakeMock(api3),
            FakeProbe(),
            keys,
            config=PerformanceConfig(2, 1, 1, 2),
            scheduler=immediate_scheduler,
            clock=step_clock,
            sleeper=lambda _: None,
        ).run()
    assert "iam-key" not in str(exc_info.value)
    assert "00000000000000000000000000000001" not in str(exc_info.value)

    # Wrong QPS fails closed.
    with pytest.raises(PerformanceFailure, match="PERF-00"):
        PerformanceSuite(
            FakeApi(), FakeMock(api), FakeProbe(qps=(6, 2)), keys,
            config=PerformanceConfig(1, 1, 1, 1), scheduler=immediate_scheduler,
        ).run()

    # CLI failure on invalid keys file exits 1 cleanly.
    bad_keys = tmp_path / "bad.json"
    bad_keys.write_text("{invalid", encoding="utf-8")
    pw_file = tmp_path / "pw"
    pw_file.write_text("secret\n", encoding="utf-8")
    pw_file.chmod(0o600)
    assert main(["--keys", str(bad_keys), "--mock-password-file", str(pw_file)]) == 1
    bad_keys.write_text("[1, 2]", encoding="utf-8")
    assert main(["--keys", str(bad_keys), "--mock-password-file", str(pw_file)]) == 1


def test_open_loop_and_suite_guard_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import perf_smoke as ps

    with pytest.raises(ValueError, match="non-empty"):
        ps.CommandRunner().run("")
    with pytest.raises(ValueError, match="open-loop"):
        ps.run_open_loop([], lambda ev: ev)

    events = ps.build_acceptance_events(2, 1)
    with pytest.raises(PerformanceFailure, match="PERF-00"):
        ps.run_open_loop(events, lambda _ev: (_ for _ in ()).throw(RuntimeError("boom")))

    with pytest.raises(PerformanceFailure, match="invalid JSON shape"):
        ps._obj(["bad"], "PERF-01")

    api = FakeApi()
    mock = FakeMock(api)
    probe = FakeProbe()
    with pytest.raises(ValueError, match="incomplete"):
        PerformanceSuite(api, mock, probe, {"app-iam": ""})

    suite = PerformanceSuite(
        api,
        mock,
        probe,
        {"app-iam": "k1", "app-oa": "k2", "app-mkt": "k3"},
        config=PerformanceConfig(1, 1, 1, 1),
        scheduler=immediate_scheduler,
        sleeper=lambda _: None,
    )
    # Empty cleanup returns (0, 0.0) immediately.
    assert suite._cleanup_scheduled_batches() == (0, 0.0)

    # _wait_mock_send polling then timeout.
    ticks = iter([0.0, 0.1, 0.2, 20.0])
    suite.clock = lambda: next(ticks)
    with pytest.raises(PerformanceFailure, match="within 10s"):
        suite._wait_mock_send("deadbeef" * 3, 0.0)

    # _wait_for_empty timeout when probe stays busy.
    busy_probe = FakeProbe()
    busy_snap = DrainSnapshot(
        1,
        {"realtime": 1, "realtime-report": 0, "bulk": 0, "callback": 0},
    )
    busy_probe.snapshot = lambda: busy_snap  # type: ignore[method-assign]
    suite.probe = busy_probe
    ticks2 = iter([0.0, 0.5, 5.0])
    suite.clock = lambda: next(ticks2)
    with pytest.raises(PerformanceFailure, match="within 1s"):
        suite._wait_for_empty(1, "PERF-03 stall")

    # main() success path via monkeypatched clients/probe.
    keys_file = tmp_path / "keys.json"
    keys_file.write_text(
        json.dumps({"app-iam": "k1", "app-oa": "k2", "app-mkt": "k3"}),
        encoding="utf-8",
    )
    pw_file = tmp_path / "pw2"
    pw_file.write_text("pw-ok\n", encoding="utf-8")
    pw_file.chmod(0o600)
    monkeypatch.setattr(ps, "DrainProbe", lambda *_a, **_kw: FakeProbe())
    shared_api = FakeApi()
    monkeypatch.setattr(
        ps,
        "JsonHttpClient",
        lambda base: type(
            "C",
            (),
            {
                "request": (shared_api if "8000" in base else FakeMock(shared_api)).request,
                "close": lambda self: None,
            },
        )(),
    )
    rc = main(
        [
            "--keys",
            str(keys_file),
            "--mock-password-file",
            str(pw_file),
            "--acceptance-rps",
            "1",
            "--acceptance-seconds",
            "1",
            "--mixed-seconds",
            "1",
            "--drain-timeout",
            "2",
        ]
    )
    assert rc == 0
