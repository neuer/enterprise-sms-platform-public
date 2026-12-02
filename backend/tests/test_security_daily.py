from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from app.core.auth.accounts import SecurityPrincipal
from app.core.auth.admin_authorization import AdminAuthorization, require_admin_intent
from app.services.admin_step_up import admin_intent
from app.services.security_daily import (
    FileSecurityDailyControl,
    SecurityDailyAutoDeliveryConfiguration,
    SecurityDailyConfiguration,
    SecurityDailyConfigurationSuperseded,
    SecurityDailyConfigurationUpdate,
    SecurityDailyControlError,
    SecurityDailyControlResult,
    SecurityDailyDeliveryRequest,
    SecurityDailyOverview,
    SecurityDailyPage,
    SecurityDailyQuery,
    SecurityDailyReportRecord,
    SecurityDailyService,
    SecurityDailyStateConflict,
    SecurityDailyUnavailable,
    SecurityDailyValidationError,
    _count_delta_suffix,
    _enrich_day_over_day,
    _finalize_security_daily_payload,
    _problem_payload,
    _timeline,
    resolve_configuration_state,
    validate_security_daily_payload,
)
from app.services.security_daily.contract import security_daily_write_parameters

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT / "deploy" / "templates" / "security_daily_report.sample.json"
SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")


def payload() -> dict[str, object]:
    return json.loads(SAMPLE.read_text(encoding="utf-8"))


@pytest.mark.parametrize("status", ["normal", "attention", "high"])
def test_security_daily_payload_accepts_all_supported_statuses(status: str) -> None:
    value = payload()
    value["status"] = status

    result = validate_security_daily_payload(value)

    assert result["status"] == status
    assert len(result["metrics"]) == 5


def test_security_daily_payload_rejects_unknown_fields_and_sensitive_text() -> None:
    unknown = payload()
    unknown["unexpected"] = "must fail"
    with pytest.raises(SecurityDailyValidationError):
        validate_security_daily_payload(unknown)

    sensitive = payload()
    sensitive["summary"] = "phone=13800138000"
    with pytest.raises(SecurityDailyValidationError):
        validate_security_daily_payload(sensitive)

    credential = payload()
    credential["summary"] = "Authorization: Bearer re_secret_value"
    with pytest.raises(SecurityDailyValidationError):
        validate_security_daily_payload(credential)

    raw_body = payload()
    raw_body["metrics"][0]["content"] = "短信正文不得进入日报"
    with pytest.raises(SecurityDailyValidationError):
        validate_security_daily_payload(raw_body)


@pytest.mark.asyncio
async def test_file_control_writes_only_redacted_request_and_reads_result(tmp_path: Path) -> None:
    control_dir = tmp_path / "control"
    control_dir.mkdir(mode=0o700)
    config_dir = tmp_path / "config"
    request = SecurityDailyDeliveryRequest(
        request_id=uuid4(),
        report_date=date(2026, 7, 15),
        action="send",
        state="pending",
        requested_at=datetime(2026, 7, 16, 8, tzinfo=SHANGHAI),
        idempotent=False,
        recipient_set_digest="a" * 64,
    )
    control = FileSecurityDailyControl(control_dir, config_dir)

    await control.sync_configuration(
        SecurityDailyConfiguration(
            enabled=True,
            api_key="re_test_value",
            recipients=("security-owner@example.com",),
        )
    )
    config_path = config_dir / "resend.json"
    assert json.loads(config_path.read_text(encoding="utf-8")) == {
        "api_key": "re_test_value",
        "recipients": ["security-owner@example.com"],
        "config_version": 1,
    }

    await control.submit(request, payload())
    request_path = control_dir / "requests" / f"{request.request_id}.json"
    encoded = request_path.read_text(encoding="utf-8")
    assert "resend" not in encoded.casefold()
    assert "security-owner@example.com" not in encoded
    assert "13800138000" not in encoded
    assert json.loads(encoded)["request_id"] == str(request.request_id)
    assert json.loads(encoded)["config_version"] == 1
    assert json.loads(encoded)["recipient_set_digest"] == "a" * 64
    assert json.loads(encoded)["delivery_generation"] == 1

    result_path = control_dir / "results" / f"{request.request_id}.json"
    result_path.write_text(
        json.dumps(
            {
                "request_id": str(request.request_id),
                "report_date": "2026-07-15",
                "state": "sent",
                "completed_at": "2026-07-16T08:02:00+08:00",
            }
        ),
        encoding="utf-8",
    )
    result = await control.result(request.request_id)
    assert result is not None
    assert result.state == "sent"


