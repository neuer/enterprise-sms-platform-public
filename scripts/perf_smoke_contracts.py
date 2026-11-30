"""性能冒烟契约模型、HTTP 客户端、分位数统计与 Compose 排空探针。"""

from __future__ import annotations

import json
import math
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

import httpx

ACCEPTANCE_P95_LIMIT_SECONDS = 2.0
TAB_ID = "00000000000000000000000000000001"


class PerformanceFailure(RuntimeError):
    """性能失败只公开阶段与聚合指标，不回显请求或敏感载荷。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.load_measurements: dict[str, LoadMeasurement] = {}
        self.cleanup_failed = False


class Runner(Protocol):
    def run(self, command: Sequence[str], *, cwd: Path | None = None) -> bytes: ...


class CommandRunner:
    def run(self, command: Sequence[str], *, cwd: Path | None = None) -> bytes:
        if isinstance(command, (str, bytes)) or not command:
            raise ValueError("command must be a non-empty argv sequence")
        argv = [str(item) for item in command]
        result = subprocess.run(argv, cwd=cwd, capture_output=True, check=False)
        if result.returncode != 0:
            raise PerformanceFailure(
                f"PERF-03 probe command failed: {Path(argv[0]).name} rc={result.returncode}"
            )
        return result.stdout


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    data: object


class HttpClient(Protocol):
    def request(
        self,
        method: str,
        path: str,
        *,
        payload: object = None,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResponse: ...


class JsonHttpClient:
    def __init__(
        self,
        base_url: str,
        *,
        timeout_s: float = 10,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout_s,
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=64),
            transport=transport,
            trust_env=False,
        )

    def request(
        self,
        method: str,
        path: str,
        *,
        payload: object = None,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResponse:
        request_headers = {"Accept": "application/json", **(headers or {})}
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode()
            request_headers["Content-Type"] = "application/json"
        try:
            response = self._client.request(
                method,
                path,
                content=body,
                headers=request_headers,
            )
        except httpx.RequestError as error:
            raise PerformanceFailure("performance HTTP dependency unavailable") from error
        raw = response.content
        content_type = (
            response.headers.get("content-type", "").partition(";")[0].strip()
        )
        data: object
        if response.status_code >= 400:
            try:
                data = json.loads(raw) if raw else None
            except (json.JSONDecodeError, UnicodeDecodeError):
                data = None
        elif not raw:
            data = None
        elif content_type.casefold() == "application/json":
            data = json.loads(raw)
        else:
            data = raw.decode("utf-8")
        return HttpResponse(response.status_code, data)

    def close(self) -> None:
        self._client.close()


def percentile95(samples: Sequence[float]) -> float:
    """使用 nearest-rank 计算 P95；空样本不允许伪装为 0。"""

    if not samples:
        raise PerformanceFailure("performance samples are empty")
    ordered = sorted(samples)
    return ordered[math.ceil(0.95 * len(ordered)) - 1]


def percentile(samples: Sequence[float], percentage: float) -> float:
    """使用 nearest-rank 计算指定分位数，供失败诊断复用。"""

    if not samples:
        raise PerformanceFailure("performance samples are empty")
    if not 0 < percentage <= 1:
        raise ValueError("percentage must be in (0, 1]")
    ordered = sorted(samples)
    return ordered[math.ceil(percentage * len(ordered)) - 1]


def acceptance_failure_detail(samples: Sequence[float], *, rps: int) -> str:
    """输出无请求内容的聚合延迟，区分全程慢与短时宿主抖动。"""

    if rps < 1:
        raise ValueError("acceptance rate must be positive")
    window_size = rps * 10
    window_p95 = [
        percentile95(samples[index : index + window_size])
        for index in range(0, len(samples), window_size)
    ]
    windows = ",".join(f"{value:.3f}" for value in window_p95)
    return (
        f"p50={percentile(samples, 0.50):.3f}s "
        f"p90={percentile(samples, 0.90):.3f}s "
        f"p95={percentile95(samples):.3f}s "
        f"p99={percentile(samples, 0.99):.3f}s "
        f"max={max(samples):.3f}s window_p95=[{windows}]"
    )


@dataclass(frozen=True, slots=True)
class LoadEvent:
    index: int
    offset_s: float
    kind: Literal["verify", "notice", "market", "bulk"]


def build_acceptance_events(rps: int, seconds: int) -> list[LoadEvent]:
    if rps < 1 or seconds < 1:
        raise ValueError("acceptance rate and duration must be positive")
    cycle: tuple[Literal["verify", "notice", "market"], ...] = (
        "verify",
        "verify",
        "notice",
        "notice",
        "notice",
        "market",
        "market",
        "market",
        "market",
        "market",
    )
    return [
        LoadEvent(index, index / rps, cycle[index % len(cycle)])
        for index in range(rps * seconds)
    ]


def build_mixed_events(seconds: int) -> list[LoadEvent]:
    if seconds < 1:
        raise ValueError("mixed duration must be positive")
    events: list[LoadEvent] = []
    for second in range(seconds):
        base = len(events)
        events.extend(
            (
                LoadEvent(base, float(second), "verify"),
                LoadEvent(base + 1, second + 0.25, "bulk"),
                LoadEvent(base + 2, second + 0.5, "bulk"),
                LoadEvent(base + 3, second + 0.75, "bulk"),
            )
        )
    return events


@dataclass(frozen=True, slots=True)
class LoadMeasurement:
    planned_requests: int
    started_requests: int
    completed_requests: int
    failed_requests: int
    cancelled_requests: int
    interrupted: bool
    not_started_requests: int
    target_rps: float
    planned_window_s: float
    actual_start_window_s: float
    completion_window_s: float
    actual_started_rps: float
    actual_completed_rps: float
    max_start_lag_s: float
    start_lag_limit_s: float
    peak_in_flight: int
    valid: bool


class MeasuredResults[T](list[T]):
    def __init__(self, values: Sequence[T], measurement: LoadMeasurement) -> None:
        super().__init__(values)
        self.measurement = measurement


class LoadGenerationFailure(PerformanceFailure):
    def __init__(self, measurement: LoadMeasurement) -> None:
        super().__init__("PERF-00 offered load was not achieved or requests failed")
        self.measurement = measurement


@dataclass(frozen=True, slots=True)
class DrainSnapshot:
    active_batches: int
    queues: dict[str, int]

    @property
    def empty(self) -> bool:
        return self.active_batches == 0 and all(
            value == 0 for value in self.queues.values()
        )


class Probe(Protocol):
    def snapshot(self) -> DrainSnapshot: ...

    def worker_config(self) -> tuple[int, int]: ...


class DrainProbe:
    def __init__(
        self,
        runner: Runner,
        *,
        compose_file: Path,
        repository_root: Path,
    ) -> None:
        self.runner = runner
        self.compose_file = compose_file
        self.repository_root = repository_root

    def _compose(self, *arguments: str) -> list[str]:
        return [
            "docker",
            "compose",
            "-f",
            str(self.compose_file),
            "--profile",
            "dev",
            *arguments,
        ]

    @staticmethod
    def _count(output: bytes) -> int:
        value = output.decode("ascii", errors="strict").strip()
        if not value.isdecimal():
            raise PerformanceFailure("PERF-03 probe returned an invalid count")
        return int(value)

    def snapshot(self) -> DrainSnapshot:
        active = self._count(
            self.runner.run(
                self._compose(
                    "exec",
                    "-T",
                    "postgres",
                    "psql",
                    "-X",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-U",
                    "sms_owner",
                    "-d",
                    "sms",
                    "-Atc",
                    "SELECT count(*) FROM sms_batch WHERE status IN ('queued','sending')",
                ),
                cwd=self.repository_root,
            )
        )
        queue_output = self.runner.run(
            self._compose(
                "exec",
                "-T",
                "redis",
                "sh",
                "-ec",
                (
                    'exec redis-cli --user sms_broker --askpass --raw EVAL "$1" 0 '
                    "< /run/secrets/redis_broker_password"
                ),
                "sh",
                "return {redis.call('LLEN','realtime'),"
                "redis.call('LLEN','bulk'),redis.call('LLEN','callback')}",
            ),
            cwd=self.repository_root,
        )
        lines = queue_output.decode("ascii", errors="strict").splitlines()
        if len(lines) != 3 or any(not value.isdecimal() for value in lines):
            raise PerformanceFailure("PERF-03 probe returned invalid queue counts")
        return DrainSnapshot(
            active,
            dict(zip(("realtime", "bulk", "callback"), map(int, lines), strict=True)),
        )

    def worker_config(self) -> tuple[int, int]:
        output = self.runner.run(
            self._compose(
                "exec",
                "-T",
                "postgres",
                "psql",
                "-X",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "sms_owner",
                "-d",
                "sms",
                "-Atc",
                "SELECT (SELECT value FROM sys_config WHERE key='vendor_qps') || '|' || "
                "(SELECT value FROM sys_config WHERE key='reserved_realtime_qps')",
            ),
            cwd=self.repository_root,
        )
        parts = output.decode("ascii", errors="strict").strip().split("|")
        if len(parts) != 2 or any(not value.isdecimal() for value in parts):
            raise PerformanceFailure("PERF-00 invalid vendor worker config")
        return int(parts[0]), int(parts[1])


@dataclass(frozen=True, slots=True)
class PerformanceConfig:
    acceptance_rps: int = 30
    acceptance_seconds: int = 60
    mixed_seconds: int = 60
    drain_timeout_s: int = 480
    cleanup_workers: int = 64

    def validate(self) -> None:
        if (
            min(
                self.acceptance_rps,
                self.acceptance_seconds,
                self.mixed_seconds,
                self.drain_timeout_s,
            )
            < 1
        ):
            raise ValueError("performance durations and rates must be positive")
        if not 1 <= self.cleanup_workers <= 64:
            raise ValueError("cleanup_workers must be between 1 and 64")


@dataclass(frozen=True, slots=True)
class PerformanceResult:
    acceptance_requests: int
    acceptance_p95_s: float
    verify_requests: int
    bulk_requests: int
    verify_p95_s: float
    event_loop_delay_seconds: float
    process_resident_memory_bytes: int
    database_connections_open: int
    database_connections_checked_out: int
    redis_connections_open: int
    redis_connections_in_use: int
    drain_seconds: float
    cancelled_scheduled_batches: int
    cleanup_seconds: float
    load_measurements: Mapping[str, LoadMeasurement]
    runtime_process_instance: str
    verify_acceptance_p95_s: float
    verify_post_accept_p95_s: float
    runtime_memory_semantics: str = "process_high_water_mark"


Scheduler = Callable[[Sequence[LoadEvent], Callable[[LoadEvent], Any]], list[Any]]


def _object(value: object, stage: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise PerformanceFailure(f"{stage} returned an invalid JSON shape")
    return value


def _prometheus_value(document: str, sample: str) -> float:
    """精确样本只允许一个值，避免重复进程序列被悄悄取第一条。"""

    matches = [
        line[len(sample) + 1 :]
        for line in document.splitlines()
        if line.startswith(f"{sample} ")
    ]
    if len(matches) != 1:
        raise PerformanceFailure("PERF-02 runtime metrics are incomplete or ambiguous")
    try:
        value = float(matches[0])
    except ValueError:
        raise PerformanceFailure("PERF-02 runtime metrics are invalid") from None
    if not math.isfinite(value) or value < 0:
        raise PerformanceFailure("PERF-02 runtime metrics are invalid")
    return value


def _runtime_process_document(document: str) -> tuple[str, str]:
    """本次 scrape 只取一个显式进程实例；保留身份，绝不宣称全局采集。"""

    process_pattern = re.compile(r'process_instance="([a-zA-Z0-9_-]{1,64})"')
    instances: set[str] = set()
    normalized: list[str] = []
    for line in document.splitlines():
        if not line.startswith("sms_runtime_"):
            continue
        match = process_pattern.search(line)
        if match is None:
            raise PerformanceFailure("PERF-02 runtime sample lacks process identity")
        instances.add(match.group(1))
        line = line[: match.start()] + line[match.end() :]
        line = line.replace("{,", "{").replace(",}", "}").replace("{}", "")
        normalized.append(line)
    if len(instances) != 1:
        raise PerformanceFailure(
            "PERF-02 runtime scrape must represent exactly one process"
        )
    return "\n".join(normalized), instances.pop()
