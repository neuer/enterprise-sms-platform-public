"""在 D4 全隔离栈对照原生 v1 与两个通知入口并发时的逐请求测量。"""

from __future__ import annotations

import contextlib
import http.client
import ipaddress
import json
import os
import re
import subprocess
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import IO, Any

import g2_loopback
import notify_perf
from perf_smoke import PerformanceFailure

# 第三个来源只给 web 发无凭据探测。不参与 v1、预览或发现的吞吐量统计。
_GAUGE = """
import concurrent.futures, http.client, json, sys
from pathlib import Path
if any(r.split()[1] == "00000000" for r in Path("/proc/net/route").read_text().splitlines()[1:]):
    raise RuntimeError("no default route allowed")
def measure(path):
    c=http.client.HTTPConnection("web",8080,timeout=3)
    try:
        c.request("POST",path,b"{}",{"Host":"mock.invalid","Content-Type":"application/json"})
        ip=c.sock.getsockname()[0]
        r=c.getresponse()
        body=r.read()
        return [ip,r.status, r.getheader("Content-Type","").split(";")[0],len(body)]
    finally:
        c.close()
with concurrent.futures.ThreadPoolExecutor(2) as pool:
    for line in sys.stdin:
        print(json.dumps(list(pool.map(measure,["/api/v2/notify/preview","/mcp"]))),flush=True)
"""
_NAME = "notify_discover_capabilities"
_NS = "io.modelcontextprotocol/"
_VERSION = "2026-07-28"
_MCP = json.dumps(
    {
        "jsonrpc": "2.0",
        "id": "bench",
        "method": "tools/call",
        "params": {
            "name": _NAME,
            "arguments": {},
            "_meta": {
                _NS + "protocolVersion": _VERSION,
                _NS + "clientInfo": {"name": "local", "version": "1"},
                _NS + "clientCapabilities": {},
            },
        },
    },
    separators=(",", ":"),
).encode("ascii")
_NAMES = ("rest_v2", "mcp")


def checked(test: bool, reason: str) -> None:
    if not test:
        raise PerformanceFailure(reason)


class Gauge:
    """独立 ingress 源，空载应为 401，满载必须同时出现两个代理 503。"""

    def __init__(self, writing: IO[str], reading: IO[str], project: str):
        self.writing = writing
        self.reading = reading
        self.sources = {
            g2_loopback.ingress_address(project, second=k) for k in (True, False)
        }
        self.ip = ""
        checked(len(self.sources) == 2, "origins not independent")

    def sample(self, full: bool) -> dict[str, Any]:
        start = notify_perf.now()
        self.writing.write("\n")
        self.writing.flush()
        rows = json.loads(self.reading.readline(2048))
        end = notify_perf.now()
        checked(len(rows) == 2, "incomplete ingress probe")
        ip = rows[0][0]
        checked(
            ip not in self.sources
            and ipaddress.ip_address(ip)
            in ipaddress.ip_network(os.environ["SMS_INGRESS_SUBNET"])
            and self.ip in ("", ip),
            "third origin lost",
        )
        self.ip = ip
        for index, (origin, status, media, size) in enumerate(rows):
            checked(
                origin == ip and type(size) is int and 0 <= size < 4096, "invalid gauge"
            )
            if full:
                checked(
                    status == 503 and media == "text/html" and size > 0,
                    "global limit not observed",
                )
            else:
                # 第一项是 REST 错误封装，第二项是 MCP 的空正文 Bearer 挑战。
                checked(
                    status == 401
                    and media == "application/json"
                    and (size == 0 if index else size > 0),
                    "unauthenticated reference did not reach API",
                )
        return dict(
            start=start,
            end=end,
            http=[r[1] for r in rows],
            media=[r[2] for r in rows],
            size=[r[3] for r in rows],
        )


