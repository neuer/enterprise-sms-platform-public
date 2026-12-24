"""D132 同负载采集。复用项目三阶段压测，成功和失败都只留无业务字段的计数与耗时。"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from g2_scope import check_environment, verify
from perf_smoke import (
    CommandRunner,
    DrainProbe,
    HttpResponse,
    JsonHttpClient,
    LoadEvent,
    PerformanceConfig,
    PerformanceFailure,
    PerformanceSuite,
    _load_keys,
    percentile,
    run_open_loop,
)
from runtime_credentials import read_secret_file

ROOT = Path(__file__).resolve().parents[1]


def now() -> str:
    return (
        datetime.now(UTC)
        .astimezone(timezone(timedelta(hours=8)))
        .isoformat(timespec="milliseconds")
    )


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def quantiles(seconds: list[float]) -> dict[str, float]:
    return (
        {
            name: percentile(seconds, value) * 1000
            for name, value in (
                ("p50", 0.5),
                ("p95", 0.95),
                ("p99", 0.99),
            )
        }
        if seconds
        else {}
    )


class ObservedClient(JsonHttpClient):
    """记录真实 HTTP 结果，不记录请求、单号、号码、凭据或响应。"""

    def __init__(self, base: str, alternate: int | None = None) -> None:
        super().__init__(base)
        self.alternate = alternate
        self.issued = [0, 0]
        self.lock = threading.Lock()
        self.counts: Counter[str] = Counter()
        self.rejected: Counter[str] = Counter()
        self.times: dict[str, list[float]] = {}

    def request(
        self,
        method: str,
        path: str,
        *,
        payload: object = None,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResponse:
        action = "other"
        if path.endswith("/send") and isinstance(payload, dict):
            kind = "verify" if payload.get("category") == "verify" else "notice"
            action = ("scheduled_" if payload.get("scheduled_at") else "mixed_") + kind
        elif path.endswith("/cancel"):
            action = "cancel"
        elif path.endswith("/login"):
            action = "login"
        if not path.startswith("/") or path.startswith("//"):
            raise PerformanceFailure("local paths only")
        with self.lock:
            index = (sum(self.issued) % 2) if self.alternate is not None else 0
            self.issued[index] += 1
        if index:
            path = f"http://127.0.0.1:{self.alternate}" + path
        start = time.monotonic()
        code = "transport"
        try:
            result = super().request(method, path, payload=payload, headers=headers)
            code = str(result.status)
            if result.status != 200:
                category = "no_platform_code"
                if isinstance(result.data, dict):
                    supplied = result.data.get("code")
                    category = "other_error"
                    if isinstance(supplied, str) and supplied in {
                        "DEPENDENCY_UNAVAILABLE",
                        "USAGE_PROJECTION_UNAVAILABLE",
                        "RATE_LIMITED",
                        "QUOTA_EXCEEDED",
                        "STATE_CONFLICT",
                        "INTERNAL_ERROR",
                        "AUTH_FAILED",
                        "INVALID_PARAM",
                    }:
                        category = supplied
                with self.lock:
                    self.rejected[category] += 1
            return result
        finally:
            elapsed = time.monotonic() - start
            with self.lock:
                self.counts[action + "." + code] += 1
                self.times.setdefault(action, []).append(elapsed)


class ScheduledPool(PerformanceSuite):
    """按事件索引固定分配 3 个验证码应用、12 个通知应用，每个 120 张定时单。"""

    @staticmethod
    def scheduled_app(event: LoadEvent) -> str:
        return f"{PerformanceSuite.scheduled_app(event)}-perf-{event.index % 15:02d}"

    @classmethod
    def check_keys(cls, keys: Mapping[str, str]) -> None:
        """不得以复用身份或增大单应用上限替代跨应用的同负载检验。"""
        expected = {"app-iam", "app-oa"} | {
            cls.scheduled_app(
                LoadEvent(i, i / 30, "verify" if i % 5 == 0 else "notice")
            )
            for i in range(15)
        }
        if (
            set(keys) != expected
            or not all(keys.values())
            or len(set(keys.values())) != len(keys)
        ):
            raise PerformanceFailure("distinct isolated synthetic subjects required")


class Samples:
    """固定开环发生器。未达负载、迟发、无效样本均使整组失效。"""

    def __init__(self, started: Callable[[str], None]) -> None:
        self.stages: dict[str, dict[str, Any]] = {}
        self.started = started

    def __call__[T](
        self,
        events: Sequence[LoadEvent],
        handler: Callable[[LoadEvent], T],
    ) -> list[T]:
        name = "acceptance" if events[1].offset_s < 0.1 else "mixed"
        stage: dict[str, Any] = {"start": now(), "expected": len(events)}
        self.stages[name] = stage
        values: list[float] = []
        lag: list[float] = []
        guard = threading.Lock()

        def observe(event: LoadEvent) -> T:
            behind = time.monotonic() - t0 - event.offset_s
            with guard:
                lag.append(behind)
            value = handler(event)
            if isinstance(value, float):
                with guard:
                    values.append(value)
            return value

        self.started(name)
        t0 = time.monotonic()
        try:
            results = run_open_loop(events, observe)
            if max(lag) > 0.25:
                raise PerformanceFailure("late request in open loop")
            return results
        finally:
            stage.update(
                end=now(),
                issued=len(lag),
                largest_lag_ms=max(lag, default=0) * 1000,
                elapsed_seconds=time.monotonic() - t0,
                samples=len(values),
                latency_ms=quantiles(values),
                samples_ms=[v * 1000 for v in values],
            )


def describe() -> dict[str, Any]:
    """三组测试绑定独占网络、代码、配置与镜像。"""
    project, run = check_environment(os.environ)
    verify("after", os.environ)
    fmt = '{{.Image}} {{index .Config.Labels "org.sms.g2.run"}}'
    services = ("api", "web", "postgres", "redis", "worker-realtime", "mock-vendor")
    images = {}
    for service in services:
        value = subprocess.check_output(
            ["docker", "inspect", "--format", fmt, f"{project}-{service}-1"], text=True
        ).split()
        if len(value) != 2 or value[1] != run:
            raise PerformanceFailure("unowned measurement")
        images[service] = value[0]
    sources = [
        Path(__file__),
        ROOT / "scripts/perf_smoke.py",
        ROOT / "deploy/docker-compose.yml",
        ROOT / "deploy/nginx.conf",
        ROOT / "scripts/g2_loopback.py",
    ]
    return {
        "project": project,
        "run": run,
        "images": images,
        "source": {p.name: digest(p) for p in sources},
    }


@contextlib.contextmanager
def second_source() -> Iterator[int]:
    """第二个只读无密钥容器提供独立来源，两个端点共享同一有界 HTTP 连接池。"""
    with tempfile.TemporaryDirectory(prefix="notify-origin-") as tmp:
        directory = Path(tmp)
        (directory / "start").touch()
        cmd = [
            sys.executable,
            "-B",
            str(ROOT / "scripts/g2_loopback.py"),
            "origin",
            tmp,
        ]
        with subprocess.Popen(cmd) as child:
            try:
                deadline = time.monotonic() + 45
                while not (directory / "ready").exists():
                    if child.poll() is not None or time.monotonic() >= deadline:
                        raise PerformanceFailure("second source startup failed")
                    time.sleep(0.05)
                port = int((directory / "port").read_text())
                if not 1024 <= port <= 65535 or port == int(os.environ["WEB_PORT"]):
                    raise PerformanceFailure("invalid web ingress")
                yield port
                if child.poll() is not None:
                    raise PerformanceFailure("second source lost")
            finally:
                (directory / "stop").touch()
                if child.wait(timeout=25) != 0:
                    raise PerformanceFailure("second source failed")


def measure(
    path: Path,
    keys_file: Path,
    started: Callable[[str], None],
    group: str,
) -> dict[str, Any]:
    """两个真实源地址共享固定的 30 RPS，不增加请求也不伪造转发头。"""
    with second_source() as port:
        return _sample(path, keys_file, started, group, port)


def _sample(
    path: Path,
    keys_file: Path,
    started: Callable[[str], None],
    group: str,
    alternate: int,
) -> dict[str, Any]:
    """强制经 Web 代理。清理并发四路，避免取消请求自身挤满单源八路限制。"""
    metadata = describe()
    if path.exists():
        raise PerformanceFailure("preserve previous measurements")
    api = ObservedClient("http://127.0.0.1:" + os.environ["WEB_PORT"], alternate)
    mock = JsonHttpClient("http://127.0.0.1:" + os.environ["MOCK_VENDOR_PORT"])
    probe = DrainProbe(
        CommandRunner(),
        compose_file=ROOT / "deploy/docker-compose.yml",
        repository_root=ROOT,
    )
    config = PerformanceConfig(cleanup_workers=4)
    sampler = Samples(started)
    report = {
        **metadata,
        "group": group,
        "start": now(),
        "settings": asdict(config),
        "stages": sampler.stages,
        "status": "invalid",
    }
    try:
        keys = _load_keys(keys_file)
        ScheduledPool.check_keys(keys)
        suite = ScheduledPool(
            api,
            mock,
            probe,
            keys,
            config=config,
            scheduler=sampler,
            mock_password=read_secret_file(
                ROOT / "deploy/secrets/ldap_bind_password", label="seed-dev Mock"
            ),
        )
        result = suite.run()
        report["result"] = asdict(result)
        report["status"] = "ok"
    finally:
        api.close()
        mock.close()
        report.update(
            end=now(),
            http=dict(api.counts),
            by_source=api.issued,
            rejected=dict(api.rejected),
            http_ms={name: quantiles(items) for name, items in api.times.items()},
        )
        with path.open("x", encoding="utf-8") as out:
            json.dump(report, out, ensure_ascii=False, allow_nan=False)
    validate(report)
    return report


EXPECTED = {
    "login.200": 1,
    "scheduled_verify.200": 360,
    "scheduled_notice.200": 1440,
    "mixed_verify.200": 60,
    "mixed_notice.200": 180,
    "cancel.200": 1800,
}


def validate(report: Mapping[str, Any]) -> None:
    if (
        report["status"] != "ok"
        or report["http"] != EXPECTED
        or report["rejected"] != {}
        or report["by_source"] != [1921, 1920]
        or report["settings"] != asdict(PerformanceConfig(cleanup_workers=4))
        or report["result"]["cancelled_scheduled_batches"] != 1800
        or not 0 <= report["result"]["drain_seconds"] <= 480
    ):
        raise PerformanceFailure("traffic or drain incomplete")
    for name, expected, count in (("acceptance", 1800, 1800), ("mixed", 240, 60)):
        row = report["stages"][name]
        values = row["samples_ms"]
        if (
            row["issued"] != expected
            or row["expected"] != expected
            or row["samples"] != count
            or len(values) != count
            or not 0 <= row["largest_lag_ms"] <= 250
            or row["elapsed_seconds"] < 59.75
            or not all(0 < v < float("inf") for v in values)
            or percentile(values, 0.95) != row["latency_ms"]["p95"]
            or percentile(values, 0.95) >= 2000
        ):
            raise PerformanceFailure("insufficient or slow samples")


def compare(reports: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """按预先登记的完整组汇总，不丢弃成功但较慢的轮次。"""
    groups = ("before", "during", "after")
    if not reports or [r["group"] for r in reports] != list(groups) * (
        len(reports) // 3
    ):
        raise PerformanceFailure("three consecutive groups required")
    for row in reports:
        validate(row)
        if any(
            row[k] != reports[0][k] for k in ("project", "run", "source", "settings")
        ):
            raise PerformanceFailure("sampler or environment drift")
        for role in ("web", "postgres", "redis", "worker-realtime", "mock-vendor"):
            if row["images"][role] != reports[0]["images"][role]:
                raise PerformanceFailure("fixed runtime changed")
    result: dict[str, Any] = {}
    for stage in ("acceptance", "mixed"):
        p95 = {
            group: percentile(
                [
                    v
                    for row in reports
                    if row["group"] == group
                    for v in row["stages"][stage]["samples_ms"]
                ],
                0.95,
            )
            for group in groups
        }
        if max(p95.values()) > p95["before"]:
            raise PerformanceFailure(stage + " P95 regressed")
        result[stage] = p95
    return {"p95_ms": result, "rounds": len(reports) // 3, "5xx": 0, "429": 0}
