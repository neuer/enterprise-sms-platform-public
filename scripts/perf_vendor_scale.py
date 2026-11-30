#!/usr/bin/env python3
"""共享测试机 Mock 量级压测：受理形状、厂商 QPS 与大分片分开打满。"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import perf_vendor_scale_contracts as _contracts  # noqa: E402
from admin_write_client import AdminWriteClient  # noqa: E402
from perf_smoke import (  # noqa: E402
    TAB_ID,
    CommandRunner,
    DrainProbe,
    DrainSnapshot,
    HttpClient,
    JsonHttpClient,
    LoadEvent,
    PerformanceFailure,
    Probe,
    Runner,
    _object,
    percentile,
    percentile95,
    run_open_loop,
)
from perf_vendor_scale_contracts import (  # noqa: E402
    ALLOWED_MOCK_HOSTS,
    ALLOWED_PHASES,
    ASSUMED_REPORT_POLL_S,
    DRAIN_TIMEOUT_S,
    GETREPORT_SAFE_PHONES,
    MOCK_REPORT_READY_S,
    NOTICE_CONTENT,
    PHASE_A_P95_LIMIT_SECONDS,
    PHASE_A_ROW_BUDGET,
    PHASE_B_P95_LIMIT_SECONDS,
    PHASE_B_RATES,
    PHASE_B_RESERVED_QPS,
    PHASE_B_ROW_BUDGET,
    PHASE_B_SECONDS,
    PHASE_C_BATCHES,
    PHASE_C_RESERVED_QPS,
    PHASE_C_ROW_BUDGET,
    PHASE_C_VENDOR_QPS,
    PHASE_D1_BATCH_RPS,
    PHASE_D1_BATCH_SIZE,
    PHASE_D1_BATCHES,
    PHASE_D1_PHONES,
    PHASE_D1_RESERVED_QPS,
    PHASE_D1_VENDOR_QPS,
    PHASE_D2_BATCH_RPS,
    PHASE_D2_BATCH_SIZE,
    PHASE_D2_BATCHES,
    PHASE_D2_PHONES,
    PHASE_D2_RESERVED_QPS,
    PHASE_D2_VENDOR_QPS,
    PHASE_D3_BATCH_RPS,
    PHASE_D3_BATCH_SIZE,
    PHASE_D3_BATCHES,
    PHASE_D3_PHONES,
    PHASE_D3_RESERVED_QPS,
    PHASE_D3_VENDOR_QPS,
    PHASE_D_ROW_BUDGET,
    PHASE_D_WAVE_PHONES,
    POLL_REPORT_QUEUE,
    POLL_REPORT_TASK,
    RESTORE_BATCH_SIZE,
    RESTORE_KEYS,
    RESTORE_RESERVED_QPS,
    RESTORE_VENDOR_QPS,
    LocalSmsComposeRunner,
    QuietSshComposeRunner,
    RampResult,
    RuntimeConfigClient,
    Scheduler,
    SmsComposeDrainProbe,
    SqlRuntimeConfigClient,
    ThroughputResult,
    VendorScaleConfig,
    VendorScaleResult,
    latency_detail,
    load_test_update_ssh,
    mock_send_phone_counts,
    parse_phases,
    refuse_simultaneous_maxima,
)
from perf_vendor_scale_phases import _VendorScalePhasesMixin  # noqa: E402
from runtime_credentials import read_secret_file  # noqa: E402

ROW_BUDGET_TOTAL = 200_000
PHASE_A_BATCHES = 8
PHASE_A_PHONES = 10_000
PHASE_B_VENDOR_QPS = 200
PHASE_C_PHONES = 1_000
PHASE_C_BATCH_SIZE = 1_000
NOTICE_APP = "app-oa"

__all__ = [
    "ALLOWED_MOCK_HOSTS",
    "ALLOWED_PHASES",
    "ASSUMED_REPORT_POLL_S",
    "DRAIN_TIMEOUT_S",
    "GETREPORT_SAFE_PHONES",
    "MOCK_REPORT_READY_S",
    "NOTICE_APP",
    "NOTICE_CONTENT",
    "PHASE_A_BATCHES",
    "PHASE_A_P95_LIMIT_SECONDS",
    "PHASE_A_PHONES",
    "PHASE_A_ROW_BUDGET",
    "PHASE_B_P95_LIMIT_SECONDS",
    "PHASE_B_RATES",
    "PHASE_B_RESERVED_QPS",
    "PHASE_B_ROW_BUDGET",
    "PHASE_B_SECONDS",
    "PHASE_B_VENDOR_QPS",
    "PHASE_C_BATCHES",
    "PHASE_C_BATCH_SIZE",
    "PHASE_C_PHONES",
    "PHASE_C_RESERVED_QPS",
    "PHASE_C_ROW_BUDGET",
    "PHASE_C_VENDOR_QPS",
    "PHASE_D1_BATCHES",
    "PHASE_D1_BATCH_RPS",
    "PHASE_D1_BATCH_SIZE",
    "PHASE_D1_PHONES",
    "PHASE_D1_RESERVED_QPS",
    "PHASE_D1_VENDOR_QPS",
    "PHASE_D2_BATCHES",
    "PHASE_D2_BATCH_RPS",
    "PHASE_D2_BATCH_SIZE",
    "PHASE_D2_PHONES",
    "PHASE_D2_RESERVED_QPS",
    "PHASE_D2_VENDOR_QPS",
    "PHASE_D3_BATCHES",
    "PHASE_D3_BATCH_RPS",
    "PHASE_D3_BATCH_SIZE",
    "PHASE_D3_PHONES",
    "PHASE_D3_RESERVED_QPS",
    "PHASE_D3_VENDOR_QPS",
    "PHASE_D_ROW_BUDGET",
    "PHASE_D_WAVE_PHONES",
    "POLL_REPORT_QUEUE",
    "POLL_REPORT_TASK",
    "RESTORE_BATCH_SIZE",
    "RESTORE_KEYS",
    "RESTORE_RESERVED_QPS",
    "RESTORE_VENDOR_QPS",
    "ROW_BUDGET_TOTAL",
    "CommandRunner",
    "DrainProbe",
    "DrainSnapshot",
    "HttpClient",
    "JsonHttpClient",
    "LoadEvent",
    "LocalSmsComposeRunner",
    "NoticeAppProvisioner",
    "PerformanceFailure",
    "Probe",
    "QuietSshComposeRunner",
    "RampResult",
    "Runner",
    "RuntimeConfigClient",
    "Scheduler",
    "SmsComposeDrainProbe",
    "SqlRuntimeConfigClient",
    "ThroughputResult",
    "VendorScaleConfig",
    "VendorScaleResult",
    "VendorScaleSuite",
    "latency_detail",
    "load_test_update_ssh",
    "main",
    "mock_send_phone_counts",
    "parse_phases",
    "percentile",
    "percentile95",
    "refuse_simultaneous_maxima",
    "run_open_loop",
    "validate_mock_base_url",
]

_load_keys = _contracts._load_keys


def validate_mock_base_url(url: str) -> str:
    """只允许本机或 Compose Mock 源，拒绝真实厂商 HTTPS origin。"""

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "http":
        raise PerformanceFailure("SCALE-00 mock base must be plain HTTP")
    if parsed.username is not None or parsed.password is not None:
        raise PerformanceFailure("SCALE-00 mock base must not include credentials")
    host = (parsed.hostname or "").casefold()
    if host not in ALLOWED_MOCK_HOSTS:
        raise PerformanceFailure(
            "SCALE-00 mock base host is not a local Mock endpoint"
        )
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise PerformanceFailure("SCALE-00 mock base must be an origin only")
    return url.rstrip("/")


class VendorScaleSuite(_VendorScalePhasesMixin):
    def __init__(
        self,
        api: HttpClient,
        mock: HttpClient,
        probe: Probe,
        keys: Mapping[str, str],
        config_client: RuntimeConfigClient | SqlRuntimeConfigClient,
        *,
        config: VendorScaleConfig | None = None,
        scheduler: Scheduler = run_open_loop,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        run_id: str | None = None,
    ) -> None:
        selected = config or VendorScaleConfig()
        selected.validate()
        if not keys.get(NOTICE_APP):
            raise ValueError("vendor-scale requires the notice API key")
        self.api = api
        self.mock = mock
        self.probe = probe
        self.keys = dict(keys)
        self.config_client = config_client
        self.config = selected
        self.scheduler = scheduler
        self.clock = clock
        self.sleeper = sleeper
        self.run_id = run_id or uuid4().hex[:8]
        self.phone_run_bucket = (
            int.from_bytes(hashlib.sha256(self.run_id.encode()).digest()[:2], "big")
            % 90
        )
        self._scheduled: list[str] = []
        self._rows = 0
        self._phase_a_rows = 0
        self._phase_b_rows = 0
        self._phase_c_rows = 0
        self._phase_d_rows = 0
        self._d_phone_cursor = 0
        self.phase_b_ramps_recorded: tuple[RampResult, ...] = ()
        self.phase_d_stages_recorded: tuple[ThroughputResult, ...] = ()

    def _charge(self, count: int, *, phase: str) -> None:
        if count < 1:
            raise PerformanceFailure("SCALE-00 send charged an empty recipient list")
        if self._rows + count > self.config.total_row_budget:
            raise PerformanceFailure("SCALE-00 row budget exhausted")
        budgets = {
            "a": (
                self._phase_a_rows,
                self.config.phase_a_batches * self.config.phase_a_phones,
            ),
            "b": (self._phase_b_rows, self.config.phase_b_row_budget),
            "c": (
                self._phase_c_rows,
                min(
                    self.config.phase_c_row_budget,
                    self.config.phase_c_batches * self.config.phase_c_phones,
                ),
            ),
            "d": (
                self._phase_d_rows,
                min(
                    self.config.phase_d_row_budget,
                    self.config.planned_phase_d_phones(),
                ),
            ),
        }
        used, limit = budgets[phase]
        if used + count > limit:
            raise PerformanceFailure(f"SCALE-00 phase {phase} row budget exhausted")
        self._rows += count
        if phase == "a":
            self._phase_a_rows += count
        elif phase == "b":
            self._phase_b_rows += count
        elif phase == "c":
            self._phase_c_rows += count
        else:
            self._phase_d_rows += count

    def _phone(self, namespace: int, index: int) -> str:
        tail = (
            self.phone_run_bucket * 1_000_000 + namespace * 100_000 + index
        ) % 100_000_000
        return f"188{tail:08d}"

    def _phones(self, namespace: int, count: int) -> list[str]:
        return [self._phone(namespace, index) for index in range(count)]

    def _require_empty(self, *, timeout_s: int, failure: str) -> float:
        started = self.clock()
        deadline = started + timeout_s
        while self.clock() <= deadline:
            if self.probe.snapshot().empty:
                return max(0.0, self.clock() - started)
            self.sleeper(1)
        raise PerformanceFailure(f"{failure} within {timeout_s}s")

    def _reset_mock(self) -> None:
        response = self.mock.request("POST", "/_mock/state", payload={"reset": True})
        if response.status != 200:
            raise PerformanceFailure("SCALE-00 mock reset failed")

    def _mock_state(self) -> Mapping[str, Any]:
        response = self.mock.request("GET", "/_mock/state")
        if response.status != 200:
            raise PerformanceFailure("SCALE-02 mock state unavailable")
        return _object(response.data, "SCALE-02")

    def _send_notice(
        self,
        *,
        mobiles: Sequence[str],
        index: int,
        scheduled_at: str | None,
        phase: str,
    ) -> tuple[Mapping[str, Any], float]:
        payload: dict[str, object] = {
            "category": "notice",
            "mobiles": list(mobiles),
            "content": NOTICE_CONTENT,
            "biz_id": f"vs{self.run_id}{index:06d}"[:32],
        }
        if scheduled_at is not None:
            payload["scheduled_at"] = scheduled_at
        started = self.clock()
        response = self.api.request(
            "POST",
            "/api/v1/messages/send",
            payload=payload,
            headers={"X-Api-Key": self.keys[NOTICE_APP]},
        )
        elapsed = self.clock() - started
        if response.status != 200:
            raise PerformanceFailure(
                f"SCALE-01 API acceptance returned HTTP {response.status}"
            )
        self._charge(len(mobiles), phase=phase)
        return _object(response.data, "SCALE-01"), elapsed

    def _phase_a(self) -> tuple[int, float]:
        scheduled_at = (datetime.now(UTC) + timedelta(days=2)).isoformat()
        samples: list[float] = []
        for index in range(self.config.phase_a_batches):
            data, elapsed = self._send_notice(
                mobiles=self._phones(1 + index, self.config.phase_a_phones),
                index=index,
                scheduled_at=scheduled_at,
                phase="a",
            )
            if data.get("status") != "scheduled":
                raise PerformanceFailure("SCALE-01 future request was not scheduled")
            batch_no = data.get("batch_no")
            if not isinstance(batch_no, str) or not batch_no:
                raise PerformanceFailure("SCALE-01 scheduled response omitted batch_no")
            self._scheduled.append(batch_no)
            samples.append(elapsed)
        p95 = percentile95(samples)
        if p95 >= self.config.phase_a_p95_s:
            raise PerformanceFailure(
                f"SCALE-01 10k-batch P95 {p95:.3f}s is not "
                f"<{self.config.phase_a_p95_s:.3f}s; {latency_detail(samples)}"
            )
        return len(samples), p95

    def _cancel_scheduled(self) -> int:
        failed = 0
        cancelled = 0
        for batch_no in tuple(self._scheduled):
            response = self.api.request(
                "POST",
                "/api/v1/messages/batches/"
                + urllib.parse.quote(batch_no, safe="")
                + "/cancel",
                headers={"X-Api-Key": self.keys[NOTICE_APP]},
            )
            if response.status == 200:
                cancelled += 1
            else:
                failed += 1
        if failed:
            raise PerformanceFailure(
                f"SCALE-04 scheduled cleanup failed: failed={failed} total={len(self._scheduled)}"
            )
        if cancelled != len(self._scheduled):
            raise PerformanceFailure(
                "SCALE-04 cancelled count does not match scheduled accepts"
            )
        self._scheduled.clear()
        return cancelled

    def run(self) -> VendorScaleResult:
        phase_error: Exception | None = None
        measurements: (
            tuple[
                int,
                float,
                tuple[RampResult, ...],
                int,
                int,
                int,
                float,
                tuple[ThroughputResult, ...],
            ]
            | None
        ) = None
        cancelled = 0
        cleanup_error: PerformanceFailure | None = None
        try:
            self.config_client.snapshot()
            self._require_empty(
                timeout_s=min(self.config.drain_timeout_s, 120),
                failure="SCALE-00 previous workload did not drain",
            )
            self._reset_mock()
            accepted_a, p95_a = (0, 0.0)
            if self.config.enabled("a"):
                accepted_a, p95_a = self._phase_a()
                cancelled = self._cancel_scheduled()
            ramps: tuple[RampResult, ...] = ()
            if self.config.enabled("b"):
                ramps = self._phase_b()
            phase_c_requests, mock_sends, max_phones = (0, 0, 0)
            if self.config.enabled("c"):
                phase_c_requests, mock_sends, max_phones = self._phase_c()
            phase_d_stages: tuple[ThroughputResult, ...] = ()
            if self.config.enabled("d"):
                phase_d_stages = self._phase_d()
            drain_seconds = self._require_empty(
                timeout_s=self.config.drain_timeout_s,
                failure="SCALE-03 queues did not drain",
            )
            measurements = (
                accepted_a,
                p95_a,
                ramps,
                phase_c_requests,
                mock_sends,
                max_phones,
                drain_seconds,
                phase_d_stages,
            )
        except Exception as error:
            phase_error = error
        try:
            if self._scheduled:
                cancelled = self._cancel_scheduled()
        except PerformanceFailure as error:
            cleanup_error = error
        restore_error: PerformanceFailure | None = None
        try:
            self.config_client.restore()
        except PerformanceFailure as error:
            restore_error = error
        leftover_error: PerformanceFailure | None = None
        leftover_empty = False
        try:
            self._require_empty(
                timeout_s=self.config.drain_timeout_s,
                failure="SCALE-03 leftover queues did not drain",
            )
            leftover_empty = True
        except PerformanceFailure as error:
            leftover_error = error
        if leftover_empty:
            try:
                self._reset_mock()
            except PerformanceFailure as error:
                restore_error = restore_error or error
        elif leftover_error is None:
            leftover_error = PerformanceFailure(
                "SCALE-03 leftover queues did not drain; mock reset skipped"
            )
        if phase_error is not None:
            extras = [
                item
                for item in (cleanup_error, leftover_error, restore_error)
                if item is not None
            ]
            if extras:
                summary = (
                    str(phase_error)
                    if isinstance(phase_error, PerformanceFailure)
                    else f"vendor-scale phase failed: {type(phase_error).__name__}"
                )
                raise PerformanceFailure(
                    summary + "; " + "; ".join(str(item) for item in extras)
                ) from None
            raise phase_error
        if cleanup_error is not None:
            raise cleanup_error
        if leftover_error is not None:
            raise leftover_error
        if restore_error is not None:
            raise restore_error
        if measurements is None:
            raise PerformanceFailure("vendor-scale measurements are unavailable")
        return VendorScaleResult(
            rows_accepted=self._rows,
            phase_a_requests=measurements[0],
            phase_a_p95_s=measurements[1],
            cancelled_scheduled_batches=cancelled,
            phase_b_ramps=measurements[2],
            phase_c_requests=measurements[3],
            phase_c_mock_sends=measurements[4],
            phase_c_max_phones_per_send=measurements[5],
            drain_seconds=measurements[6],
            restored_vendor_qps=RESTORE_VENDOR_QPS,
            restored_reserved_qps=RESTORE_RESERVED_QPS,
            restored_batch_size=RESTORE_BATCH_SIZE,
            phase_d_stages=measurements[7],
            measure_throughput=self.config.measure_throughput
            or self.config.enabled("d"),
        )


class NoticeAppProvisioner:
    """创建高配额 notice 应用，结束后停用；不把 Key 写入报告。"""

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
        self.app_id: int | None = None

    def create(self, *, sign_name: str) -> dict[str, str]:
        if not sign_name:
            raise PerformanceFailure("SCALE-00 notice app requires an approved sign")
        response = self.admin.create_app(
            {
                "name": f"scale-mock-{uuid4().hex[:8]}",
                "dept": "平台技术部",
                "allowed_categories": ["notice"],
                "default_sign": sign_name,
                "daily_quota": 0,
                "rate_limit_per_min": 60_000,
                "blacklist_check": False,
            }
        )
        if response.status != 200:
            raise PerformanceFailure(
                f"SCALE-00 notice app create returned HTTP {response.status}"
            )
        data = _object(response.data, "SCALE-00")
        app_id = data.get("id")
        api_key = data.get("api_key")
        if not isinstance(app_id, int) or not isinstance(api_key, str) or not api_key:
            raise PerformanceFailure("SCALE-00 notice app create omitted credentials")
        self.app_id = app_id
        return {NOTICE_APP: api_key}

    def disable(self) -> None:
        if self.app_id is None:
            return
        response = self.admin.disable_app(self.app_id)
        if response.status != 204:
            raise PerformanceFailure(
                f"SCALE-00 notice app disable returned HTTP {response.status}"
            )


def _login_admin(
    api: HttpClient,
    password: str,
    *,
    username: str = "admin01",
    provider_code: str = "ad",
) -> str:
    response = api.request(
        "POST",
        "/api/v1/web/auth/login",
        payload={
            "provider_code": provider_code,
            "username": username,
            "password": password,
            "tab_id": TAB_ID,
        },
    )
    if response.status != 200:
        raise PerformanceFailure(
            f"SCALE-00 admin login returned HTTP {response.status}"
        )
    token = _object(response.data, "SCALE-00").get("token")
    if not isinstance(token, str) or not token:
        raise PerformanceFailure("SCALE-00 admin login omitted token")
    return token


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://localhost:8000")
    parser.add_argument("--mock-base", default="http://127.0.0.1:9028")
    parser.add_argument("--keys", type=Path)
    parser.add_argument("--provision-notice-app", action="store_true")
    parser.add_argument("--sign-name", default="")
    parser.add_argument("--admin-username", default="admin01")
    parser.add_argument("--admin-provider", default="ad")
    parser.add_argument("--config-via", choices=("http", "sql"), default="http")
    parser.add_argument(
        "--admin-password-file",
        type=Path,
        default=root / "deploy/secrets/ldap_bind_password",
    )
    parser.add_argument(
        "--compose-file", type=Path, default=root / "deploy/docker-compose.yml"
    )
    parser.add_argument(
        "--drain-via",
        choices=("compose", "ssh", "sms-compose"),
        default="compose",
    )
    parser.add_argument(
        "--test-update-env",
        type=Path,
        default=root / ".env.test-update",
    )
    parser.add_argument("--drain-timeout", type=int, default=DRAIN_TIMEOUT_S)
    parser.add_argument("--phases", default="a,b,c")
    parser.add_argument(
        "--phase-b-p95-s",
        type=float,
        default=PHASE_B_P95_LIMIT_SECONDS,
        help="Phase B accept P95 fail-close threshold in seconds (default 2.0)",
    )
    parser.add_argument(
        "--measure-phase-b",
        action="store_true",
        help="Record Phase B latency and mock Send/s without fail-closing on P95",
    )
    parser.add_argument(
        "--measure-throughput",
        action="store_true",
        help="Record Phase D number-throughput metrics without a 2s single-number P95 gate",
    )
    parser.add_argument(
        "--throughput-fail-closed",
        action="store_true",
        help="Fail Phase D when uncertain>0 or leftover sending remains after drain",
    )
    parser.add_argument(
        "--skip-d3",
        action="store_true",
        help="Run D1+D2 only (40k). Default includes D3 (60k).",
    )
    args = parser.parse_args()
    try:
        mock_base = validate_mock_base_url(args.mock_base)
    except PerformanceFailure as error:
        print(json.dumps({"status": "failed", "error": str(error)}, ensure_ascii=False))
        return 1
    api_client = JsonHttpClient(args.base, timeout_s=300)
    mock_client = JsonHttpClient(mock_base, timeout_s=30)
    suite: VendorScaleSuite | None = None
    try:
        if args.drain_via == "ssh":
            target, port = load_test_update_ssh(args.test_update_env)
            probe: Probe = SmsComposeDrainProbe(QuietSshComposeRunner(target, port))
        elif args.drain_via == "sms-compose":
            probe = SmsComposeDrainProbe(LocalSmsComposeRunner())
        else:
            probe = DrainProbe(
                CommandRunner(),
                compose_file=args.compose_file,
                repository_root=root,
            )
        provisioner: NoticeAppProvisioner | None = None
        if args.config_via == "sql":
            if args.provision_notice_app:
                raise ValueError("sql config mode cannot provision a web admin app")
            if args.keys is None:
                raise ValueError("sql config mode requires --keys")
            keys = _load_keys(args.keys)
            config_client: RuntimeConfigClient | SqlRuntimeConfigClient
            if args.drain_via == "ssh":
                target, port = load_test_update_ssh(args.test_update_env)
                config_client = SqlRuntimeConfigClient(
                    QuietSshComposeRunner(target, port)
                )
            elif args.drain_via == "sms-compose":
                config_client = SqlRuntimeConfigClient(LocalSmsComposeRunner())
            else:
                raise ValueError(
                    "sql config mode requires --drain-via ssh or sms-compose"
                )
        else:
            admin_password = read_secret_file(
                args.admin_password_file, label="admin password"
            )
            token = _login_admin(
                api_client,
                admin_password,
                username=args.admin_username,
                provider_code=args.admin_provider,
            )
            if args.provision_notice_app:
                if args.keys is not None:
                    raise ValueError(
                        "provision-notice-app cannot be combined with --keys"
                    )
                provisioner = NoticeAppProvisioner(api_client, token, admin_password)
                keys = provisioner.create(sign_name=args.sign_name)
            elif args.keys is not None:
                keys = _load_keys(args.keys)
            else:
                raise ValueError(
                    "vendor-scale requires --keys or --provision-notice-app"
                )
            config_client = RuntimeConfigClient(api_client, token, admin_password)
        try:
            suite = VendorScaleSuite(
                api_client,
                mock_client,
                probe,
                keys,
                config_client,
                config=VendorScaleConfig(
                    drain_timeout_s=args.drain_timeout,
                    phases=parse_phases(args.phases),
                    phase_b_p95_s=args.phase_b_p95_s,
                    measure_phase_b=args.measure_phase_b,
                    measure_throughput=args.measure_throughput
                    or "d" in parse_phases(args.phases),
                    throughput_fail_closed=args.throughput_fail_closed,
                    phase_d_include_d3=not args.skip_d3,
                ),
            )
            result = suite.run()
        finally:
            if provisioner is not None:
                provisioner.disable()
    except (OSError, UnicodeError, ValueError, PerformanceFailure) as error:
        payload: dict[str, object] = {"status": "failed", "error": str(error)}
        recorded = (
            getattr(suite, "phase_b_ramps_recorded", ()) if suite is not None else ()
        )
        if recorded:
            payload["phase_b_ramps"] = [asdict(item) for item in recorded]
        recorded_d = (
            getattr(suite, "phase_d_stages_recorded", ()) if suite is not None else ()
        )
        if recorded_d:
            payload["phase_d_stages"] = [asdict(item) for item in recorded_d]
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 1
    finally:
        api_client.close()
        mock_client.close()
    payload = asdict(result)
    print(
        json.dumps({"status": "success", **payload}, ensure_ascii=False, sort_keys=True)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