@contextlib.contextmanager
def gauge() -> Iterator[Gauge]:
    cmd = g2_loopback._command()
    project = os.environ["COMPOSE_PROJECT_NAME"]
    i = cmd.index("--name") + 1
    checked(cmd[i] == project + "-g2-link" and cmd[-3] == "-c", "unexpected G2 wrapper")
    cmd[i] = project + "-origin-proof"
    cmd[-2:] = [_GAUGE]
    with subprocess.Popen(
        cmd, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as proc:
        if proc.stdin is None or proc.stdout is None:
            raise PerformanceFailure("missing gauge descriptors")
        try:
            yield Gauge(proc.stdin, proc.stdout, project)
        finally:
            proc.stdin.close()
            checked(proc.wait(timeout=15) == 0, "gauge failed")


class Stream:
    """有上界的合成请求。先传首帧，在代理探测结束立即并行传完剩余 JSON。"""

    def __init__(self, port: int, zone: str, key: str, preview: bytes):
        self.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
        self.mcp = zone == "mcp"
        self.body = _MCP if self.mcp else preview
        self.headers = {
            "Host": "mock.invalid",
            "Content-Type": "application/json",
            "Content-Length": str(len(self.body)),
            "Accept": "application/json, text/event-stream",
        }
        if self.mcp:
            self.headers.update(
                {
                    "Authorization": "Bearer " + key,
                    "MCP-Method": "tools/call",
                    "MCP-Name": _NAME,
                    "MCP-Protocol-Version": _VERSION,
                }
            )
        else:
            self.headers["X-Api-Key"] = key

    def begin(self) -> None:
        self.conn.request(
            "POST",
            "/mcp" if self.mcp else "/api/v2/notify/preview",
            self.body[:1],
            self.headers,
        )

    def finish(self) -> dict[str, Any]:
        t = time.monotonic()
        self.conn.send(self.body[1:])
        r = self.conn.getresponse()
        raw = r.read(8192)
        valid = False
        if r.status == 200 and len(raw) <= 7900:
            data = json.loads(raw)
            if self.mcp:
                valid = (
                    data.get("id") == "bench"
                    and data.get("result", {}).get("isError") is False
                    and bool(data["result"].get("structuredContent"))
                )
            else:
                valid = data.get("valid") is True
        return dict(
            status=r.status, ok=valid, size=len(raw), ms=(time.monotonic() - t) * 1000
        )


class Pressure:
    """同时使用两个真实来源。每源 REST、MCP 各四个持续复用的连接。"""

    def __init__(self, ports: tuple[int, int], key: str, preview: bytes, meter: Gauge):
        checked(
            len(set(ports)) == 2 and all(1024 <= i <= 65535 for i in ports),
            "bad origins",
        )
        checked(
            bool(re.fullmatch(r"ql2_svc_[0-9a-f]{64}", key)),
            "synthetic service required",
        )
        checked(
            "biz_id" not in json.loads(preview) and len(preview) < 8192, "preview only"
        )
        self.clients = [
            Stream(port, zone, key, preview)
            for zone in _NAMES
            for port in ports
            for _ in range(4)
        ]
        self.meter = meter
        self.started = threading.Event()
        self.done = threading.Event()
        self.error = False
        self.intervals: list[dict[str, Any]] = []

    def run(self) -> None:
        try:
            with ThreadPoolExecutor(max_workers=16) as pool:
                while not self.done.is_set():
                    began = time.monotonic()
                    row: dict[str, Any] = {"start": notify_perf.now()}
                    self.intervals.append(row)
                    for c in self.clients:
                        c.begin()
                    # 等最后一条隔离管线交付首帧，三源走相同的实际 Nginx。
                    time.sleep(0.065)
                    row["gauge"] = self.meter.sample(True)
                    row["release"] = notify_perf.now()
                    raw = list(pool.map(Stream.finish, self.clients))
                    row.update(end=notify_perf.now(), rest_v2=raw[:8], mcp=raw[8:])
                    checked(all(r["ok"] for r in raw), "unsuccessful business request")
                    self.started.set()
                    # 脉冲负载。所有采样、拒绝及间隔逐项留存，不能只取一次瞬时双满。
                    self.done.wait(max(0, 1 - (time.monotonic() - began)))
        except Exception:
            self.error = True
            self.started.set()
        finally:
            for client in self.clients:
                client.conn.close()

    def verify(self, stage: str) -> None:
        checked(
            not self.error and self.started.is_set(), f"invalid pressure before {stage}"
        )


def _time(v: str) -> float:
    d = datetime.fromisoformat(v)
    checked(d.tzinfo is not None, "timezone required")
    return d.timestamp()


def evaluate(
    v1: Mapping[str, Any], waves: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """所有通过探针的区间都必须有十六个真实业务结果。分两个阶段核足量重叠。"""
    notify_perf.validate(v1)
    intervals: list[tuple[float, float, float]] = []
    stats = {}
    for w in waves:
        g = w["gauge"]
        checked(
            g["http"] == [503, 503]
            and g["media"] == ["text/html"] * 2
            and len(g.get("size", [])) == 2
            and all(type(n) is int and 0 < n < 4096 for n in g["size"]),
            "missing dual saturation",
        )
        a, b, c, r, d = map(
            _time, (w["start"], g["start"], g["end"], w["release"], w["end"])
        )
        checked(
            a < b <= c <= r < d
            and d - a < 8
            and (not intervals or a >= intervals[-1][2]),
            "overlap evidence invalid",
        )
        intervals.append((b, c, d))
    for name in _NAMES:
        measured = [r for w in waves for r in w[name]]
        checked(
            bool(measured)
            and all(len(w[name]) == 8 for w in waves)
            and all(
                r["status"] == 200
                and r["ok"]
                and 0 < r["size"] <= 7900
                and 0 < r["ms"] < 8000
                for r in measured
            ),
            "incomplete business requests",
        )
        stats[name] = dict(
            sent=len(measured),
            accepted=len(measured),
            failed=0,
            rejected=0,
            observations=len(waves),
            probed_over_limit=len(waves),
            after_release_ms=notify_perf.quantiles([r["ms"] / 1000 for r in measured]),
        )
    for stage in ("acceptance", "mixed"):
        s = v1["stages"][stage]
        a, b = _time(s["start"]), _time(s["end"])
        hits = [start for start, end, _ in intervals if a <= start <= end <= b]
        marks = [a, *hits, b]
        gap = max(y - x for x, y in zip(marks, marks[1:], strict=False))
        checked(len(hits) >= 40 and gap <= 4, "insufficient simultaneous samples")
        stats[stage] = dict(
            double_full=len(hits), max_gap_s=gap, verify_p95_ms=s["latency_ms"]["p95"]
        )
    return stats


def measure(
    path: Path, keys: Path, credential: str, preview: bytes, group: str, stress: bool
) -> dict[str, Any]:
    """相同网络、相同业务轨迹与固定门限，基线不发送新入口流量。"""
    detail = path.with_suffix(".zones.json")
    checked(not detail.exists() and not path.exists(), "preserve previous samples")
    with notify_perf.second_source() as second, gauge() as meter:
        captures: dict[str, Any] = {
            "stress": stress,
            "origins": sorted(meter.sources),
            "collector": notify_perf.digest(Path(__file__)),
        }
        load = Pressure(
            (int(os.environ["WEB_PORT"]), second), credential, preview, meter
        )
        thread = threading.Thread(target=load.run, daemon=True)
        try:
            captures.update(before=meter.sample(False), third=meter.ip)
            if stress:
                thread.start()
                checked(load.started.wait(15), "pressure unavailable")
                load.verify("start")
            try:
                v1 = notify_perf._sample(
                    path, keys, load.verify if stress else lambda _: None, group, second
                )
            finally:
                if stress:
                    load.done.set()
                    thread.join(20)
                    checked(
                        not thread.is_alive() and not load.error,
                        "invalid overlapping cohort",
                    )
            captures.update(after=meter.sample(False))
            if stress:
                captures["summary"] = evaluate(v1, load.intervals)
            return v1
        finally:
            if thread.is_alive():
                load.done.set()
                thread.join(20)
            captures["waves"] = load.intervals
            with detail.open("x", encoding="utf8") as f:
                json.dump(captures, f, allow_nan=False, sort_keys=True)