class FakeRepository:
    def __init__(self, record: SecurityDailyReportRecord) -> None:
        self.record = record
        self.failed: list[tuple[UUID, str]] = []
        self.unknowns: list[tuple[UUID, str]] = []
        self.publish_states: list[str] = []
        self.applied_results: list[SecurityDailyControlResult] = []
        self.pending_requests: list[tuple[UUID, date]] = []
        self.requests: list[SecurityDailyDeliveryRequest] = []
        self.existing_request: SecurityDailyDeliveryRequest | None = None
        self.delivery_by_id: dict[UUID, SecurityDailyDeliveryRequest] = {}
        self.delivery_failed: list[tuple[int, str]] = []
        self.ingested: list[dict[str, object]] = []
        self.config = SecurityDailyConfiguration(
            enabled=True,
            api_key="re_test_value",
            recipients=("security-owner@example.com",),
        )
        self.auto_delivery_config = SecurityDailyAutoDeliveryConfiguration(
            enabled=True,
            resend_configured=True,
            recipient_count=1,
            publish_state="file_committed",
            recipient_set_digest="a" * 64,
        )

    async def ingest_payload(
        self,
        payload: dict[str, object],
        *,
        recipient_count: int,
        force: bool = False,
        generation_source: str = "auto",
    ) -> bool:
        self.ingested.append(
            {
                "payload": payload,
                "recipient_count": recipient_count,
                "force": force,
                "generation_source": generation_source,
            }
        )
        self.record = replace(
            self.record,
            generation_status="ready",
            generation_source=generation_source,  # type: ignore[arg-type]
            delivery_status="not_sent",
            payload=dict(payload),
            generated_at=datetime.now(SHANGHAI),
            last_error=None,
            last_error_at=None,
        )
        return True

    async def mark_unavailable(
        self,
        report_date: date,
        *,
        period_start: object,
        period_end: object,
        reason: str,
        generation_source: str = "auto",
    ) -> bool:
        del report_date, period_start, period_end
        self.record = replace(
            self.record,
            generation_status="unavailable",
            generation_source=generation_source,  # type: ignore[arg-type]
            delivery_status="not_sent",
            payload=None,
            last_error=reason,
            last_error_at=datetime.now(SHANGHAI),
        )
        return True

    async def audit_evidence(self, period_start: object, period_end: object) -> None:
        return None

    async def configuration(self) -> SecurityDailyConfiguration:
        return self.config

    async def auto_delivery_configuration(
        self,
    ) -> SecurityDailyAutoDeliveryConfiguration:
        return self.auto_delivery_config

    async def update_configuration(
        self,
        update: SecurityDailyConfigurationUpdate,
        *,
        principal: SecurityPrincipal,
        ip: str,
        authorization: AdminAuthorization,
        expected_config_version: int,
    ) -> SecurityDailyConfiguration:
        del principal, ip
        require_admin_intent(
            authorization,
            operation="security_daily_config_update",
            target="default",
            parameters=security_daily_write_parameters(update, expected_config_version),
        )
        assert expected_config_version == self.config.config_version
        api_key = self.config.api_key if update.api_key is None else update.api_key
        self.config = SecurityDailyConfiguration(
            update.enabled,
            api_key,
            tuple(update.recipients),
            self.config.config_version + 1,
        )
        self.publish_states.append("file_pending")
        self.auto_delivery_config = replace(
            self.auto_delivery_config,
            enabled=update.enabled,
            resend_configured=bool(api_key),
            recipient_count=len(update.recipients),
            config_version=self.config.config_version,
            publish_state="file_pending",
        )
        return self.config

    async def overview(self, *, now: datetime) -> SecurityDailyOverview:
        return SecurityDailyOverview(
            enabled=True,
            configuration_state="ready",
            schedule_time="08:00",
            timezone="Asia/Shanghai",
            period_description="汇总前一自然日（北京时间）",
            last_generated_at=self.record.generated_at,
            last_delivered_at=None,
            next_scheduled_at=now,
            latest_failure=None,
            delivery_status=self.record.delivery_status,
            recipient_count=1,
            resend_configured=True,
            sender_domain="reports.neuer.cn",
            sender_address="security-daily@reports.neuer.cn",
            beat_restart_required=True,
        )

    async def list_reports(self, query: SecurityDailyQuery) -> SecurityDailyPage:
        return SecurityDailyPage((self.record,), 1, query.page, query.page_size)

    async def get_report(self, report_id: int) -> SecurityDailyReportRecord | None:
        return self.record if report_id == self.record.id else None

    async def get_latest_report(
        self,
        report_date: date,
        *,
        generation_source: str | None = None,
    ) -> SecurityDailyReportRecord | None:
        if report_date != self.record.report_date:
            return None
        if generation_source is not None and self.record.generation_source != generation_source:
            return None
        return self.record

    async def exists_sent_delivery(self, report_date: date) -> bool:
        return report_date == self.record.report_date and self.record.delivery_status == "sent"

    async def latest_delivery_request(self, report_id: int) -> SecurityDailyDeliveryRequest | None:
        if report_id != self.record.id:
            return None
        return self.existing_request

    async def get_delivery_request(self, request_id: UUID) -> SecurityDailyDeliveryRequest | None:
        return self.delivery_by_id.get(request_id)

    async def request_delivery(
        self,
        record: SecurityDailyReportRecord,
        action: str,
        *,
        principal: SecurityPrincipal | None = None,
        ip: str | None = None,
        system: bool = False,
        control_evidence: str = "missing",
        recipient_set_digest: str = "",
        expected_config_version: int | None = None,
    ) -> SecurityDailyDeliveryRequest:
        del control_evidence, recipient_set_digest
        if self.existing_request is not None:
            return self.existing_request
        request = SecurityDailyDeliveryRequest(
            request_id=uuid4(),
            report_date=record.report_date,
            action=action,  # type: ignore[arg-type]
            state="pending",
            requested_at=datetime.now(SHANGHAI),
            idempotent=False,
        )
        self.requests.append(request)
        now = datetime.now(SHANGHAI)
        self.record = replace(self.record, delivery_status="pending", updated_at=now)
        self.existing_request = replace(request, idempotent=True)
        return request

    async def pending_delivery_requests(self) -> tuple[tuple[UUID, date], ...]:
        return tuple(self.pending_requests)

    async def apply_control_result(self, result: SecurityDailyControlResult) -> None:
        self.applied_results.append(result)
        if result.state == "sent":
            self.record = replace(self.record, delivery_status="sent", last_error=None)

    async def mark_request_failed(self, request_id: UUID, message: str) -> None:
        self.failed.append((request_id, message))

    async def mark_request_unknown(self, request_id: UUID, message: str) -> None:
        self.unknowns.append((request_id, message))

    async def mark_configuration_publish_state(
        self,
        *,
        config_version: int,
        publish_state: str,
        operation_id: str | None = None,
        actor: str = "security-daily-config",
    ) -> None:
        del operation_id, actor
        self.publish_states.append(publish_state)
        self.auto_delivery_config = replace(
            self.auto_delivery_config,
            config_version=config_version,
            publish_state=publish_state,
        )

    async def mark_delivery_failed(self, report_id: int, message: str) -> bool:
        self.delivery_failed.append((report_id, message))
        return True


class FakeControl:
    def __init__(self) -> None:
        self.submitted: list[tuple[SecurityDailyDeliveryRequest, dict[str, object]]] = []
        self.synced: list[SecurityDailyConfiguration] = []

    async def sync_configuration(self, configuration: SecurityDailyConfiguration) -> None:
        self.synced.append(configuration)

    async def submit(
        self, request: SecurityDailyDeliveryRequest, report: dict[str, object]
    ) -> None:
        self.submitted.append((request, report))

    async def result(self, request_id: UUID) -> SecurityDailyControlResult | None:
        return None

    async def inspect_delivery(self, request_id: UUID) -> str:
        del request_id
        return "missing"

    async def published_config_version(self) -> int | None:
        return self.synced[-1].config_version if self.synced else 1


def record() -> SecurityDailyReportRecord:
    return SecurityDailyReportRecord(
        id=1,
        report_date=date(2026, 7, 15),
        period_start=datetime(2026, 7, 15, 0, tzinfo=SHANGHAI),
        period_end=datetime(2026, 7, 15, 23, 59, 59, tzinfo=SHANGHAI),
        status="attention",
        generation_source="auto",
        generation_status="ready",
        delivery_status="not_sent",
        generated_at=datetime(2026, 7, 16, 8, tzinfo=SHANGHAI),
        delivered_at=None,
        recipient_count=1,
        retry_count=0,
        last_error=None,
        last_error_at=None,
        updated_at=datetime(2026, 7, 16, 8, tzinfo=SHANGHAI),
        payload=payload(),
    )


def test_unavailable_report_timeline_does_not_claim_delivery_failed() -> None:
    unavailable = replace(
        record(),
        generation_status="unavailable",
        last_error="安全日报证据源不可用",
        last_error_at=datetime(2026, 7, 16, 8, 1, tzinfo=SHANGHAI),
        payload=None,
    )

    events = _timeline(unavailable)

    assert events[-1]["type"] == "evidence_unavailable"
    assert events[-1]["label"] == "证据不可用"


@pytest.mark.asyncio
async def test_service_submits_redacted_report_without_mail_credentials() -> None:
    repository = FakeRepository(record())
    control = FakeControl()
    service = SecurityDailyService(repository, control)
    principal = SecurityPrincipal(1, 2, "admin", "security", "admin")

    request = await service.request_delivery(
        1,
        "send",
        principal=principal,
        ip="127.0.0.1",
    )

    assert request.state == "pending"
    assert len(control.submitted) == 1
    assert control.synced[0].api_key == "re_test_value"
    encoded = json.dumps(control.submitted[0][1], ensure_ascii=False)
    assert "secret" not in encoded.casefold()
    assert "recipient" not in encoded.casefold()


@pytest.mark.asyncio
async def test_service_resubmits_same_pending_request_when_control_file_was_lost() -> None:
    repository = FakeRepository(record())
    repository.existing_request = SecurityDailyDeliveryRequest(
        request_id=uuid4(),
        report_date=date(2026, 7, 15),
        action="send",
        state="pending",
        requested_at=datetime(2026, 7, 16, 8, tzinfo=SHANGHAI),
        idempotent=True,
    )
    control = FakeControl()
    service = SecurityDailyService(repository, control)

    request = await service.request_delivery(
        1,
        "send",
        principal=SecurityPrincipal(1, 2, "admin", "security", "admin"),
        ip="127.0.0.1",
    )

    assert request is repository.existing_request
    assert control.synced == [repository.config]
    assert control.submitted == [(request, repository.record.payload)]


