"""厂商量级压测 Phase B / C / D 爬坡与号码吞吐执行混入类。"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from perf_smoke import (  # noqa: E402
    LoadEvent,
    PerformanceFailure,
    Probe,
    percentile,
    percentile95,
)
from perf_vendor_scale_contracts import (  # noqa: E402
    ASSUMED_REPORT_POLL_S,
    GETREPORT_SAFE_PHONES,
    MOCK_REPORT_READY_S,
    PHASE_B_RESERVED_QPS,
    PHASE_B_VENDOR_QPS,
    PHASE_C_BATCH_SIZE,
    PHASE_C_RESERVED_QPS,
    PHASE_C_VENDOR_QPS,
    RampResult,
    RuntimeConfigClient,
    Scheduler,
    SqlRuntimeConfigClient,
    ThroughputResult,
    VendorScaleConfig,
    latency_detail,
    mock_send_phone_counts,
    refuse_simultaneous_maxima,
)


class _VendorScalePhasesMixin:
    """封装 Phase B 单号 QPS 爬坡、Phase C 大分片与 Phase D 波次吞吐压测。"""

    probe: Probe
    config_client: RuntimeConfigClient | SqlRuntimeConfigClient
    config: VendorScaleConfig
    scheduler: Scheduler
    clock: Callable[[], float]
    sleeper: Callable[[float], None]
    _d_phone_cursor: int
    phase_b_ramps_recorded: tuple[RampResult, ...]
    phase_d_stages_recorded: tuple[ThroughputResult, ...]

    def _phone(self, namespace: int, index: int) -> str:
        raise NotImplementedError

    def _phones(self, namespace: int, count: int) -> list[str]:
        raise NotImplementedError

    def _require_empty(self, *, timeout_s: int, failure: str) -> float:
        raise NotImplementedError

    def _reset_mock(self) -> None:
        raise NotImplementedError

    def _mock_state(self) -> Mapping[str, Any]:
        raise NotImplementedError

    def _send_notice(
        self,
        *,
        mobiles: Sequence[str],
        index: int,
        scheduled_at: str | None,
        phase: str,
    ) -> tuple[Mapping[str, Any], float]:
        raise NotImplementedError

    def _phase_b(self) -> tuple[RampResult, ...]:
        self.config_client.apply(
            {
                "vendor_qps": str(PHASE_B_VENDOR_QPS),
                "reserved_realtime_qps": str(PHASE_B_RESERVED_QPS),
            }
        )
        refuse_simultaneous_maxima(
            vendor_qps=PHASE_B_VENDOR_QPS,
            vendor_batch_size=int(
                self.config_client.original.get("vendor_batch_size", "500")
            ),
        )
        results: list[RampResult] = []
        previous_sends = 0
        for rate in self.config.phase_b_rates:
            if self.config.measure_phase_b:
                # Keep reports so later ramps can drain; send counts are deltas.
                previous_sends = len(mock_send_phone_counts(self._mock_state()))
            else:
                self._reset_mock()
                previous_sends = 0
            events = [
                LoadEvent(index, index / rate, "notice")
                for index in range(rate * self.config.phase_b_seconds)
            ]

            def send_one(event: LoadEvent, *, current_rate: int = rate) -> float:
                _data, elapsed = self._send_notice(
                    mobiles=[self._phone(20 + current_rate, event.index)],
                    index=10_000 + current_rate * 10_000 + event.index,
                    scheduled_at=None,
                    phase="b",
                )
                return elapsed

            started = self.clock()
            samples = self.scheduler(events, send_one)
            elapsed = max(self.clock() - started, 1e-6)
            p50 = percentile(samples, 0.50)
            p90 = percentile(samples, 0.90)
            p95 = percentile95(samples)
            p99 = percentile(samples, 0.99)
            maximum = max(samples)
            gate_applied = not self.config.measure_phase_b
            if gate_applied and p95 >= self.config.phase_b_p95_s:
                raise PerformanceFailure(
                    f"SCALE-01 single-number P95 {p95:.3f}s is not "
                    f"<{self.config.phase_b_p95_s:.3f}s; {latency_detail(samples)}"
                )
            total_sends = len(mock_send_phone_counts(self._mock_state()))
            mock_sends = total_sends - previous_sends
            if mock_sends < 0:
                raise PerformanceFailure("SCALE-02 mock Send count moved backwards")
            allowed = PHASE_B_VENDOR_QPS * (self.config.phase_b_seconds + 1)
            if mock_sends > allowed:
                raise PerformanceFailure(
                    "SCALE-02 mock Send exceeded the 200 QPS ceiling"
                )
            ramp = RampResult(
                target_rps=rate,
                accepted=len(samples),
                accept_p50_s=p50,
                accept_p90_s=p90,
                accept_p95_s=p95,
                accept_p99_s=p99,
                accept_max_s=maximum,
                mock_sends=mock_sends,
                mock_sends_per_s=mock_sends / elapsed,
                http_errors=0,
                p95_gate_applied=gate_applied,
            )
            results.append(ramp)
            self.phase_b_ramps_recorded = tuple(results)
            if self.config.measure_phase_b:
                print(
                    json.dumps(
                        {"event": "phase_b_ramp", **asdict(ramp)}, ensure_ascii=False
                    ),
                    flush=True,
                )
        return tuple(results)

    def _phase_c(self) -> tuple[int, int, int]:
        self.config_client.apply(
            {
                "vendor_qps": str(PHASE_C_VENDOR_QPS),
                "reserved_realtime_qps": str(PHASE_C_RESERVED_QPS),
                "vendor_batch_size": str(PHASE_C_BATCH_SIZE),
            }
        )
        self._reset_mock()
        for index in range(self.config.phase_c_batches):
            data, _elapsed = self._send_notice(
                mobiles=self._phones(40 + index, self.config.phase_c_phones),
                index=80_000 + index,
                scheduled_at=None,
                phase="c",
            )
            if data.get("status") not in {"queued", "sending"}:
                raise PerformanceFailure("SCALE-01 large-chunk request was not queued")
        deadline = self.clock() + self.config.drain_timeout_s
        counts: list[int] = []
        while self.clock() <= deadline:
            counts = mock_send_phone_counts(self._mock_state())
            if len(counts) >= self.config.phase_c_batches:
                break
            self.sleeper(1)
        if not counts:
            raise PerformanceFailure("SCALE-02 large-chunk mock Send was not observed")
        maximum = max(counts)
        if maximum > PHASE_C_BATCH_SIZE:
            raise PerformanceFailure("SCALE-02 vendor Send exceeded the 1000-number cap")
        return self.config.phase_c_batches, len(counts), maximum

    def _pending_reports(self) -> int:
        value = self._mock_state().get("pending_reports")
        if not isinstance(value, int) or value < 0:
            raise PerformanceFailure("SCALE-02 mock pending_reports is invalid")
        return value

    def _message_status_counts(self) -> tuple[int, int, int]:
        counts_fn = getattr(self.probe, "message_status_counts", None)
        if counts_fn is None:
            return (0, 0, 0)
        delivered, leftover, uncertain = counts_fn()
        if min(delivered, leftover, uncertain) < 0:
            raise PerformanceFailure("SCALE-03 status counts moved backwards")
        return int(delivered), int(leftover), int(uncertain)

    def _trigger_official_poll_report(self) -> None:
        trigger = getattr(self.probe, "trigger_poll_report", None)
        if trigger is None:
            raise PerformanceFailure("SCALE-03 official poll_report is unavailable")
        trigger()

    def _next_d_phones(self, count: int) -> list[str]:
        start = self._d_phone_cursor
        self._d_phone_cursor += count
        return [
            self._phone(80 + start // 100_000, start % 100_000 + index)
            for index in range(count)
        ]

    def _wait_wave_catchup(
        self,
        *,
        wave_phones: int,
        delivered_before: int,
        next_wave_phones: int,
    ) -> tuple[int, int]:
        started = self.clock()
        min_wait = MOCK_REPORT_READY_S + ASSUMED_REPORT_POLL_S
        deadline = started + self.config.drain_timeout_s
        peak = 0
        official_polls = 0
        last_poll_at = started - ASSUMED_REPORT_POLL_S
        iterations = 0
        max_iterations = max(1, int(self.config.drain_timeout_s) + 1)
        while iterations <= max_iterations and self.clock() <= deadline:
            pending = self._pending_reports()
            peak = max(peak, pending)
            delivered, leftover, _uncertain = self._message_status_counts()
            delivered_delta = max(0, delivered - delivered_before)
            elapsed = max(0.0, self.clock() - started)
            ready_for_next = (
                elapsed >= min_wait
                and pending + next_wave_phones <= GETREPORT_SAFE_PHONES
                and delivered_delta >= wave_phones
            )
            if ready_for_next:
                return peak, official_polls
            oversized = pending > GETREPORT_SAFE_PHONES
            stuck = leftover > 0 and pending == 0 and elapsed >= min_wait
            poll_due = self.clock() - last_poll_at >= ASSUMED_REPORT_POLL_S
            if (
                oversized or stuck or (elapsed >= min_wait and pending > 0)
            ) and poll_due:
                self._trigger_official_poll_report()
                official_polls += 1
                last_poll_at = self.clock()
            iterations += 1
            self.sleeper(1)
        return peak, official_polls

    def _run_throughput_stage(
        self,
        *,
        name: str,
        vendor_qps: int,
        reserved_qps: int,
        batch_size: int,
        batches: int,
        phones: int,
        batch_rps: float,
        send_index_base: int,
    ) -> ThroughputResult:
        refuse_simultaneous_maxima(
            vendor_qps=vendor_qps, vendor_batch_size=batch_size
        )
        self.config_client.apply(
            {
                "vendor_qps": str(vendor_qps),
                "reserved_realtime_qps": str(reserved_qps),
                "vendor_batch_size": str(batch_size),
            }
        )
        refuse_simultaneous_maxima(
            vendor_qps=vendor_qps, vendor_batch_size=batch_size
        )
        delivered_before, _leftover_before, uncertain_before = (
            self._message_status_counts()
        )
        previous_sends = len(mock_send_phone_counts(self._mock_state()))
        wave_batches = batches // 2
        samples: list[float] = []
        inject_started = self.clock()
        pending_peak = 0
        official_polls = 0
        for wave_index in range(2):
            events = [
                LoadEvent(index, index / batch_rps, "notice")
                for index in range(wave_batches)
            ]

            def send_batch(
                event: LoadEvent,
                *,
                current_wave: int = wave_index,
            ) -> float:
                data, elapsed = self._send_notice(
                    mobiles=self._next_d_phones(phones),
                    index=send_index_base + current_wave * wave_batches + event.index,
                    scheduled_at=None,
                    phase="d",
                )
                if data.get("status") not in {"queued", "sending"}:
                    raise PerformanceFailure(
                        "SCALE-01 throughput request was not queued"
                    )
                return elapsed

            samples.extend(self.scheduler(events, send_batch))
            next_wave_phones = (
                self.config.phase_d_wave_phones if wave_index == 0 else 0
            )
            wave_peak, wave_polls = self._wait_wave_catchup(
                wave_phones=self.config.phase_d_wave_phones,
                delivered_before=delivered_before
                + wave_index * self.config.phase_d_wave_phones,
                next_wave_phones=next_wave_phones,
            )
            pending_peak = max(pending_peak, wave_peak)
            official_polls += wave_polls
        inject_seconds = max(self.clock() - inject_started, 1e-6)
        send_counts = mock_send_phone_counts(self._mock_state())
        stage_counts = send_counts[previous_sends:]
        mock_sends = len(stage_counts)
        if mock_sends < 0:
            raise PerformanceFailure("SCALE-02 mock Send count moved backwards")
        phones_in_sends = sum(stage_counts)
        phones_min = min(stage_counts) if stage_counts else 0
        phones_max = max(stage_counts) if stage_counts else 0
        phones_avg = phones_in_sends / mock_sends if mock_sends else 0.0
        if phones_max > PHASE_C_BATCH_SIZE:
            raise PerformanceFailure("SCALE-02 vendor Send exceeded the 1000-number cap")
        drain_seconds = self._require_empty(
            timeout_s=self.config.drain_timeout_s,
            failure=f"SCALE-03 phase {name} queues did not drain",
        )
        delivered_after, leftover, uncertain_after = self._message_status_counts()
        if leftover > 0 and self._pending_reports() == 0:
            self._trigger_official_poll_report()
            official_polls += 1
            drain_seconds += self._require_empty(
                timeout_s=min(self.config.drain_timeout_s, 120),
                failure=f"SCALE-03 phase {name} leftover did not drain after poll",
            )
            delivered_after, leftover, uncertain_after = self._message_status_counts()
        delivered_increment = max(0, delivered_after - delivered_before)
        uncertain = max(0, uncertain_after - uncertain_before)
        if leftover > 0 and self._pending_reports() == 0:
            self._trigger_official_poll_report()
            official_polls += 1
            delivered_after, leftover, uncertain_after = self._message_status_counts()
            delivered_increment = max(0, delivered_after - delivered_before)
            uncertain = max(0, uncertain_after - uncertain_before)
        completed_window = max(inject_seconds + drain_seconds, 1e-6)
        result = ThroughputResult(
            name=name,
            vendor_qps=vendor_qps,
            reserved_realtime_qps=reserved_qps,
            vendor_batch_size=batch_size,
            phones_accepted=batches * phones,
            batches_accepted=len(samples),
            mock_sends=mock_sends,
            phones_per_send_min=phones_min,
            phones_per_send_avg=phones_avg,
            phones_per_send_max=phones_max,
            mock_phones_per_s=phones_in_sends / inject_seconds,
            inject_seconds=inject_seconds,
            drain_seconds=drain_seconds,
            delivered_increment=delivered_increment,
            sending_leftover=leftover,
            uncertain=uncertain,
            phones_completed_per_s=delivered_increment / completed_window,
            accept_p50_s=percentile(samples, 0.50),
            accept_p90_s=percentile(samples, 0.90),
            accept_p95_s=percentile95(samples),
            accept_p99_s=percentile(samples, 0.99),
            accept_max_s=max(samples),
            p95_gate_applied=False,
            pending_reports_peak=pending_peak,
            official_poll_waves=official_polls,
        )
        if self.config.measure_throughput or self.config.enabled("d"):
            print(
                json.dumps(
                    {"event": "phase_d_stage", **asdict(result)}, ensure_ascii=False
                ),
                flush=True,
            )
        if self.config.throughput_fail_closed:
            if uncertain > 0:
                raise PerformanceFailure(
                    f"SCALE-02 phase {name} introduced uncertain chunks"
                )
            if leftover > 0:
                raise PerformanceFailure(
                    f"SCALE-03 phase {name} leftover sending after drain"
                )
        snapshot = self.probe.snapshot()
        if snapshot.empty:
            self._reset_mock()
        return result

    def _phase_d(self) -> tuple[ThroughputResult, ...]:
        results: list[ThroughputResult] = []
        send_index_base = 200_000
        for (
            name,
            qps,
            reserved,
            batch_size,
            batches,
            phones,
            batch_rps,
        ) in self.config.phase_d_stages():
            stage = self._run_throughput_stage(
                name=name,
                vendor_qps=qps,
                reserved_qps=reserved,
                batch_size=batch_size,
                batches=batches,
                phones=phones,
                batch_rps=batch_rps,
                send_index_base=send_index_base,
            )
            results.append(stage)
            self.phase_d_stages_recorded = tuple(results)
            send_index_base += batches
        return tuple(results)
