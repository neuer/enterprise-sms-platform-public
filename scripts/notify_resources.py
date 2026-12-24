"""仅在已验归属的独占 D4 Mock 中只读采集。主机不读取容器内的真实连接信息。"""

from __future__ import annotations

import contextlib
import json
import os
import select
import subprocess
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import g2_scope
import notify_perf
from notify_capacity import checked

_PG = """
WITH sessions AS (
 SELECT count(*) AS clients,
  count(*) FILTER(WHERE state='active') AS active,
  count(*) FILTER(WHERE wait_event_type='Lock') AS blockers,
  count(*) FILTER(WHERE application_name='sms-notify-auth') AS auth_pool,
  count(*) FILTER(WHERE application_name='sms-notify-accept') AS accept_pool,
  count(*) FILTER(WHERE application_name IN ('sms-notify-accept','sms-notify-auth')
  AND state!='idle') AS busy_pool
 FROM pg_stat_activity WHERE datname=current_database() AND pid!=pg_backend_pid()
), jobs AS (
 SELECT count(*) AS old_work,
 COALESCE(max(extract(epoch FROM (now()-created_at))),0) AS old_age
 FROM outbox_event WHERE state IN ('pending','leased','published','processing')
), extra AS (
 SELECT count(*) AS new_work,
 COALESCE(max(extract(epoch FROM (now()-created_at))),0) AS new_age
 FROM notify_outbox WHERE status IN ('ready','leased','published')
)
SELECT row_to_json(snapshot) FROM (
 SELECT * FROM sessions CROSS JOIN jobs CROSS JOIN extra
) snapshot;
"""
_REDIS = """
import json,sys
from app.settings import get_settings
from redis import Redis
s=get_settings()
if s.environment not in ('test','development') or not s.vendor_mock or not s.channel_mock:
    raise RuntimeError('mock required')
domain,=sys.argv[1:]
if domain=='broker' and s.sms_component=='background' and s.redis_broker_role=='dispatcher':
    url=s.redis_broker_url
elif domain=='control' and s.sms_component=='api':
    url=s.redis_control_url
else:
    raise RuntimeError('wrong domain')
with Redis.from_url(url,socket_timeout=1.5) as client:
    for line in sys.stdin:
        stats=client.execute_command('INFO','memory')
        print(json.dumps({domain:[int(stats['used_memory']),int(stats['maxmemory'])]}),flush=True)
"""


def _call(proc: subprocess.Popen[str], query: str) -> dict[str, Any]:
    if proc.stdin is None or proc.stdout is None:
        raise RuntimeError("missing descriptors")
    proc.stdin.write(query + "\n")
    proc.stdin.flush()
    checked(bool(select.select([proc.stdout], [], [], 4)[0]), "resource sample timeout")
    data = json.loads(proc.stdout.readline(4096))
    if not isinstance(data, dict):
        raise RuntimeError("invalid measurement")
    return data


def summary(
    rows: Sequence[Mapping[str, Any]], peak: int, stress: bool
) -> dict[str, Any]:
    checked(
        len(rows) >= 110 and 0 < peak <= 545259520,
        "incomplete capacity or high channel memory",
    )
    max_gap = max(b["t"] - a["t"] for a, b in zip(rows, rows[1:], strict=False))
    checked(
        0 < max_gap <= 4
        and all(b["t"] > a["t"] for a, b in zip(rows, rows[1:], strict=False)),
        "resource gap",
    )
    maxima = {
        k: max(r[k] for r in rows)
        for k in (
            "clients",
            "active",
            "blockers",
            "old_work",
            "new_work",
            "old_age",
            "new_age",
            "busy_pool",
            "auth_pool",
            "accept_pool",
        )
    }
    for r in rows:
        checked(
            0 <= r["auth_pool"] <= 2
            and 0 <= r["accept_pool"] <= 4
            and 0 <= r["busy_pool"] <= 6
            and r["clients"] > 0,
            "pool budget",
        )
        for domain in ("control", "broker"):
            used, limit = r[domain]
            checked(0 < used < limit, "invalid Redis sample")
            maxima[domain + "_peak_bytes"] = max(
                maxima.get(domain + "_peak_bytes", 0), used
            )
            maxima[domain + "_max_fraction"] = max(
                maxima.get(domain + "_max_fraction", 0), used / limit
            )
    if stress:
        checked(
            maxima["auth_pool"] >= 1 and maxima["accept_pool"] >= 1,
            "new pools not observed",
        )
    return dict(
        channel_peak_bytes=peak,
        peak_MiB=peak / 1048576,
        observations=len(rows),
        max_gap_s=max_gap,
        maxima=maxima,
    )