@pytest.mark.asyncio
async def test_service_does_not_resubmit_completed_idempotent_request() -> None:
    repository = FakeRepository(replace(record(), delivery_status="sent"))
    repository.existing_request = SecurityDailyDeliveryRequest(
        request_id=uuid4(),
        report_date=date(2026, 7, 15),
        action="send",
        state="sent",
        requested_at=datetime(2026, 7, 16, 8, tzinfo=SHANGHAI),
        idempotent=True,
    )
    control = FakeControl()
    service = SecurityDailyService(repository, control)

    request = await service.request_delivery(
        1,
        "send",
        principal=SecurityPrincipal(1, 2, "admin", "security", "admin"),
        ip="127.0.0.1",
    )

    assert request is repository.existing_request
    assert control.synced == []
    assert control.submitted == []


@pytest.mark.parametrize(
    ("enabled", "resend_configured", "recipient_count", "expected"),
    [
        (False, False, 0, "disabled"),
        (True, False, 0, "dispatcher_missing"),
        (True, True, 0, "recipients_empty"),
        (True, True, 1, "ready"),
    ],
)
def test_configuration_state_explains_current_security_daily_readiness(
    enabled: bool,
    resend_configured: bool,
    recipient_count: int,
    expected: str,
) -> None:
    assert (
        resolve_configuration_state(
            enabled=enabled,
            resend_configured=resend_configured,
            recipient_count=recipient_count,
        )
        == expected
    )


def test_problem_payload_is_validated_and_never_fabricates_numbers() -> None:
    value = _problem_payload(
        date(2026, 7, 15),
        period_start=datetime(2026, 7, 15, 0, tzinfo=SHANGHAI),
        period_end=datetime(2026, 7, 15, 23, 59, 59, tzinfo=SHANGHAI),
        generated_at=datetime(2026, 7, 16, 8, 0, tzinfo=SHANGHAI),
        reason="采集器未产出快照",
    )

    validated = validate_security_daily_payload(value)

    assert "采集器未产出快照" in validated["summary"]
    assert all(item["value"] == "不可用" for item in validated["metrics"][:4])
    assert all(item["status"] == "缺失" for item in validated["coverage"])


def test_finalize_keeps_small_ssh_failure_count_out_of_pending_confirmation() -> None:
    value = payload()
    value["metrics"][0]["value"] = "14"
    for item in value["coverage"]:
        item["status"] = "完整"
        item["tone"] = "good"
    value["web"][3]["value"] = "0 次命中"

    finalized = _finalize_security_daily_payload(value)

    assert finalized["status"] == "normal"
    assert finalized["pending_confirmation"] == "无待确认事项。"
    assert finalized["metrics"][0]["tone"] == "neutral"
    assert finalized["metrics"][0]["note"] == "低于关注阈值，无需人工确认"
    assert not any(item["title"] == "核查 SSH 失败认证" for item in finalized["actions"])


def test_finalize_requires_confirmation_when_ssh_failures_exceed_threshold() -> None:
    value = payload()
    value["metrics"][0]["value"] = "25"
    for item in value["coverage"]:
        item["status"] = "完整"
        item["tone"] = "good"
    value["web"][3]["value"] = "0 次命中"

    finalized = _finalize_security_daily_payload(value)

    assert finalized["status"] == "attention"
    assert "存在 SSH 失败认证" in finalized["pending_confirmation"]
    assert any(item["title"] == "核查 SSH 失败认证" for item in finalized["actions"])


@pytest.mark.parametrize(
    ("current", "previous", "expected"),
    [
        ("14 次", "9 次", "↑56%"),
        ("3", "3", "与昨日持平"),
        ("2 次", "0 次", "昨日 0"),
        ("0", "5", "↓100%"),
        ("9", "8", "↑13%"),
        ("17", "7（昨日 0，新增 7）", "昨日 7，↑143%"),
        ("不可用", "5", None),
    ],
)
def test_count_delta_suffix_formats_day_over_day(
    current: str,
    previous: str,
    expected: str | None,
) -> None:
    suffix = _count_delta_suffix(current, previous)
    if expected is None:
        assert suffix is None
    else:
        assert suffix is not None
        assert expected in suffix


def test_enrich_day_over_day_appends_comparison_to_metrics_and_summary() -> None:
    current = payload()
    previous = payload()
    current["metrics"][0]["label"] = "SSH 认证失败"
    previous["metrics"][0]["label"] = "SSH 认证失败"
    current["metrics"][0]["value"] = "14 次"
    previous["metrics"][0]["value"] = "9 次"
    current["metrics"][3]["label"] = "Web/API 5xx"
    previous["metrics"][3]["label"] = "Web/API 5xx"
    current["metrics"][3]["value"] = "3"
    previous["metrics"][3]["value"] = "1"
    current["web"][3]["value"] = "2 次命中"
    previous["web"][3]["value"] = "0 次命中"

    enriched = _enrich_day_over_day(current, previous)

    assert "（昨日 9，↑56%）" in enriched["metrics"][0]["value"]
    assert "（昨日 1，↑200%）" in enriched["metrics"][3]["value"]
    assert "（昨日 0，新增 2）" in enriched["web"][3]["value"]
    assert "较昨日：" in enriched["summary"]


def test_enrich_day_over_day_uses_semantic_labels_after_metric_reordering() -> None:
    current = payload()
    previous = payload()
    current["metrics"][0]["label"] = "其他指标"
    previous["metrics"][0]["label"] = "其他指标"
    current["metrics"][1]["label"] = "SSH 认证失败"
    current["metrics"][1]["value"] = "17"
    previous["metrics"][4]["label"] = "SSH 认证失败"
    previous["metrics"][4]["value"] = "7（昨日 0，新增 7）"

    enriched = _enrich_day_over_day(current, previous)

    assert current["metrics"][1]["value"] == "17（昨日 7，↑143%）"
    assert "SSH 失败认证（昨日 7，↑143%）" in enriched["summary"]


def test_finalize_recomputes_coverage_gap_metric_after_audit_enrichment() -> None:
    value = payload()
    value["metrics"][4] = {
        "label": "证据覆盖缺口",
        "value": "1",
        "tone": "warn",
        "note": "缺口数量",
    }
    for item in value["coverage"]:
        item["status"] = "完整"
        item["tone"] = "good"
    value["web"][3]["value"] = "0 次命中"

    finalized = _finalize_security_daily_payload(value)

    assert finalized["metrics"][4] == {
        "label": "证据覆盖缺口",
        "value": "0",
        "tone": "good",
        "note": "缺口数量",
    }


@pytest.mark.parametrize("signal", ["web_5xx", "runtime_unhealthy"])
def test_finalize_marks_operational_anomalies_as_attention(signal: str) -> None:
    value = payload()
    value["metrics"][0]["label"] = "SSH 认证失败"
    value["metrics"][0]["value"] = "0"
    value["metrics"][3]["label"] = "Web/API 5xx"
    value["metrics"][3]["value"] = "1" if signal == "web_5xx" else "0"
    value["web"][3]["value"] = "0 次命中"
    value["runtime"].append(
        {
            "label": "异常容器",
            "value": "1 个" if signal == "runtime_unhealthy" else "0 个",
            "assessment": "运行态聚合",
            "tone": "danger" if signal == "runtime_unhealthy" else "good",
        }
    )
    for item in value["coverage"]:
        item["status"] = "完整"
        item["tone"] = "good"

    finalized = _finalize_security_daily_payload(value)

    assert finalized["status"] == "attention"
    if signal == "web_5xx":
        assert "Web/API 5xx" in finalized["pending_confirmation"]
        assert any(item["title"] == "核查 Web/API 5xx" for item in finalized["actions"])
    else:
        assert "异常容器" in finalized["pending_confirmation"]
        assert any(item["title"] == "核查平台异常容器" for item in finalized["actions"])


