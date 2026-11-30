"""厂商量级压测配置模型、运行时参数客户端与排空探针。"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from admin_write_client import AdminWriteClient  # noqa: E402
from perf_smoke import (  # noqa: E402
    CommandRunner,
    DrainSnapshot,
    HttpClient,
    LoadEvent,
    PerformanceFailure,
    Runner,
    percentile,
    percentile95,
)

ROW_BUDGET_TOTAL = 200_000
PHASE_A_BATCHES = 8
PHASE_A_PHONES = 10_000
PHASE_A_P95_LIMIT_SECONDS = 3.0
PHASE_A_ROW_BUDGET = 80_000
PHASE_B_RATES: tuple[int, ...] = (20, 50, 100, 200)
PHASE_B_SECONDS = 20
PHASE_B_P95_LIMIT_SECONDS = 2.0
PHASE_B_ROW_BUDGET = 40_000
PHASE_B_VENDOR_QPS = 200
PHASE_B_RESERVED_QPS = 40
PHASE_C_BATCHES = 60
PHASE_C_PHONES = 1_000
PHASE_C_VENDOR_QPS = 20
PHASE_C_RESERVED_QPS = 8
PHASE_C_BATCH_SIZE = 1_000
PHASE_C_ROW_BUDGET = 60_000
PHASE_D_WAVE_PHONES = 10_000
GETREPORT_SAFE_PHONES = 15_000
MOCK_REPORT_READY_S = 2.0
ASSUMED_REPORT_POLL_S = 10
PHASE_D1_VENDOR_QPS = 20
PHASE_D1_RESERVED_QPS = 8
PHASE_D1_BATCH_SIZE = 500
PHASE_D1_BATCHES = 40
PHASE_D1_PHONES = 500
PHASE_D1_BATCH_RPS = 2.0
PHASE_D2_VENDOR_QPS = 20
PHASE_D2_RESERVED_QPS = 8
PHASE_D2_BATCH_SIZE = 1_000
PHASE_D2_BATCHES = 20
PHASE_D2_PHONES = 1_000
PHASE_D2_BATCH_RPS = 1.0
PHASE_D3_VENDOR_QPS = 40
PHASE_D3_RESERVED_QPS = 16
PHASE_D3_BATCH_SIZE = 500
PHASE_D3_BATCHES = 40
PHASE_D3_PHONES = 500
PHASE_D3_BATCH_RPS = 2.0
PHASE_D_ROW_BUDGET = 80_000
DRAIN_TIMEOUT_S = 480
RESTORE_VENDOR_QPS = 5
RESTORE_RESERVED_QPS = 2
RESTORE_BATCH_SIZE = 500
ALLOWED_MOCK_HOSTS = frozenset({"127.0.0.1", "localhost", "mock-vendor"})
ALLOWED_PHASES = frozenset({"a", "b", "c", "d"})
NOTICE_APP = "app-oa"
NOTICE_CONTENT = "量级压测通知"
RESTORE_KEYS = ("vendor_qps", "reserved_realtime_qps", "vendor_batch_size")
POLL_REPORT_TASK = "app.tasks.poll_report"
POLL_REPORT_QUEUE = "realtime-report"

Scheduler = Callable[[Sequence[LoadEvent], Callable[[LoadEvent], Any]], list[Any]]


def refuse_simultaneous_maxima(*, vendor_qps: int, vendor_batch_size: int) -> None:
    if vendor_qps >= PHASE_B_VENDOR_QPS and vendor_batch_size >= PHASE_C_BATCH_SIZE:
        raise PerformanceFailure(
            "SCALE-00 refuses simultaneous 200 QPS and 1000-number chunks"
        )


def parse_phases(raw: str) -> tuple[str, ...]:
    """允许在共享机续跑时跳过已消耗行预算的阶段，例如只跑 C 或只跑 D。"""

    phases = tuple(item.strip() for item in raw.split(",") if item.strip())
    if not phases or any(phase not in ALLOWED_PHASES for phase in phases):
        raise PerformanceFailure("SCALE-00 phases must be a, b, c, and/or d")
    if len(phases) != len(set(phases)):
        raise PerformanceFailure("SCALE-00 phases must not repeat")
    return phases


def mock_send_phone_counts(state: Mapping[str, Any]) -> list[int]:
    calls = state.get("send_calls")
    if not isinstance(calls, list):
        raise PerformanceFailure("SCALE-02 mock state omitted send_calls")
    counts: list[int] = []
    for item in calls:
        if not isinstance(item, dict):
            raise PerformanceFailure("SCALE-02 mock send_calls are invalid")
        mobile = item.get("mobile")
        if not isinstance(mobile, str) or not mobile:
            raise PerformanceFailure("SCALE-02 mock send omitted mobiles")
        counts.append(len(mobile.split(",")))
    return counts


def latency_detail(samples: Sequence[float]) -> str:
    return (
        f"p50={percentile(samples, 0.50):.3f}s "
        f"p90={percentile(samples, 0.90):.3f}s "
        f"p95={percentile95(samples):.3f}s "
        f"p99={percentile(samples, 0.99):.3f}s "
        f"max={max(samples):.3f}s"
    )


@dataclass(frozen=True, slots=True)
class VendorScaleConfig:
    total_row_budget: int = ROW_BUDGET_TOTAL
    phase_a_batches: int = PHASE_A_BATCHES
    phase_a_phones: int = PHASE_A_PHONES
    phase_a_p95_s: float = PHASE_A_P95_LIMIT_SECONDS
    phase_b_rates: tuple[int, ...] = PHASE_B_RATES
    phase_b_seconds: int = PHASE_B_SECONDS
    phase_b_p95_s: float = PHASE_B_P95_LIMIT_SECONDS
    measure_phase_b: bool = False
    phase_b_row_budget: int = PHASE_B_ROW_BUDGET
    phase_c_batches: int = PHASE_C_BATCHES
    phase_c_phones: int = PHASE_C_PHONES
    phase_c_row_budget: int = PHASE_C_ROW_BUDGET
    measure_throughput: bool = False
    throughput_fail_closed: bool = False
    phase_d_include_d3: bool = True
    phase_d_wave_phones: int = PHASE_D_WAVE_PHONES
    phase_d1_batches: int = PHASE_D1_BATCHES
    phase_d1_phones: int = PHASE_D1_PHONES
    phase_d1_vendor_qps: int = PHASE_D1_VENDOR_QPS
    phase_d1_reserved_qps: int = PHASE_D1_RESERVED_QPS
    phase_d1_batch_size: int = PHASE_D1_BATCH_SIZE
    phase_d1_batch_rps: float = PHASE_D1_BATCH_RPS
    phase_d2_batches: int = PHASE_D2_BATCHES
    phase_d2_phones: int = PHASE_D2_PHONES
    phase_d2_vendor_qps: int = PHASE_D2_VENDOR_QPS
    phase_d2_reserved_qps: int = PHASE_D2_RESERVED_QPS
    phase_d2_batch_size: int = PHASE_D2_BATCH_SIZE
    phase_d2_batch_rps: float = PHASE_D2_BATCH_RPS
    phase_d3_batches: int = PHASE_D3_BATCHES
    phase_d3_phones: int = PHASE_D3_PHONES
    phase_d3_vendor_qps: int = PHASE_D3_VENDOR_QPS
    phase_d3_reserved_qps: int = PHASE_D3_RESERVED_QPS
    phase_d3_batch_size: int = PHASE_D3_BATCH_SIZE
    phase_d3_batch_rps: float = PHASE_D3_BATCH_RPS
    phase_d_row_budget: int = PHASE_D_ROW_BUDGET
    drain_timeout_s: int = DRAIN_TIMEOUT_S
    phases: tuple[str, ...] = ("a", "b", "c")

    def enabled(self, phase: str) -> bool:
        return phase in self.phases

    def phase_d_stages(self) -> tuple[tuple[str, int, int, int, int, int, float], ...]:
        stages: tuple[tuple[str, int, int, int, int, int, float], ...] = (
            (
                "d1",
                self.phase_d1_vendor_qps,
                self.phase_d1_reserved_qps,
                self.phase_d1_batch_size,
                self.phase_d1_batches,
                self.phase_d1_phones,
                self.phase_d1_batch_rps,
            ),
            (
                "d2",
                self.phase_d2_vendor_qps,
                self.phase_d2_reserved_qps,
                self.phase_d2_batch_size,
                self.phase_d2_batches,
                self.phase_d2_phones,
                self.phase_d2_batch_rps,
            ),
        )
        if self.phase_d_include_d3:
            stages += (
                (
                    "d3",
                    self.phase_d3_vendor_qps,
                    self.phase_d3_reserved_qps,
                    self.phase_d3_batch_size,
                    self.phase_d3_batches,
                    self.phase_d3_phones,
                    self.phase_d3_batch_rps,
                ),
            )
        return stages

    def planned_phase_d_phones(self) -> int:
        return sum(
            batches * phones
            for _name, _qps, _res, _batch, batches, phones, _rps in self.phase_d_stages()
        )

    def validate(self) -> None:
        if not self.phases or any(phase not in ALLOWED_PHASES for phase in self.phases):
            raise ValueError("vendor-scale phases must be a, b, c, and/or d")
        if self.enabled("a") and self.enabled("c") and self.enabled("d"):
            raise ValueError("vendor-scale refuses A+C+D in one invocation")
        planned = 0
        if self.enabled("a"):
            planned += self.phase_a_batches * self.phase_a_phones
        if self.enabled("b"):
            planned += self.phase_b_row_budget
        if self.enabled("c"):
            planned += self.phase_c_batches * self.phase_c_phones
        if self.enabled("d"):
            planned += self.planned_phase_d_phones()
        if planned > self.total_row_budget:
            raise ValueError("vendor-scale phase budgets exceed the hard row cap")
        if self.phase_a_batches * self.phase_a_phones > PHASE_A_ROW_BUDGET:
            raise ValueError("phase A exceeds its row budget")
        if self.phase_c_batches * self.phase_c_phones > PHASE_C_ROW_BUDGET:
            raise ValueError("phase C exceeds its row budget")
        if self.planned_phase_d_phones() > self.phase_d_row_budget:
            raise ValueError("phase D exceeds its row budget")
        if min(self.phase_a_batches, self.phase_a_phones, self.drain_timeout_s) < 1:
            raise ValueError("vendor-scale durations and counts must be positive")
        if any(rate < 1 for rate in self.phase_b_rates) or self.phase_b_seconds < 1:
            raise ValueError("phase B rates and duration must be positive")
        if self.phase_b_p95_s <= 0:
            raise ValueError("phase B P95 limit must be positive")
        if self.enabled("d"):
            if self.phase_d_wave_phones < 1:
                raise ValueError("phase D wave phones must be positive")
            if self.phase_d2_vendor_qps >= PHASE_B_VENDOR_QPS:
                raise ValueError("phase D2 refuses vendor_qps>=200")
            if self.phase_d3_batch_size >= PHASE_C_BATCH_SIZE:
                raise ValueError("phase D3 refuses 1000-number chunks")
            for (
                name,
                qps,
                reserved,
                batch_size,
                batches,
                phones,
                batch_rps,
            ) in self.phase_d_stages():
                if min(qps, reserved, batch_size, batches, phones) < 1 or batch_rps <= 0:
                    raise ValueError(
                        f"phase {name} durations and counts must be positive"
                    )
                if reserved >= qps:
                    raise ValueError(
                        f"phase {name} reserved_realtime_qps must be < vendor_qps"
                    )
                refuse_simultaneous_maxima(
                    vendor_qps=qps, vendor_batch_size=batch_size
                )
                wave_phones = batches * phones
                if wave_phones % 2 != 0:
                    raise ValueError(f"phase {name} must split into two equal waves")
                if self.phase_d_wave_phones * 2 != wave_phones:
                    raise ValueError(
                        f"phase {name} waves must be two packs of {self.phase_d_wave_phones}"
                    )
                if self.phase_d_wave_phones % phones != 0:
                    raise ValueError(
                        f"phase {name} wave phones must divide by batch size"
                    )


@dataclass(frozen=True, slots=True)
class RampResult:
    target_rps: int
    accepted: int
    accept_p50_s: float
    accept_p90_s: float
    accept_p95_s: float
    accept_p99_s: float
    accept_max_s: float
    mock_sends: int
    mock_sends_per_s: float
    http_errors: int
    p95_gate_applied: bool


@dataclass(frozen=True, slots=True)
class ThroughputResult:
    name: str
    vendor_qps: int
    reserved_realtime_qps: int
    vendor_batch_size: int
    phones_accepted: int
    batches_accepted: int
    mock_sends: int
    phones_per_send_min: int
    phones_per_send_avg: float
    phones_per_send_max: int
    mock_phones_per_s: float
    inject_seconds: float
    drain_seconds: float
    delivered_increment: int
    sending_leftover: int
    uncertain: int
    phones_completed_per_s: float
    accept_p50_s: float
    accept_p90_s: float
    accept_p95_s: float
    accept_p99_s: float
    accept_max_s: float
    p95_gate_applied: bool
    pending_reports_peak: int
    official_poll_waves: int


@dataclass(frozen=True, slots=True)
class VendorScaleResult:
    rows_accepted: int
    phase_a_requests: int
    phase_a_p95_s: float
    cancelled_scheduled_batches: int
    phase_b_ramps: tuple[RampResult, ...]
    phase_c_requests: int
    phase_c_mock_sends: int
    phase_c_max_phones_per_send: int
    drain_seconds: float
    restored_vendor_qps: int
    restored_reserved_qps: int
    restored_batch_size: int
    phase_d_stages: tuple[ThroughputResult, ...]
    measure_throughput: bool


class RuntimeConfigClient:
    """通过管理 API 临时改发送参数，失败也必须回到 5/2/500。"""

    def __init__(self, api: HttpClient, token: str, password: str) -> None:
        self.api = api
        self._headers = {"Authorization": f"Bearer {token}"}
        self.admin = AdminWriteClient(
            api,
            token,
            password,
            failure=PerformanceFailure,
            label="SCALE-00",
        )
        self.original: dict[str, str] = {}

    def _auth(self) -> Mapping[str, str]:
        return self._headers

    def snapshot(self) -> dict[str, str]:
        response = self.api.request(
            "GET", "/api/v1/web/admin/configs", headers=self._auth()
        )
        if response.status != 200:
            raise PerformanceFailure(
                f"SCALE-00 config list returned HTTP {response.status}"
            )
        rows = response.data
        if not isinstance(rows, list):
            raise PerformanceFailure("SCALE-00 config list is invalid")
        values: dict[str, str] = {}
        for item in rows:
            if not isinstance(item, dict):
                continue
            key = item.get("key")
            value = item.get("value")
            if key in RESTORE_KEYS and isinstance(value, str):
                values[key] = value
        if set(values) != set(RESTORE_KEYS):
            raise PerformanceFailure("SCALE-00 sending config snapshot is incomplete")
        self.original = values
        return dict(values)

    def apply(self, updates: Mapping[str, str]) -> None:
        vendor_qps = int(
            updates.get("vendor_qps", self.original.get("vendor_qps", "5"))
        )
        batch_size = int(
            updates.get(
                "vendor_batch_size", self.original.get("vendor_batch_size", "500")
            )
        )
        refuse_simultaneous_maxima(vendor_qps=vendor_qps, vendor_batch_size=batch_size)
        response = self.admin.update_configs(updates)
        if response.status != 200:
            raise PerformanceFailure(
                f"SCALE-00 config update returned HTTP {response.status}"
            )

    def restore(self) -> None:
        self.apply(
            {
                "vendor_qps": str(RESTORE_VENDOR_QPS),
                "reserved_realtime_qps": str(RESTORE_RESERVED_QPS),
                "vendor_batch_size": str(RESTORE_BATCH_SIZE),
            }
        )


class SmsComposeDrainProbe:
    """通过 sms-compose exec 读 queued/sending 与三条队列，不回显主机。"""

    def __init__(self, runner: Runner) -> None:
        self.runner = runner

    @staticmethod
    def _count(output: bytes) -> int:
        value = output.decode("ascii", errors="strict").strip()
        if not value.isdecimal():
            raise PerformanceFailure("SCALE-03 probe returned an invalid count")
        return int(value)

    def snapshot(self) -> DrainSnapshot:
        active = self._count(
            self.runner.run(
                [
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
                ]
            )
        )
        queue_output = self.runner.run(
            [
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
            ]
        )
        lines = queue_output.decode("ascii", errors="strict").splitlines()
        if len(lines) != 3 or any(not value.isdecimal() for value in lines):
            raise PerformanceFailure("SCALE-03 probe returned invalid queue counts")
        return DrainSnapshot(
            active,
            dict(zip(("realtime", "bulk", "callback"), map(int, lines), strict=True)),
        )

    def _sql(self, statement: str) -> str:
        output = self.runner.run(
            [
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
                statement,
            ]
        )
        return output.decode("ascii", errors="strict")

    def message_status_counts(self) -> tuple[int, int, int]:
        text = self._sql(
            "SELECT "
            "(SELECT count(*) FROM sms_message WHERE status='delivered')||' ' ||"
            "(SELECT count(*) FROM sms_message WHERE status IN ('pending','sent'))||' ' ||"
            "(SELECT count(*) FROM sms_chunk WHERE status='uncertain')"
        ).strip()
        parts = text.split()
        if len(parts) != 3 or any(not item.isdecimal() for item in parts):
            raise PerformanceFailure("SCALE-03 status counts are invalid")
        delivered, leftover, uncertain = (int(item) for item in parts)
        return delivered, leftover, uncertain

    def trigger_poll_report(self) -> None:
        """官方 poll_report 走独立 exec 进程，打 realtime-report，不占发送槽。"""

        try:
            self.runner.run(
                [
                    "exec",
                    "-T",
                    "worker-report",
                    "python",
                    "-c",
                    (
                        "from app.tasks import app;"
                        "app.send_task("
                        f"'{POLL_REPORT_TASK}',queue='{POLL_REPORT_QUEUE}'"
                        ")"
                    ),
                ]
            )
        except PerformanceFailure as error:
            raise PerformanceFailure(
                "SCALE-03 official poll_report trigger failed"
            ) from error

    def worker_config(self) -> tuple[int, int]:
        return RESTORE_VENDOR_QPS, RESTORE_RESERVED_QPS


class QuietSshComposeRunner:
    """SSH 执行 sms-compose；失败只报聚合错误，不回显目标。"""

    def __init__(self, target: str, port: int) -> None:
        if not target or port < 1:
            raise PerformanceFailure("SCALE-03 remote drain target is incomplete")
        self._target = target
        self._port = port
        self._local = CommandRunner()

    def run(self, command: Sequence[str], *, cwd: Path | None = None) -> bytes:
        argv = [
            "ssh",
            "-p",
            str(self._port),
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "ConnectTimeout=20",
            self._target,
            "sudo",
            "/usr/bin/env",
            "SMS_SECRETS_MODE=development",
            "SMS_PLATFORM_ROOT=/opt/sms-platform",
            "/usr/local/sbin/sms-compose",
            *[str(item) for item in command],
        ]
        try:
            return self._local.run(argv, cwd=cwd)
        except PerformanceFailure as error:
            raise PerformanceFailure("SCALE-03 remote probe failed") from error


class LocalSmsComposeRunner:
    """在测试机本机通过 sms-compose exec 排空，不经 SSH。"""

    def __init__(self) -> None:
        self._local = CommandRunner()

    def run(self, command: Sequence[str], *, cwd: Path | None = None) -> bytes:
        argv = [
            "sudo",
            "/usr/bin/env",
            "SMS_SECRETS_MODE=development",
            "SMS_PLATFORM_ROOT=/opt/sms-platform",
            "/usr/local/sbin/sms-compose",
            *[str(item) for item in command],
        ]
        try:
            return self._local.run(argv, cwd=cwd)
        except PerformanceFailure as error:
            raise PerformanceFailure(
                "SCALE-03 local sms-compose probe failed"
            ) from error


def load_test_update_ssh(path: Path) -> tuple[str, int]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise PerformanceFailure("SCALE-03 test-update env is unavailable") from error
    target = ""
    port = 22
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if separator == "" or key not in {
            "SMS_TEST_UPDATE_TARGET",
            "SMS_TEST_UPDATE_PORT",
            # 历史键：真实联调已下线，仅为兼容既有本地文件而容忍。
            "SMS_VENDOR_LIVE_TEST_ORIGIN",
        }:
            raise PerformanceFailure("SCALE-03 test-update env has unexpected keys")
        if key == "SMS_TEST_UPDATE_TARGET":
            target = value
        elif key == "SMS_TEST_UPDATE_PORT":
            if not value.isdecimal():
                raise PerformanceFailure("SCALE-03 test-update port is invalid")
            port = int(value)
    if not target:
        raise PerformanceFailure("SCALE-03 test-update target is missing")
    return target, port


def _load_keys(path: Path) -> dict[str, str]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("performance key file is unavailable or invalid") from error
    if not isinstance(value, dict) or any(
        not isinstance(item, str) for item in value.values()
    ):
        raise ValueError("performance key file must be a string mapping")
    return {str(key): str(item) for key, item in value.items()}


class SqlRuntimeConfigClient:
    """在无 Web 管理员会话时，用 sms-compose psql 改回 5/2/500。"""

    def __init__(self, runner: Runner) -> None:
        self.runner = runner
        self.original: dict[str, str] = {}

    def _sql(self, statement: str) -> str:
        output = self.runner.run(
            [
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
                statement,
            ]
        )
        return output.decode("ascii", errors="strict")

    def snapshot(self) -> dict[str, str]:
        text = self._sql(
            "SELECT key||'='||value FROM sys_config WHERE key IN ("
            "'vendor_qps','reserved_realtime_qps','vendor_batch_size')"
        )
        values: dict[str, str] = {}
        for line in text.splitlines():
            key, separator, value = line.partition("=")
            if separator and key in RESTORE_KEYS:
                values[key] = value
        if set(values) != set(RESTORE_KEYS):
            raise PerformanceFailure("SCALE-00 sending config snapshot is incomplete")
        self.original = values
        return dict(values)

    def apply(self, updates: Mapping[str, str]) -> None:
        vendor_qps = int(
            updates.get("vendor_qps", self.original.get("vendor_qps", "5"))
        )
        batch_size = int(
            updates.get(
                "vendor_batch_size", self.original.get("vendor_batch_size", "500")
            )
        )
        refuse_simultaneous_maxima(vendor_qps=vendor_qps, vendor_batch_size=batch_size)
        for key, value in updates.items():
            if key not in RESTORE_KEYS or not value.isdigit():
                raise PerformanceFailure("SCALE-00 sql config update rejected")
            self._sql(
                "UPDATE sys_config SET value='"
                + value
                + "', updated_at=now() WHERE key='"
                + key
                + "'"
            )

    def restore(self) -> None:
        self.apply(
            {
                "vendor_qps": str(RESTORE_VENDOR_QPS),
                "reserved_realtime_qps": str(RESTORE_RESERVED_QPS),
                "vendor_batch_size": str(RESTORE_BATCH_SIZE),
            }
        )