class Sampler:
    def __init__(self, project: str):
        self.pg = [
            "docker",
            "exec",
            "-i",
            project + "-postgres-1",
            "psql",
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "sms_owner",
            "-d",
            "sms",
        ]

        # 派发进程只持 broker 权限，控制面采样在 API 中完成。
        def probe(service: str, domain: str) -> list[str]:
            return [
                "docker",
                "exec",
                "-i",
                project + "-" + service + "-1",
                "python",
                "-B",
                "-u",
                "-c",
                _REDIS,
                domain,
            ]

        self.broker = probe("outbox-dispatcher", "broker")
        self.control = probe("api", "control")
        self.stop = threading.Event()
        self.ready = threading.Event()
        self.rows: list[dict[str, Any]] = []
        self.failed = True

    def collect(self) -> None:
        with contextlib.ExitStack() as stack:
            try:
                pg, broker, control = [
                    stack.enter_context(
                        subprocess.Popen(
                            cmd,
                            text=True,
                            stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL,
                        )
                    )
                    for cmd in (self.pg, self.broker, self.control)
                ]
                while not self.stop.is_set():
                    t = time.monotonic()
                    self.rows.append(
                        dict(
                            t=t,
                            at=notify_perf.now(),
                            **_call(pg, _PG),
                            **_call(broker, "sample"),
                            **_call(control, "sample"),
                        )
                    )
                    self.ready.set()
                    self.stop.wait(max(0.01, 1 - (time.monotonic() - t)))
                for p in (pg, broker, control):
                    if p.stdin:
                        p.stdin.close()
                    checked(p.wait(5) == 0, "sampling helper exit")
                self.failed = False
            except (RuntimeError, ValueError, OSError, subprocess.SubprocessError):
                self.ready.set()


@contextlib.contextmanager
def collect(path: Path, stress: bool) -> Iterator[None]:
    project, run = g2_scope.check_environment(os.environ)
    g2_scope.verify("after", os.environ)
    checked(not path.exists(), "preserve capacity evidence")
    ids = {}
    for service in (
        "worker-channel",
        "api",
        "postgres",
        "outbox-dispatcher",
        "redis-auth",
        "redis",
        "redis-control",
    ):
        raw = subprocess.check_output(
            [
                "docker",
                "inspect",
                "--format",
                '{{.Id}} {{index .Config.Labels "org.sms.g2.run"}} {{.RestartCount}}',
                project + "-" + service + "-1",
            ],
            text=True,
        ).split()
        checked(raw[1:] == [run, "0"], "unexpected service identity")
        ids[service] = raw[0]
    sampler = Sampler(project)
    report: dict[str, Any] = dict(
        tree_components=ids,
        collector=notify_perf.digest(Path(__file__)),
        samples=sampler.rows,
    )
    worker = threading.Thread(target=sampler.collect, daemon=True)
    worker.start()
    try:
        checked(
            sampler.ready.wait(15) and bool(sampler.rows),
            "datastore observation unavailable",
        )
        yield
    finally:
        sampler.stop.set()
        worker.join(15)
        try:
            checked(not worker.is_alive() and not sampler.failed, "incomplete sampling")
            peak = {}
            for service, cid in ids.items():
                current = subprocess.check_output(
                    [
                        "docker",
                        "inspect",
                        "--format",
                        "{{.Id}} {{.RestartCount}}",
                        project + "-" + service + "-1",
                    ],
                    text=True,
                ).split()
                checked(current == [cid, "0"], "resource identity changed")
                peak[service] = int(
                    subprocess.check_output(
                        ["docker", "exec", cid, "cat", "/sys/fs/cgroup/memory.peak"]
                    )
                )
            report["cgroup_peak_bytes"] = peak
            report["summary"] = summary(sampler.rows, peak["worker-channel"], stress)
        finally:
            with path.open("x") as f:
                json.dump(report, f, allow_nan=False, sort_keys=True)