def test_finalize_keeps_all_simultaneous_pending_items() -> None:
    value = payload()
    value["metrics"][0]["label"] = "SSH 认证失败"
    value["metrics"][0]["value"] = "25"
    value["metrics"][3]["label"] = "Web/API 5xx"
    value["metrics"][3]["value"] = "3"
    value["web"][3]["value"] = "2 次命中"
    value["runtime"].append(
        {
            "label": "异常容器",
            "value": "2 个",
            "assessment": "运行态聚合",
            "tone": "danger",
        }
    )
    value["coverage"][0]["status"] = "缺失"
    value["coverage"][0]["tone"] = "warn"

    finalized = _finalize_security_daily_payload(value)

    assert finalized["status"] == "high"
    for expected in ("敏感路径", "待接入证据源", "SSH", "Web/API 5xx", "异常容器"):
        assert expected in finalized["pending_confirmation"]
    assert {item["title"] for item in finalized["actions"]} >= {
        "核查敏感路径命中",
        "补齐日报证据源",
        "核查 SSH 失败认证",
        "核查 Web/API 5xx",
        "核查平台异常容器",
    }


@pytest.mark.asyncio
async def test_generate_latest_forces_manual_regeneration_and_sends(tmp_path: Path) -> None:
    repository = FakeRepository(record())
    control = FakeControl()
    service = SecurityDailyService(
        repository,
        control,
        control_dir=tmp_path,
        clock=lambda: datetime(2026, 7, 16, 9, tzinfo=SHANGHAI),
    )
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    incoming.joinpath("2026-07-15.json").write_text(json.dumps(payload()), encoding="utf-8")
    principal = SecurityPrincipal(1, 2, "admin", "security", "admin")

    result = await service.generate_latest(principal=principal, ip="127.0.0.1")

    assert result.generation_source == "manual"
    assert repository.ingested[-1]["force"] is True
    assert repository.ingested[-1]["generation_source"] == "manual"
    assert repository.ingested[-1]["payload"]["generated_at"] == ("2026-07-16T09:00:00+08:00")
    assert len(control.submitted) == 1


@pytest.mark.asyncio
async def test_generate_latest_records_unavailable_manual_report_and_sends_problem(
    tmp_path: Path,
) -> None:
    repository = FakeRepository(record())
    control = FakeControl()
    service = SecurityDailyService(
        repository,
        control,
        control_dir=tmp_path,
        clock=lambda: datetime(2026, 7, 16, 9, tzinfo=SHANGHAI),
    )
    # 不写入 incoming 快照：手动路径应新增一条 unavailable 记录并发送问题通报。

    result = await service.generate_latest(
        principal=SecurityPrincipal(1, 2, "admin", "security", "admin"),
        ip="127.0.0.1",
    )

    assert result.generation_source == "manual"
    assert result.generation_status == "unavailable"
    assert result.payload is None
    assert len(control.submitted) == 1
    body = control.submitted[0][1]
    validated = validate_security_daily_payload(body)
    assert "证据不可用" in validated["summary"]
    assert all(item["value"] == "不可用" for item in validated["metrics"][:4])


@pytest.mark.asyncio
async def test_generate_latest_refuses_when_mail_config_incomplete(tmp_path: Path) -> None:
    repository = FakeRepository(record())
    repository.config = SecurityDailyConfiguration(
        enabled=True,
        api_key="",
        recipients=(),
    )
    service = SecurityDailyService(
        repository,
        FakeControl(),
        control_dir=tmp_path,
        clock=lambda: datetime(2026, 7, 16, 9, tzinfo=SHANGHAI),
    )

    with pytest.raises(SecurityDailyUnavailable, match="发信配置不完整"):
        await service.generate_latest(
            principal=SecurityPrincipal(1, 2, "admin", "security", "admin"),
            ip="127.0.0.1",
        )

    assert repository.ingested == []


@pytest.mark.asyncio
async def test_submit_auto_delivery_sends_once_and_skips_pending() -> None:
    repository = FakeRepository(record())
    control = FakeControl()
    service = SecurityDailyService(repository, control)

    first = await service.submit_auto_delivery(date(2026, 7, 15))
    second = await service.submit_auto_delivery(date(2026, 7, 15))

    assert first is not None
    assert second is None
    assert len(control.submitted) == 1


@pytest.mark.asyncio
async def test_submit_auto_delivery_recovers_stale_pending_request() -> None:
    stale = replace(
        record(),
        delivery_status="pending",
        updated_at=datetime(2026, 7, 16, 8, tzinfo=SHANGHAI),
    )
    repository = FakeRepository(stale)
    repository.existing_request = SecurityDailyDeliveryRequest(
        request_id=uuid4(),
        report_date=stale.report_date,
        action="send",
        state="pending",
        requested_at=stale.updated_at,
        idempotent=True,
    )
    control = FakeControl()
    service = SecurityDailyService(
        repository,
        control,
        clock=lambda: datetime(2026, 7, 16, 8, 6, tzinfo=SHANGHAI),
    )

    request = await service.submit_auto_delivery(stale.report_date)

    assert request is repository.existing_request
    assert control.submitted == [(request, stale.payload)]


@pytest.mark.asyncio
async def test_submit_auto_delivery_waits_before_recovering_pending_request() -> None:
    recent = replace(
        record(),
        delivery_status="pending",
        updated_at=datetime(2026, 7, 16, 8, tzinfo=SHANGHAI),
    )
    repository = FakeRepository(recent)
    control = FakeControl()
    service = SecurityDailyService(
        repository,
        control,
        clock=lambda: datetime(2026, 7, 16, 8, 4, 59, tzinfo=SHANGHAI),
    )

    assert await service.submit_auto_delivery(recent.report_date) is None
    assert control.submitted == []


@pytest.mark.asyncio
async def test_submit_auto_delivery_sends_problem_email_when_evidence_unavailable() -> None:
    unavailable = replace(
        record(),
        generation_status="unavailable",
        payload=None,
        last_error="安全日报证据源不可用",
    )
    repository = FakeRepository(unavailable)
    control = FakeControl()
    service = SecurityDailyService(repository, control)

    await service.submit_auto_delivery(date(2026, 7, 15))

    assert len(control.submitted) == 1
    body = control.submitted[0][1]
    validated = validate_security_daily_payload(body)
    assert "证据不可用" in validated["summary"]
    assert all(item["value"] == "不可用" for item in validated["metrics"][:4])


@pytest.mark.asyncio
async def test_submit_auto_delivery_marks_config_incomplete_instead_of_silent_skip() -> None:
    repository = FakeRepository(record())
    repository.auto_delivery_config = SecurityDailyAutoDeliveryConfiguration(
        enabled=True,
        resend_configured=False,
        recipient_count=0,
    )
    control = FakeControl()
    service = SecurityDailyService(repository, control)

    await service.submit_auto_delivery(date(2026, 7, 15))

    assert repository.delivery_failed == [(1, "安全日报发信配置不完整（缺少 Resend Key 或收件人）")]
    assert control.submitted == []


