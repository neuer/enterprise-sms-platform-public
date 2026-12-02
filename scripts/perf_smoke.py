#!/usr/bin/env python3
"""三阶段有界性能冒烟：API 受理（30 RPS/60s）、混合负载 verify 延迟、最终排空与预约清理。"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import subprocess
import sys
import time
import urllib.parse
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import BoundedSemaphore, Event, Lock
from typing import Literal, Protocol
from uuid import uuid4

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from runtime_credentials import read_secret_file  # noqa: E402

ACCEPTANCE_P95_LIMIT_SECONDS = 2.0
TAB_ID = "00000000000000000000000000000001"


class PerformanceFailure(RuntimeError):
    """性能冒烟失败：仅公开阶段标识与聚合指标，不回显请求或敏感载荷。"""


class Runner(Protocol):
    def run(self, command: Sequence[str], *, cwd: Path | None = None) -> bytes: ...


class CommandRunner:
    def run(self, command: Sequence[str], *, cwd: Path | None = None) -> bytes:
        if isinstance(command, (str, bytes)) or not command:
            raise ValueError("command must be a non-empty argv sequence")
        argv = [str(item) for item in command]
        res = subprocess.run(argv, cwd=cwd, capture_output=True, check=False)
        if res.returncode != 0:
            raise PerformanceFailure(f"PERF-03 failed: {Path(argv[0]).name} rc={res.returncode}")
        return res.stdout


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    data: object


class HttpClient(Protocol):
    def request(
        self, method: str, path: str, *,
        payload: object = None, headers: Mapping[str, str] | None = None,
    ) -> HttpResponse: ...


class JsonHttpClient:
    def __init__(
        self, base_url: str, *, timeout_s: float = 10, transport: httpx.BaseTransport | None = None
    ) -> None:
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"), timeout=timeout_s, transport=transport,
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=64), trust_env=False,
        )

    def request(
        self, method: str, path: str, *,
        payload: object = None, headers: Mapping[str, str] | None = None,
    ) -> HttpResponse:
        hdrs = {"Accept": "application/json", **(headers or {})}
        body = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
        if body is not None:
            hdrs["Content-Type"] = "application/json"
        try:
            resp = self._client.request(method, path, content=body, headers=hdrs)
        except httpx.RequestError as err:
            raise PerformanceFailure("performance HTTP dependency unavailable") from err
        raw, ctype = resp.content, resp.headers.get("content-type", "").partition(";")[0].strip()
        if resp.status_code >= 400 or not raw:
            try:
                data: object = json.loads(raw) if raw else None
            except (json.JSONDecodeError, UnicodeDecodeError):
                data = None
        else:
            data = json.loads(raw) if ctype.casefold() == "application/json" else raw.decode()
        return HttpResponse(resp.status_code, data)

    def close(self) -> None:
        self._client.close()


def percentile(samples: Sequence[float], percentage: float) -> float:
    if not samples:
        raise PerformanceFailure("performance samples are empty")
    if not 0 < percentage <= 1:
        raise ValueError("percentage must be in (0, 1]")
    return sorted(samples)[math.ceil(percentage * len(samples)) - 1]


def percentile95(samples: Sequence[float]) -> float:
    return percentile(samples, 0.95)


@dataclass(frozen=True, slots=True)
class LoadEvent:
    index: int
    offset_s: float
    kind: Literal["verify", "notice", "market", "bulk"]


def build_acceptance_events(rps: int, seconds: int) -> list[LoadEvent]:
    if rps < 1 or seconds < 1:
        raise ValueError("acceptance rate and duration must be positive")
    cyc: tuple[Literal["verify", "notice", "market"], ...] = (
        "verify", "verify", "notice", "notice", "notice",
        "market", "market", "market", "market", "market",
    )
    return [LoadEvent(i, i / rps, cyc[i % 10]) for i in range(rps * seconds)]


def build_mixed_events(seconds: int) -> list[LoadEvent]:
    if seconds < 1:
        raise ValueError("mixed duration must be positive")
    return [
        LoadEvent(s * 4 + k, s + k * 0.25, "verify" if k == 0 else "bulk")
        for s in range(seconds) for k in range(4)
    ]


@dataclass(frozen=True, slots=True)
class DrainSnapshot:
    active_batches: int
    queues: dict[str, int]

    @property
    def empty(self) -> bool:
        return self.active_batches == 0 and all(v == 0 for v in self.queues.values())


class Probe(Protocol):
    def snapshot(self) -> DrainSnapshot: ...
    def worker_config(self) -> tuple[int, int]: ...


class DrainProbe:
    def __init__(self, runner: Runner, *, compose_file: Path, repository_root: Path) -> None:
        self.runner, self.compose_file, self.repository_root = runner, compose_file, repository_root

    def _run(self, *args: str) -> str:
        cmd = ["docker", "compose", "-f", str(self.compose_file), "--profile", "dev", *args]
        return self.runner.run(cmd, cwd=self.repository_root).decode("ascii", errors="strict")

    def _psql(self, sql: str) -> str:
        return self._run(
            "exec", "-T", "postgres", "psql", "-X", "-v", "ON_ERROR_STOP=1",
            "-U", "sms_owner", "-d", "sms", "-Atc", sql,
        ).strip()

    def snapshot(self) -> DrainSnapshot:
        raw = self._psql("SELECT count(*) FROM sms_batch WHERE status IN ('queued','sending')")
        if not raw.isdecimal():
            raise PerformanceFailure("PERF-03 probe returned an invalid count")
        lua = (
            "return {redis.call('LLEN','realtime'),redis.call('LLEN','realtime-report'),"
            "redis.call('LLEN','bulk'),redis.call('LLEN','callback')}"
        )
        sh_cmd = (
            'exec redis-cli --user sms_broker --askpass --raw EVAL "$1" 0 '
            "< /run/secrets/redis_broker_password"
        )
        lines = self._run("exec", "-T", "redis", "sh", "-ec", sh_cmd, "sh", lua).splitlines()
        if len(lines) != 4 or any(not v.isdecimal() for v in lines):
            raise PerformanceFailure("PERF-03 probe returned invalid queue counts")
        q_names = ("realtime", "realtime-report", "bulk", "callback")
        return DrainSnapshot(int(raw), dict(zip(q_names, map(int, lines), strict=True)))

    def worker_config(self) -> tuple[int, int]:
        parts = self._psql(
            "SELECT (SELECT value FROM sys_config WHERE key='vendor_qps') || '|' || "
            "(SELECT value FROM sys_config WHERE key='reserved_realtime_qps')"
        ).split("|")
        if len(parts) != 2 or any(not p.isdecimal() for p in parts):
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
        if min(self.acceptance_rps, self.acceptance_seconds, self.mixed_seconds, self.drain_timeout_s) < 1:  # noqa: E501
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
    drain_seconds: float
    cancelled_scheduled_batches: int
    cleanup_seconds: float


class Scheduler(Protocol):
    def __call__[T](
        self, events: Sequence[LoadEvent], handler: Callable[[LoadEvent], T],
    ) -> list[T]: ...


def run_open_loop[T](
    events: Sequence[LoadEvent], handler: Callable[[LoadEvent], T], *,
    clock: Callable[[], float] = time.monotonic, sleeper: Callable[[float], None] = time.sleep,
    max_workers: int = 64, max_start_lag_s: float = 0.25,
) -> list[T]:
    if not events or max_workers < 1 or max_start_lag_s < 0:
        raise ValueError("invalid open-loop configuration")
    started, slots, guard, aborted = clock(), BoundedSemaphore(max_workers), Lock(), Event()
    failures = 0

    def execute(ev: LoadEvent) -> T:
        nonlocal failures
        if clock() - started - ev.offset_s > max_start_lag_s:
            aborted.set()
        try:
            return handler(ev)
        except BaseException:
            with guard:
                failures += 1
            aborted.set()
            raise
        finally:
            slots.release()

    values, futures = list[T](), list[Future[T]]()
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for ev in events:
            delay = started + ev.offset_s - clock()
            if delay > 0:
                sleeper(delay)
            if aborted.is_set() or not slots.acquire(blocking=False):
                aborted.set()
                break
            futures.append(pool.submit(execute, ev))
        for fut in futures:
            try:
                values.append(fut.result())
            except Exception:
                aborted.set()
    if aborted.is_set() or failures > 0 or len(values) != len(events):
        raise PerformanceFailure("PERF-00 offered load was not achieved or requests failed")
    return values


def _obj(value: object, stage: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise PerformanceFailure(f"{stage} returned an invalid JSON shape")
    return value


class PerformanceSuite:
    def __init__(
        self, api: HttpClient, mock: HttpClient, probe: Probe, keys: Mapping[str, str], *,
        mock_password: str = "", config: PerformanceConfig | None = None,
        scheduler: Scheduler = run_open_loop, clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep, run_id: str | None = None,
    ) -> None:
        cfg = config or PerformanceConfig()
        cfg.validate()
        req = {"app-iam", "app-oa", "app-mkt"}
        if not req.issubset(keys) or any(not keys[name] for name in req):
            raise ValueError("performance API keys are incomplete")
        self.api, self.mock, self.probe, self.keys = api, mock, probe, dict(keys)
        self.mock_password, self.config = mock_password, cfg
        self.scheduler, self.clock, self.sleeper = scheduler, clock, sleeper
        self.run_id = run_id or uuid4().hex[:8]
        self.phone_bucket = (
            int.from_bytes(hashlib.sha256(self.run_id.encode()).digest()[:2], "big") % 10_000
        )
        self._scheduled_batches: list[tuple[str, str]] = []
        self._lock = Lock()

    def _phone(self, ns: int, idx: int) -> str:
        return f"188{ns * 20_000_000 + self.phone_bucket * 2_000 + idx:08d}"

    def _send(
        self, app: str, cat: str, phone: str, text: str, idx: int, sched: str | None = None,
    ) -> tuple[Mapping[str, object], float]:
        body: dict[str, object] = {
            "category": cat, "mobiles": [phone], "content": text, "biz_id": f"pf-{self.run_id}-{idx}"  # noqa: E501
        }
        if sched is not None:
            body["scheduled_at"] = sched
        t0, hdr = self.clock(), {"X-Api-Key": self.keys[app]}
        resp = self.api.request("POST", "/api/v1/messages/send", payload=body, headers=hdr)
        if resp.status != 200:
            raise PerformanceFailure(f"PERF-01 API acceptance returned HTTP {resp.status}")
        return _obj(resp.data, "PERF-01"), self.clock() - t0

    def _phase_one(self) -> tuple[int, float]:
        sched = (datetime.now(UTC) + timedelta(days=2)).isoformat()
        apps = {"verify": "app-iam", "notice": "app-oa", "market": "app-mkt"}
        texts = {"verify": "验证码123456", "notice": "性能通知", "market": "性能活动回T退订"}

        def accept(ev: LoadEvent) -> float:
            app, phone = apps[ev.kind], self._phone(1, ev.index)
            data, elapsed = self._send(app, ev.kind, phone, texts[ev.kind], ev.index, sched)
            bno = data.get("batch_no")
            if data.get("status") != "scheduled" or not isinstance(bno, str) or not bno:
                raise PerformanceFailure("PERF-01 future request was not scheduled")
            with self._lock:
                self._scheduled_batches.append((bno, app))
            return elapsed

        events = build_acceptance_events(self.config.acceptance_rps, self.config.acceptance_seconds)
        p95 = percentile95(samples := self.scheduler(events, accept))
        if p95 >= ACCEPTANCE_P95_LIMIT_SECONDS:
            raise PerformanceFailure(f"PERF-01 P95 {p95:.3f}s >= {ACCEPTANCE_P95_LIMIT_SECONDS}s")
        return len(samples), p95

    def _wait_mock_send(self, batch_no: str, accepted_at: float) -> float:
        prefix, deadline = batch_no[:24], accepted_at + 10
        while self.clock() <= deadline:
            resp = self.mock.request("GET", "/_mock/state")
            if resp.status != 200:
                raise PerformanceFailure("PERF-02 mock state unavailable")
            calls = _obj(resp.data, "PERF-02").get("send_calls")
            if not isinstance(calls, list):
                raise PerformanceFailure("PERF-02 mock state omitted send_calls")
            if any(
                isinstance(c, dict) and str(c.get("customId", "")).startswith(prefix) for c in calls
            ):
                return max(0.0, self.clock() - accepted_at)
            self.sleeper(0.05)
        raise PerformanceFailure("PERF-02 verify send was not observed within 10s")

    def _phase_two(self) -> tuple[int, int, float]:
        if not self.probe.snapshot().empty:
            raise PerformanceFailure("PERF-02 requires empty active batches and queues")
        if self.mock.request("POST", "/_mock/state", payload={"reset": True}).status != 200:
            raise PerformanceFailure("PERF-02 mock reset failed")
        login = self.api.request("POST", "/api/v1/web/auth/login", payload={
            "provider_code": "ad", "username": "operator01", "password": self.mock_password,
            "session_mode": "refresh", "tab_id": TAB_ID,
        })
        token = _obj(login.data, "PERF-02").get("token") if login.status == 200 else None
        if not isinstance(token, str) or not token:
            raise PerformanceFailure(f"PERF-02 operator login failed: HTTP {login.status}")

        def mixed(ev: LoadEvent) -> float | None:
            if ev.kind == "verify":
                t0, phone = self.clock(), self._phone(2, ev.index)
                data, _ = self._send("app-iam", "verify", phone, "验证码654321", 100_000 + ev.index)
                bno = data.get("batch_no")
                if data.get("status") != "queued" or not isinstance(bno, str):
                    raise PerformanceFailure("PERF-02 verify request was not queued")
                return self._wait_mock_send(bno, t0)
            resp = self.api.request("POST", "/api/v1/web/messages/send", payload={
                "category": "market", "mobiles": [self._phone(3, ev.index)],
                "content": "性能验收活动回T退订", "biz_id": f"pfw-{self.run_id}-{ev.index}",
                "consent_confirmed": True, "is_test": True, "remark": f"perf-{self.run_id}",
            }, headers={"Authorization": f"Bearer {token}"})
            if resp.status != 200 or _obj(resp.data, "PERF-02").get("status") != "queued":
                raise PerformanceFailure(f"PERF-02 bulk acceptance returned HTTP {resp.status}")
            return None

        results = self.scheduler(build_mixed_events(self.config.mixed_seconds), mixed)
        samples = [v for v in results if isinstance(v, float)]
        p95 = percentile95(samples)
        if p95 >= 2:
            raise PerformanceFailure(f"PERF-02 verify P95 {p95:.3f}s is not <2.000s")
        return len(samples), len(results) - len(samples), p95

    def _wait_for_empty(self, timeout_s: int, failure: str) -> float:
        t0 = self.clock()
        while self.clock() <= t0 + timeout_s:
            if self.probe.snapshot().empty:
                return self.clock() - t0
            self.sleeper(1)
        raise PerformanceFailure(f"{failure} within {timeout_s}s")

    def _cleanup_scheduled_batches(self) -> tuple[int, float]:
        with self._lock:
            scheduled = tuple(dict.fromkeys(self._scheduled_batches))
        if not scheduled:
            return 0, 0.0
        t0, cancelled, failed, outcomes = self.clock(), 0, list[tuple[str, str]](), Counter[str]()

        def cancel_one(b: tuple[str, str]) -> int:
            path = f"/api/v1/messages/batches/{urllib.parse.quote(b[0], safe='')}/cancel"
            return self.api.request("POST", path, headers={"X-Api-Key": self.keys[b[1]]}).status

        with ThreadPoolExecutor(max_workers=min(self.config.cleanup_workers, len(scheduled))) as ex:
            futs = {ex.submit(cancel_one, b): b for b in scheduled}
            for fut in as_completed(futs):
                try:
                    status = fut.result()
                except Exception:
                    outcomes["transport"] += 1
                    failed.append(futs[fut])
                    continue
                if status == 200:
                    cancelled += 1
                else:
                    outcomes[f"http_{status}"] += 1
                    failed.append(futs[fut])
        elapsed = max(0.0, self.clock() - t0)
        with self._lock:
            self._scheduled_batches = failed
        if failed:
            detail = ",".join(f"{k}:{v}" for k, v in sorted(outcomes.items()))
            raise PerformanceFailure(
                f"PERF-04 scheduled cleanup failed: failed={len(failed)} total={len(scheduled)} "
                f"cleanup_seconds={elapsed:.3f} outcomes={detail}"
            )
        return cancelled, elapsed

    def run(self) -> PerformanceResult:
        phase_err = clean_err = measured = None
        cancelled, clean_s = 0, 0.0
        try:
            if self.probe.worker_config() != (5, 2):
                raise PerformanceFailure("PERF-00 requires vendor_qps=5 and reserved=2")
            self._wait_for_empty(min(self.config.drain_timeout_s, 120), "PERF-00 previous gate workload did not drain")  # noqa: E501
            acc, acc_p95 = self._phase_one()
            ver, blk, ver_p95 = self._phase_two()
            drain_s = self._wait_for_empty(self.config.drain_timeout_s, "PERF-03 queues did not drain")  # noqa: E501
            measured = (acc, acc_p95, ver, blk, ver_p95, drain_s)
        except Exception as err:
            phase_err = err
        try:
            cancelled, clean_s = self._cleanup_scheduled_batches()
        except Exception as err:
            clean_err = err
        if phase_err is not None or clean_err is not None:
            errs = (phase_err, clean_err)
            parts = [str(e) if isinstance(e, PerformanceFailure) else f"phase failed: {type(e).__name__}" for e in errs if e is not None]  # noqa: E501
            raise PerformanceFailure("; ".join(parts)) from None
        assert measured is not None
        return PerformanceResult(*measured, cancelled, clean_s)


def _load_keys(path: Path) -> dict[str, str]:
    try:
        val = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as err:
        raise ValueError("performance key file is unavailable or invalid") from err
    if not isinstance(val, dict) or any(not isinstance(v, str) for v in val.values()):
        raise ValueError("performance key file must be a string mapping")
    return {str(k): str(v) for k, v in val.items()}


def main(argv: Sequence[str] | None = None) -> int:
    root = Path(__file__).resolve().parents[1]
    p = argparse.ArgumentParser(description=__doc__)
    for flag, default in (("--base", "http://localhost:8000"), ("--mock-base", "http://localhost:9028")):
        p.add_argument(flag, default=default)
    p.add_argument("--keys", type=Path, required=True)
    p.add_argument("--mock-password-file", type=Path, default=root / "deploy/secrets/ldap_bind_password")  # noqa: E501
    p.add_argument("--compose-file", type=Path, default=root / "deploy/docker-compose.yml")
    int_opts = (("--acceptance-rps", 30), ("--acceptance-seconds", 60), ("--mixed-seconds", 60), ("--drain-timeout", 480), ("--cleanup-workers", 64))  # noqa: E501
    for int_flag, int_default in int_opts:
        p.add_argument(int_flag, type=int, default=int_default)
    args = p.parse_args(argv)
    api_client, mock_client = JsonHttpClient(args.base), JsonHttpClient(args.mock_base)
    try:
        cfg = PerformanceConfig(args.acceptance_rps, args.acceptance_seconds, args.mixed_seconds, args.drain_timeout, args.cleanup_workers)  # noqa: E501
        probe = DrainProbe(CommandRunner(), compose_file=args.compose_file, repository_root=root)
        pw = read_secret_file(args.mock_password_file, label="mock password")
        res = PerformanceSuite(api_client, mock_client, probe, _load_keys(args.keys), mock_password=pw, config=cfg).run()  # noqa: E501
    except (OSError, UnicodeError, ValueError, PerformanceFailure) as error:
        print(json.dumps({"status": "failed", "error": str(error)}, ensure_ascii=False))
        return 1
    finally:
        for client in (api_client, mock_client):
            client.close()
    print(json.dumps({"status": "success", **asdict(res)}, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