@pytest.mark.asyncio
async def test_submit_auto_delivery_uses_nonsecret_configuration_projection() -> None:
    repository = FakeRepository(record())
    repository.config = SecurityDailyConfiguration(
        enabled=True,
        api_key="",
        recipients=(),
    )
    control = FakeControl()
    service = SecurityDailyService(repository, control)

    request = await service.submit_auto_delivery(date(2026, 7, 15))

    assert request is not None
    assert len(control.submitted) == 1
    assert control.synced == []


@pytest.mark.asyncio
async def test_submit_auto_delivery_skips_already_sent_report() -> None:
    repository = FakeRepository(replace(record(), delivery_status="sent"))
    service = SecurityDailyService(repository, FakeControl())

    assert await service.submit_auto_delivery(date(2026, 7, 15)) is None


@pytest.mark.asyncio
async def test_submit_auto_delivery_skips_stale_payload_when_snapshot_is_newer(
    tmp_path: Path,
) -> None:
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    snapshot = incoming / "2026-07-15.json"
    snapshot.write_text(json.dumps(payload()), encoding="utf-8")
    fresh = datetime.now(SHANGHAI)

    os.utime(snapshot, (fresh.timestamp() + 3600, fresh.timestamp() + 3600))
    repository = FakeRepository(record())
    control = FakeControl()
    service = SecurityDailyService(repository, control, control_dir=tmp_path)

    assert await service.submit_auto_delivery(date(2026, 7, 15)) is None
    assert control.submitted == []


@pytest.mark.asyncio
async def test_submit_auto_delivery_sends_when_snapshot_predates_generation(
    tmp_path: Path,
) -> None:
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    snapshot = incoming / "2026-07-15.json"
    snapshot.write_text(json.dumps(payload()), encoding="utf-8")
    # 快照写入时间早于记录生成时间：正常自动路径必须发送，不能被误判为过期。
    os.utime(
        snapshot,
        (datetime(2026, 7, 16, 7, tzinfo=SHANGHAI).timestamp(),) * 2,
    )
    repository = FakeRepository(record())
    control = FakeControl()
    service = SecurityDailyService(repository, control, control_dir=tmp_path)

    request = await service.submit_auto_delivery(date(2026, 7, 15))

    assert request is not None
    assert len(control.submitted) == 1


class RecordingFailingControl(FakeControl):
    def __init__(self, evidence: str) -> None:
        super().__init__()
        self.evidence = evidence

    async def submit(
        self, request: SecurityDailyDeliveryRequest, report: dict[str, object]
    ) -> None:
        del request, report
        raise SecurityDailyControlError("独立投递器不可用")

    async def inspect_delivery(self, request_id: UUID) -> str:
        del request_id
        return self.evidence


@pytest.mark.asyncio
async def test_stale_config_writer_cannot_overwrite_newer_mailer_file(
    tmp_path: Path,
) -> None:
    control = FileSecurityDailyControl(tmp_path / "control", tmp_path / "config")
    newer = SecurityDailyConfiguration(True, "re_test_value", ("security-owner@example.com",), 3)
    older = SecurityDailyConfiguration(True, "re_test_value", ("security-owner@example.com",), 2)
    await control.sync_configuration(newer)
    with pytest.raises(SecurityDailyConfigurationSuperseded, match="更新版本"):
        await control.sync_configuration(older)
    assert (
        json.loads((tmp_path / "config" / "resend.json").read_text(encoding="utf-8"))[
            "config_version"
        ]
        == 3
    )
    assert list((tmp_path / "config").glob(".resend.json.tmp")) == []


@pytest.mark.asyncio
async def test_concurrent_config_writers_use_unique_temps_and_keep_highest_version(
    tmp_path: Path,
) -> None:
    import threading

    control = FileSecurityDailyControl(tmp_path / "control", tmp_path / "config")
    errors: list[BaseException] = []

    def write(version: int) -> None:
        try:
            control._write_configuration(
                SecurityDailyConfiguration(
                    True, "re_test_value", ("security-owner@example.com",), version
                )
            )
        except BaseException as error:  # noqa: BLE001
            errors.append(error)

    first = threading.Thread(target=write, args=(2,))
    second = threading.Thread(target=write, args=(3,))
    first.start()
    second.start()
    first.join()
    second.join()
    assert (
        json.loads((tmp_path / "config" / "resend.json").read_text(encoding="utf-8"))[
            "config_version"
        ]
        == 3
    )
    assert list((tmp_path / "config").glob(".resend.json.tmp")) == []
    assert all(
        not str(error).startswith("re_") and "security-owner@example.com" not in str(error)
        for error in errors
    )


@pytest.mark.asyncio
async def test_published_request_is_not_marked_failed_when_other_writer_wins() -> None:
    repository = FakeRepository(record())
    control = RecordingFailingControl("published")
    service = SecurityDailyService(repository, control)

    request = await service.request_delivery(
        1,
        "send",
        principal=SecurityPrincipal(1, 2, "admin", "security", "admin"),
        ip="127.0.0.1",
    )

    assert request.state == "pending"
    assert repository.failed == []


@pytest.mark.asyncio
async def test_submit_failure_without_delivery_evidence_marks_failed() -> None:
    repository = FakeRepository(record())
    control = RecordingFailingControl("missing")
    service = SecurityDailyService(repository, control)

    with pytest.raises(SecurityDailyControlError):
        await service.request_delivery(
            1,
            "send",
            principal=SecurityPrincipal(1, 2, "admin", "security", "admin"),
            ip="127.0.0.1",
        )

    assert repository.failed
    assert repository.failed[0][1] == "独立投递器不可用"


@pytest.mark.asyncio
async def test_concurrent_request_rewrite_is_idempotent_and_never_shares_tmp(
    tmp_path: Path,
) -> None:
    import threading

    control_dir = tmp_path / "control"
    control_dir.mkdir(mode=0o700)
    control = FileSecurityDailyControl(control_dir, tmp_path / "config")
    request = SecurityDailyDeliveryRequest(
        request_id=uuid4(),
        report_date=date(2026, 7, 15),
        action="send",
        state="pending",
        requested_at=datetime(2026, 7, 16, 8, tzinfo=SHANGHAI),
        idempotent=False,
        delivery_id="10086",
    )
    errors: list[BaseException] = []

    def write() -> None:
        try:
            control._write_request(request, payload())
        except BaseException as error:  # noqa: BLE001
            errors.append(error)

    first = threading.Thread(target=write)
    second = threading.Thread(target=write)
    first.start()
    second.start()
    first.join()
    second.join()
    published = list((control_dir / "requests").glob("*.json"))
    assert len(published) == 1
    assert errors == []
    assert not list((control_dir / "requests").glob(f".{request.request_id}.tmp"))
    encoded = published[0].read_text(encoding="utf-8")
    assert "re_test_value" not in encoded
    assert json.loads(encoded)["delivery_id"] == "10086"


@pytest.mark.asyncio
async def test_mailer_claim_is_inspected_as_in_progress_not_failure(
    tmp_path: Path,
) -> None:
    control_dir = tmp_path / "control"
    (control_dir / "requests").mkdir(parents=True)
    (control_dir / "results").mkdir()
    request_id = uuid4()
    (control_dir / "requests" / f".{request_id}.99.processing").write_text("{}", encoding="utf-8")
    control = FileSecurityDailyControl(control_dir, tmp_path / "config")
    assert await control.inspect_delivery(request_id) == "claimed"
    request = SecurityDailyDeliveryRequest(
        request_id=request_id,
        report_date=date(2026, 7, 15),
        action="send",
        state="pending",
        requested_at=datetime(2026, 7, 16, 8, tzinfo=SHANGHAI),
        idempotent=True,
        delivery_id="10086",
    )
    assert control._write_request(request, payload()) == "in_progress"
    assert not (control_dir / "requests" / f"{request_id}.json").exists()


class StaleMailerFileControl(FakeControl):
    async def published_config_version(self) -> int | None:
        return 1

    async def sync_configuration(self, configuration: SecurityDailyConfiguration) -> None:
        del configuration
        raise SecurityDailyControlError("安全日报配置同步失败")


@pytest.mark.asyncio
async def test_auto_delivery_waits_on_configuration_version_split() -> None:
    repository = FakeRepository(record())
    repository.config = SecurityDailyConfiguration(
        enabled=True,
        api_key="re_test_value",
        recipients=("security-owner@example.com",),
        config_version=3,
    )
    repository.auto_delivery_config = replace(
        repository.auto_delivery_config, config_version=3, publish_state="file_pending"
    )
    control = StaleMailerFileControl()
    service = SecurityDailyService(repository, control)

    assert await service.submit_auto_delivery(date(2026, 7, 15)) is None
    assert control.submitted == []
    assert repository.delivery_failed == []
    assert repository.failed == []


def _config_grant(update: SecurityDailyConfigurationUpdate) -> AdminAuthorization:
    return AdminAuthorization(
        1,
        2,
        1,
        "local",
        admin_intent(
            "security_daily_config_update",
            "default",
            security_daily_write_parameters(update, 1),
        ),
    )


def _admin() -> SecurityPrincipal:
    return SecurityPrincipal(1, 2, "admin", "security", "admin")


class RepairableVersionSplitControl(FakeControl):
    def __init__(self) -> None:
        super().__init__()
        self.file_version = 1
        self.fail_sync = True

    async def published_config_version(self) -> int | None:
        return self.file_version

    async def sync_configuration(self, configuration: SecurityDailyConfiguration) -> None:
        if self.fail_sync:
            raise SecurityDailyControlError("安全日报配置同步失败")
        self.file_version = configuration.config_version
        await super().sync_configuration(configuration)


class InspectUnavailableControl(RecordingFailingControl):
    def __init__(self) -> None:
        super().__init__("missing")

    async def inspect_delivery(self, request_id: UUID) -> str:
        del request_id
        raise SecurityDailyControlError("投递证据不可读")


class SentResultControl(FakeControl):
    def __init__(self, request_id: UUID, report_date: date) -> None:
        super().__init__()
        self.request_id = request_id
        self.report_date = report_date

    async def result(self, request_id: UUID) -> SecurityDailyControlResult | None:
        if request_id != self.request_id:
            return None
        return SecurityDailyControlResult(
            request_id=request_id,
            report_date=self.report_date,
            state="sent",
            completed_at=datetime(2026, 7, 16, 8, 10, tzinfo=SHANGHAI),
        )


@pytest.mark.asyncio
async def test_auto_delivery_resumes_after_configuration_version_split_is_repaired() -> None:
    repository = FakeRepository(record())
    repository.config = SecurityDailyConfiguration(
        enabled=True,
        api_key="re_test_value",
        recipients=("security-owner@example.com",),
        config_version=3,
    )
    repository.auto_delivery_config = replace(
        repository.auto_delivery_config, config_version=3, publish_state="file_pending"
    )
    control = RepairableVersionSplitControl()
    service = SecurityDailyService(repository, control)

    assert await service.submit_auto_delivery(date(2026, 7, 15)) is None
    assert control.submitted == []
    control.fail_sync = False
    await service.overview()
    repository.auto_delivery_config = replace(
        repository.auto_delivery_config, publish_state="file_committed"
    )
    request = await service.submit_auto_delivery(date(2026, 7, 15))
    assert request is not None
    assert len(control.submitted) == 1
    assert control.file_version == 3


@pytest.mark.asyncio
async def test_configure_enospc_leaves_file_pending_and_overview_reconciles() -> None:
    repository = FakeRepository(record())
    control = RepairableVersionSplitControl()
    service = SecurityDailyService(repository, control)
    update = SecurityDailyConfigurationUpdate(
        True, ("security-owner@example.com",), "re_test_value"
    )

    with pytest.raises(SecurityDailyControlError, match="配置同步失败"):
        await service.configure(
            update,
            principal=_admin(),
            ip="127.0.0.1",
            authorization=_config_grant(update),
            expected_config_version=1,
        )
    assert repository.publish_states == ["file_pending"]
    assert repository.config.config_version == 2

    control.fail_sync = False
    await service.overview()
    assert repository.publish_states[-1] == "file_committed"
    assert control.file_version == 2
    assert all(
        "re_test_value" not in state and "security-owner@example.com" not in state
        for state in repository.publish_states
    )


@pytest.mark.asyncio
async def test_stale_configure_does_not_claim_file_committed_success() -> None:
    repository = FakeRepository(record())

    class SupersededControl(FakeControl):
        async def sync_configuration(self, configuration: SecurityDailyConfiguration) -> None:
            del configuration
            raise SecurityDailyConfigurationSuperseded("安全日报配置版本已被更新版本取代")

    service = SecurityDailyService(repository, SupersededControl())
    with pytest.raises(SecurityDailyStateConflict, match="已被更新版本取代"):
        await service.configure(
            SecurityDailyConfigurationUpdate(
                True, ("security-owner@example.com",), "re_test_value"
            ),
            principal=_admin(),
            ip="127.0.0.1",
            authorization=_config_grant(
                SecurityDailyConfigurationUpdate(
                    True, ("security-owner@example.com",), "re_test_value"
                )
            ),
            expected_config_version=1,
        )
    assert "file_committed" not in repository.publish_states
    assert repository.publish_states == ["file_pending", "file_pending"]


@pytest.mark.asyncio
async def test_inspect_failure_marks_unknown_instead_of_failed() -> None:
    repository = FakeRepository(record())
    service = SecurityDailyService(repository, InspectUnavailableControl())

    with pytest.raises(SecurityDailyControlError):
        await service.request_delivery(1, "send", principal=_admin(), ip="127.0.0.1")

    assert repository.failed == []
    assert repository.unknowns
    assert repository.unknowns[0][1] == "投递结果未知"


@pytest.mark.asyncio
async def test_unknown_delivery_status_cannot_be_retried() -> None:
    repository = FakeRepository(
        replace(record(), delivery_status="unknown", last_error="投递结果未知")
    )
    service = SecurityDailyService(repository, FakeControl())
    with pytest.raises(SecurityDailyStateConflict, match="只有投递失败"):
        await service.request_delivery(1, "retry", principal=_admin(), ip="127.0.0.1")
    assert repository.requests == []


@pytest.mark.asyncio
async def test_failed_unknown_error_cannot_be_retried() -> None:
    repository = FakeRepository(
        replace(record(), delivery_status="failed", last_error="投递结果未知")
    )
    service = SecurityDailyService(repository, FakeControl())
    with pytest.raises(SecurityDailyStateConflict, match="禁止盲目重试"):
        await service.request_delivery(1, "retry", principal=_admin(), ip="127.0.0.1")
    assert repository.requests == []


@pytest.mark.asyncio
async def test_overview_reconciles_writer_race_failed_request_to_sent() -> None:
    item = record()
    request_id = uuid4()
    repository = FakeRepository(replace(item, delivery_status="failed"))
    repository.pending_requests = [(request_id, item.report_date)]
    service = SecurityDailyService(repository, SentResultControl(request_id, item.report_date))

    await service.overview()

    assert repository.applied_results[0].state == "sent"
    assert repository.record.delivery_status == "sent"


def test_configuration_write_fsyncs_temp_final_and_parent_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import stat

    events: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def tracked_fsync(descriptor: int) -> None:
        kind = "directory" if stat.S_ISDIR(os.fstat(descriptor).st_mode) else "file"
        events.append(f"fsync:{kind}")
        real_fsync(descriptor)

    def tracked_replace(source: Path, destination: Path) -> None:
        events.append("replace")
        real_replace(source, destination)

    monkeypatch.setattr(os, "fsync", tracked_fsync)
    monkeypatch.setattr(os, "replace", tracked_replace)
    control = FileSecurityDailyControl(tmp_path / "control", tmp_path / "config")
    control._write_configuration(
        SecurityDailyConfiguration(True, "re_test_value", ("security-owner@example.com",), 1)
    )
    assert events == ["fsync:file", "replace", "fsync:file", "fsync:directory"]
    restarted = FileSecurityDailyControl(tmp_path / "control", tmp_path / "config")
    assert restarted._read_published_version() == 1


def test_configuration_crash_before_replace_does_not_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        os,
        "replace",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("killed")),
    )
    control = FileSecurityDailyControl(tmp_path / "control", tmp_path / "config")
    with pytest.raises(SecurityDailyControlError):
        control._write_configuration(
            SecurityDailyConfiguration(True, "re_test_value", ("security-owner@example.com",), 1)
        )
    assert not (tmp_path / "config" / "resend.json").exists()
    assert list((tmp_path / "config").glob(".resend.*.tmp")) == []


def test_request_fsync_failure_after_replace_is_already_published(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    control_dir = tmp_path / "control"
    control_dir.mkdir(mode=0o700)
    control = FileSecurityDailyControl(control_dir, tmp_path / "config")
    request = SecurityDailyDeliveryRequest(
        request_id=uuid4(),
        report_date=date(2026, 7, 15),
        action="send",
        state="pending",
        requested_at=datetime(2026, 7, 16, 8, tzinfo=SHANGHAI),
        idempotent=False,
        delivery_id="10086",
    )
    seen = 0
    real_fsync = os.fsync

    def flaky_fsync(descriptor: int) -> None:
        nonlocal seen
        seen += 1
        if seen >= 2:
            raise OSError(5, "Input/output error")
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", flaky_fsync)
    assert control._write_request(request, payload()) == "already_published"
    published = control_dir / "requests" / f"{request.request_id}.json"
    assert published.is_file()
    encoded = published.read_text(encoding="utf-8")
    assert json.loads(encoded)["delivery_id"] == "10086"
    assert "re_test_value" not in encoded


def test_request_enospc_before_publish_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    control_dir = tmp_path / "control"
    control_dir.mkdir(mode=0o700)
    control = FileSecurityDailyControl(control_dir, tmp_path / "config")
    request = SecurityDailyDeliveryRequest(
        request_id=uuid4(),
        report_date=date(2026, 7, 15),
        action="send",
        state="pending",
        requested_at=datetime(2026, 7, 16, 8, tzinfo=SHANGHAI),
        idempotent=False,
        delivery_id="10086",
    )

    def fail_fsync(_descriptor: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", fail_fsync)
    with pytest.raises(SecurityDailyControlError, match="投递请求写入失败"):
        control._write_request(request, payload())
    assert not (control_dir / "requests" / f"{request.request_id}.json").exists()


class ClaimedInspectControl(FakeControl):
    async def inspect_delivery(self, request_id: UUID) -> str:
        del request_id
        return "claimed"


class UnknownInspectControl(FakeControl):
    async def inspect_delivery(self, request_id: UUID) -> str:
        del request_id
        return "unknown"


@pytest.mark.asyncio
async def test_claimed_request_is_not_resubmitted_after_config_change() -> None:
    item = record()
    existing = SecurityDailyDeliveryRequest(
        request_id=uuid4(),
        report_date=item.report_date,
        action="send",
        state="pending",
        requested_at=datetime(2026, 7, 16, 8, tzinfo=SHANGHAI),
        idempotent=True,
        config_version=2,
        delivery_id=str(item.id),
        delivery_generation=1,
    )
    repository = FakeRepository(replace(item, delivery_status="pending"))
    repository.existing_request = existing
    repository.config = SecurityDailyConfiguration(
        enabled=True,
        api_key="re_test_value",
        recipients=("security-owner@example.com",),
        config_version=3,
    )
    control = ClaimedInspectControl()
    service = SecurityDailyService(repository, control)

    request = await service.request_delivery(1, "send", principal=_admin(), ip="127.0.0.1")

    assert request.request_id == existing.request_id
    assert control.submitted == []


@pytest.mark.asyncio
async def test_unknown_delivery_evidence_blocks_resubmit() -> None:
    item = record()
    existing = SecurityDailyDeliveryRequest(
        request_id=uuid4(),
        report_date=item.report_date,
        action="send",
        state="unknown",
        requested_at=datetime(2026, 7, 16, 8, tzinfo=SHANGHAI),
        idempotent=True,
        delivery_id=str(item.id),
    )
    repository = FakeRepository(replace(item, delivery_status="unknown", last_error="投递结果未知"))
    repository.existing_request = existing
    control = UnknownInspectControl()
    service = SecurityDailyService(repository, control)

    request = await service.request_delivery(1, "send", principal=_admin(), ip="127.0.0.1")

    assert request.request_id == existing.request_id
    assert control.submitted == []


class EvidenceControl(FakeControl):
    def __init__(self) -> None:
        super().__init__()
        self.by_id: dict[UUID, str] = {}
        self.results: dict[UUID, SecurityDailyControlResult] = {}

    async def inspect_delivery(self, request_id: UUID) -> str:
        evidence = self.by_id.get(request_id, "missing")
        if evidence == "unknown":
            raise SecurityDailyControlError("投递证据不可读")
        return evidence

    async def result(self, request_id: UUID) -> SecurityDailyControlResult | None:
        return self.results.get(request_id)


class ResultInspectControl(FakeControl):
    async def inspect_delivery(self, request_id: UUID) -> str:
        del request_id
        return "result"


class RetryAfterResultRepository(FakeRepository):
    def __init__(self) -> None:
        item = replace(record(), delivery_status="failed", retry_count=0, last_error="受控投递失败")
        super().__init__(item)
        self.old_request = SecurityDailyDeliveryRequest(
            request_id=uuid4(),
            report_date=item.report_date,
            action="send",
            state="failed",
            requested_at=datetime(2026, 7, 16, 8, tzinfo=SHANGHAI),
            idempotent=True,
            config_version=1,
            delivery_id=str(item.id),
            delivery_generation=1,
            recipient_set_digest="a" * 64,
            error="受控投递失败",
        )
        self.existing_request = self.old_request

    async def request_delivery(self, report, action, **kwargs):  # type: ignore[no-untyped-def]
        del kwargs
        if action != "retry":
            raise AssertionError(action)
        created = SecurityDailyDeliveryRequest(
            request_id=uuid4(),
            report_date=report.report_date,
            action="retry",
            state="pending",
            requested_at=datetime(2026, 7, 16, 8, 5, tzinfo=SHANGHAI),
            idempotent=False,
            config_version=1,
            delivery_id=str(report.id),
            delivery_generation=1,
            recipient_set_digest="a" * 64,
        )
        self.requests.append(created)
        self.record = replace(self.record, delivery_status="pending", retry_count=1)
        return created


def _recovery_case(
    source: str,
    *,
    state: str = "pending",
    error: str | None = None,
    evidence: str = "missing",
    minutes: int = 10,
    days: int = 0,
    version: int = 1,
    digest: str = "a" * 64,
) -> tuple[SecurityDailyService, FakeRepository, EvidenceControl, SecurityDailyDeliveryRequest]:
    item = replace(
        record(),
        generation_source=source,  # type: ignore[arg-type]
        delivery_status="pending" if state == "pending" else "failed",
        last_error=error,
    )
    requested_at = datetime(2026, 7, 16, 8, tzinfo=SHANGHAI)
    clock = requested_at + timedelta(minutes=minutes, days=days)
    delivery = SecurityDailyDeliveryRequest(
        request_id=uuid4(),
        report_date=item.report_date,
        action="send",
        state=state,  # type: ignore[arg-type]
        requested_at=requested_at,
        idempotent=True,
        config_version=version,
        delivery_id=str(item.id),
        delivery_generation=1,
        recipient_set_digest=digest,
        error=error,
    )
    repository = FakeRepository(item)
    repository.existing_request = delivery
    repository.delivery_by_id[delivery.request_id] = delivery
    control = EvidenceControl()
    control.by_id[delivery.request_id] = evidence
    service = SecurityDailyService(repository, control, clock=lambda: clock)
    return service, repository, control, delivery


@pytest.mark.asyncio
async def test_same_request_result_does_not_publish_again() -> None:
    item = record()
    existing = SecurityDailyDeliveryRequest(
        request_id=uuid4(),
        report_date=item.report_date,
        action="send",
        state="pending",
        requested_at=datetime(2026, 7, 16, 8, tzinfo=SHANGHAI),
        idempotent=True,
        delivery_id=str(item.id),
    )
    repository = FakeRepository(replace(item, delivery_status="pending"))
    repository.existing_request = existing
    control = ResultInspectControl()
    service = SecurityDailyService(repository, control)

    request = await service.request_delivery(1, "send", principal=_admin(), ip="127.0.0.1")

    assert request.request_id == existing.request_id
    assert control.submitted == []


@pytest.mark.asyncio
async def test_retry_publishes_new_request_file_despite_old_result(tmp_path: Path) -> None:
    repository = RetryAfterResultRepository()
    control_dir = tmp_path / "control"
    (control_dir / "results").mkdir(parents=True)
    old_id = repository.old_request.request_id
    (control_dir / "results" / f"{old_id}.json").write_text(
        json.dumps(
            {
                "request_id": str(old_id),
                "report_date": "2026-07-15",
                "state": "failed",
                "completed_at": "2026-07-16T08:02:00+08:00",
                "error": "受控投递失败",
            }
        ),
        encoding="utf-8",
    )
    control = FileSecurityDailyControl(control_dir, tmp_path / "config")
    service = SecurityDailyService(repository, control)

    request = await service.request_delivery(1, "retry", principal=_admin(), ip="127.0.0.1")

    published = control_dir / "requests" / f"{request.request_id}.json"
    body = json.loads(published.read_text(encoding="utf-8"))
    assert request.request_id != old_id
    assert request.idempotent is False
    assert repository.record.retry_count == 1
    assert len(repository.requests) == 1
    assert body["request_id"] == str(request.request_id)
    assert body["config_version"] == request.config_version
    assert body["delivery_generation"] == request.delivery_generation
    assert body["recipient_set_digest"] == request.recipient_set_digest
    assert body["action"] == "retry"
    assert "re_test_value" not in published.read_text(encoding="utf-8")
    old_result = json.loads(
        (control_dir / "results" / f"{old_id}.json").read_text(encoding="utf-8")
    )
    assert old_result["state"] == "failed"
    assert old_result["request_id"] == str(old_id)
    assert not (control_dir / "results" / f"{request.request_id}.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["auto", "manual"])
@pytest.mark.parametrize("evidence", ["missing", "published"])
async def test_recover_republishes_same_unpublished_request(source: str, evidence: str) -> None:
    service, repository, control, delivery = _recovery_case(source, evidence=evidence)

    recovered = await service.recover_pending_delivery(delivery.request_id)

    assert recovered is not None
    assert recovered.request_id == delivery.request_id
    assert control.submitted[0][0].request_id == delivery.request_id
    assert control.submitted[0][0].config_version == delivery.config_version
    assert control.submitted[0][0].delivery_generation == delivery.delivery_generation
    assert control.submitted[0][0].recipient_set_digest == delivery.recipient_set_digest
    assert repository.requests == []


@pytest.mark.asyncio
async def test_recover_publish_exception_reuses_same_failed_request() -> None:
    service, repository, control, delivery = _recovery_case(
        "manual",
        state="failed",
        error="独立投递器不可用",
    )

    recovered = await service.recover_pending_delivery(delivery.request_id)

    assert recovered is not None
    assert recovered.request_id == delivery.request_id
    assert len(control.submitted) == 1
    assert repository.requests == []


@pytest.mark.asyncio
async def test_recover_skips_claimed_result_and_unknown() -> None:
    claimed_service, _, claimed_control, claimed = _recovery_case("auto", evidence="claimed")
    assert await claimed_service.recover_pending_delivery(claimed.request_id) is None
    assert claimed_control.submitted == []

    result_service, result_repository, result_control, pending = _recovery_case(
        "manual", evidence="result"
    )
    result_control.results[pending.request_id] = SecurityDailyControlResult(
        request_id=pending.request_id,
        report_date=pending.report_date,
        state="sent",
        completed_at=datetime(2026, 7, 16, 8, 2, tzinfo=SHANGHAI),
    )
    assert await result_service.recover_pending_delivery(pending.request_id) is None
    assert result_control.submitted == []
    assert result_repository.applied_results[0].state == "sent"
    assert result_repository.requests == []

    unknown_service, unknown_repository, unknown_control, unknown = _recovery_case(
        "auto", evidence="unknown"
    )
    assert await unknown_service.recover_pending_delivery(unknown.request_id) is None
    assert unknown_control.submitted == []
    assert unknown_repository.unknowns[0] == (unknown.request_id, "投递结果未知")
    assert unknown_repository.requests == []


@pytest.mark.asyncio
async def test_recover_respects_deadline_and_config_fence() -> None:
    young, _, young_control, young_request = _recovery_case("manual", minutes=4)
    assert await young.recover_pending_delivery(young_request.request_id) is None
    assert young_control.submitted == []

    expired, _, expired_control, expired_request = _recovery_case("auto", days=8)
    assert await expired.recover_pending_delivery(expired_request.request_id) is None
    assert expired_control.submitted == []

    versioned, version_repository, version_control, version_request = _recovery_case(
        "manual", version=2
    )
    assert await versioned.recover_pending_delivery(version_request.request_id) is None
    assert version_control.submitted == []
    assert version_repository.requests == []

    recipients, _, recipient_control, recipient_request = _recovery_case("auto", digest="b" * 64)
    assert await recipients.recover_pending_delivery(recipient_request.request_id) is None
    assert recipient_control.submitted == []


@pytest.mark.asyncio
async def test_recover_does_not_republish_when_newer_request_exists() -> None:
    service, repository, control, delivery = _recovery_case("manual")
    newer = SecurityDailyDeliveryRequest(
        request_id=uuid4(),
        report_date=delivery.report_date,
        action="retry",
        state="pending",
        requested_at=delivery.requested_at + timedelta(minutes=1),
        idempotent=True,
        delivery_id=delivery.delivery_id,
        delivery_generation=2,
        recipient_set_digest=delivery.recipient_set_digest,
    )
    repository.existing_request = newer

    assert await service.recover_pending_delivery(delivery.request_id) is None
    assert control.submitted == []
    assert repository.requests == []
