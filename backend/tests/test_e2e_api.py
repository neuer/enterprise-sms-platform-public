from __future__ import annotations

import ast
import hashlib
import hmac
import json
import re
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import e2e_api  # noqa: E402
from e2e_api import (  # noqa: E402
    CASE_IDS,
    ComposeProbe,
    HttpResponse,
    RollbackStack,
    UatFailure,
    UatSuite,
    load_keys,
    verify_callback_signature,
    wait_for_freq_minute_slack,
    wait_until,
)

CONFIG_REVISION = "2026-01-01T00:00:00+00:00"
E2E_MODULE_PARTS = (
    "e2e_api_contracts.py",
    "e2e_api_client.py",
    "e2e_api_cases_send.py",
    "e2e_api_cases_ops.py",
    "e2e_api.py",
)


def _e2e_source() -> str:
    return "\n".join(
        (SCRIPTS / name).read_text(encoding="utf-8") for name in E2E_MODULE_PARTS
    )


def config_rows(key: str, value: str, revision: str = CONFIG_REVISION) -> HttpResponse:
    return HttpResponse(200, [{"key": key, "value": value, "sensitive": False,
                               "updated_at": revision}])


class FakeRunner:
    def __init__(self, outputs: list[bytes]) -> None:
        self.outputs = outputs
        self.calls: list[list[str]] = []

    def run(self, command: Sequence[str], *, cwd: Path | None = None) -> bytes:
        self.calls.append(list(command))
        return self.outputs.pop(0)


class FakeHttp:
    def __init__(self, responses: list[HttpResponse]) -> None:
        self.responses = responses
        self.calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def request(self, *args: object, **kwargs: object) -> HttpResponse:
        self.calls.append((args, kwargs))
        return self.responses.pop(0)


class FakeQuotaProbe:
    def __init__(self, values: list[int]) -> None:
        self.values = values
        self.executed: list[str] = []

    def redis_int(self, _key: str) -> int:
        return self.values.pop(0)

    def psql_execute(self, sql: str, **_variables: str) -> None:
        self.executed.append(sql)


class RecordingProbe:
    def __init__(
        self,
        *,
        values: list[str] | None = None,
        counts: list[int] | None = None,
        redis_values: list[int] | None = None,
    ) -> None:
        self.values = list(values or [])
        self.counts = list(counts or [])
        self.redis_values = list(redis_values or [])
        self.value_calls: list[tuple[str, dict[str, str]]] = []
        self.count_calls: list[tuple[str, dict[str, str]]] = []
        self.executed: list[tuple[str, dict[str, str]]] = []
        self.redis_keys: list[str] = []
        self.beat_events: list[str] = []

    def psql_value(self, sql: str, **variables: str) -> str:
        self.value_calls.append((sql, dict(variables)))
        return self.values.pop(0)

    def psql_count(self, sql: str, **variables: str) -> int:
        self.count_calls.append((sql, dict(variables)))
        return self.counts.pop(0)

    def psql_execute(self, sql: str, **variables: str) -> None:
        self.executed.append((sql, dict(variables)))

    def redis_int(self, key: str) -> int:
        self.redis_keys.append(key)
        return self.redis_values.pop(0)

    def stop_beat(self, rollback: RollbackStack) -> None:
        rollback.defer(self.start_beat)
        self.beat_events.append("stop")

    def start_beat(self) -> None:
        self.beat_events.append("start")


def _install_recording_wait(
    monkeypatch: pytest.MonkeyPatch,
    *,
    max_polls: int = 8,
) -> list[tuple[str, float, float]]:
    waits: list[tuple[str, float, float]] = []

    def fake_wait(
        case_id: str,
        predicate: Callable[[], object],
        *,
        timeout_s: float,
        interval_s: float = 0.2,
        **_kwargs: object,
    ) -> object:
        waits.append((case_id, timeout_s, interval_s))
        for _ in range(max_polls):
            value = predicate()
            if value is not None:
                return value
        raise UatFailure(f"UAT-{case_id} timeout")

    monkeypatch.setattr(e2e_api, "wait_until", fake_wait)
    return waits


def test_case_registry_is_exact_autopilot_subset() -> None:
    expected = tuple([f"{value:02d}" for value in range(5, 21)] + ["24", "25", "26", "27", "29"])
    assert expected == CASE_IDS


def test_ci_partitions_cover_every_api_case_once_without_shortening_timeouts() -> None:
    groups = [e2e_api.ci_case_partition(index) for index in (1, 2, 3)]
    flattened = [case for group in groups for case in group]
    assert len(flattened) == len(set(flattened)) == len(CASE_IDS)
    assert set(flattened) == set(CASE_IDS)
    assert groups[:2] == [("11", "12"), ("27",)]
    assert e2e_api.ci_case_partition(0) == CASE_IDS


@pytest.mark.parametrize("index", [-1, 4])
def test_ci_partition_rejects_unknown_index(index: int) -> None:
    with pytest.raises(ValueError, match="invalid API UAT partition"):
        e2e_api.ci_case_partition(index)


def test_ci_partition_rejects_registry_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(e2e_api, "CASE_IDS", tuple(case for case in CASE_IDS if case != "27"))
    with pytest.raises(ValueError, match="disjoint and exhaustive"):
        e2e_api.ci_case_partition(2)


def test_ci_shard_cannot_be_combined_with_partial_case_selection() -> None:
    with pytest.raises(SystemExit) as error:
        e2e_api.main(["--keys", "unused", "--cases", "05", "--ci-shard", "1"])
    assert error.value.code == 2


def test_all_autopilot_cases_have_concrete_methods() -> None:
    suite = UatSuite.stub(run_id="fixed-run")
    assert all(callable(getattr(suite, f"case_{case_id}", None)) for case_id in CASE_IDS)


def test_unmatched_uat_uses_vendor_contract_and_pseudonym_assertions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits = _install_recording_wait(monkeypatch)
    probe = RecordingProbe(values=["41"], counts=[1, 1])
    placeholder = UatSuite.stub(run_id="fixed-run")
    phone = placeholder.phone(25, 0)
    expected_mask = f"{phone[:3]}****{phone[-4:]}"
    task_uuid = "20000000-0000-4000-8000-000000000025"
    api = FakeHttp(
        [
            HttpResponse(202, {}),
            HttpResponse(200, {"total": 1, "items": [{"id": 41, "phone_mask": expected_mask}]}),
            HttpResponse(
                200,
                {
                    "total": 2,
                    "items": [
                        {"id": 43, "phone_mask": expected_mask},
                        {"id": 41, "phone_mask": expected_mask},
                    ],
                },
            ),
            HttpResponse(202, {"id": task_uuid, "decrypted": False}),
        ]
    )
    mock = FakeHttp([HttpResponse(200, {})])
    suite = UatSuite(
        api,
        mock,
        {},
        probe=cast(ComposeProbe, probe),
        run_id="fixed-run",
    )
    suite._tokens["admin01"] = "admin-token"

    suite.case_25()

    assert waits == [("25", 20, 0.5)]
    assert mock.calls[0][0][:2] == ("POST", "/_mock/state")
    assert mock.calls[0][1]["payload"] == {
        "enqueue_report": {
            "taskId": "legacy-task-fixed-run",
            "customId": "legacyfixed-run",
            "phone": phone,
            "reportStatus": 1,
        }
    }
    assert api.calls[0][0][:2] == ("POST", "/api/v1/web/admin/jobs/poll_report/trigger")
    assert api.calls[1][0][:2] == ("POST", "/api/v1/web/admin/unmatched-reports")
    assert api.calls[3][0][:2] == ("POST", "/api/v1/web/admin/unmatched-reports/export")
    assert api.calls[3][1]["payload"] == {"phone": phone, "decrypted": False}

    assert probe.value_calls == [("SELECT COALESCE(max(id),0) FROM unmatched_report", {})]
    unmatched_sql, unmatched_vars = probe.count_calls[0]
    assert unmatched_vars == {"report_id": "43"}
    assert "WHERE id=CAST(:'report_id' AS bigint)" in unmatched_sql
    assert "custom_id ~ '^[0-9a-f]{64}$'" in unmatched_sql
    assert "vendor_task_id ~ '^[0-9a-f]{64}$'" in unmatched_sql
    assert "WHERE custom_id=CAST" not in unmatched_sql
    assert "phone_mask=" not in unmatched_sql

    export_sql, export_vars = probe.count_calls[1]
    assert export_vars == {"task_public_id": task_uuid}
    assert "public_id=CAST(:'task_public_id' AS uuid)" in export_sql
    assert "creator_account_id IS NOT NULL AND scope_resolved" in export_sql
    assert "NOT (filters ? 'phone')" in export_sql
    assert "jsonb_array_elements_text(filters->'phone_hmacs')" in export_sql
    assert "phone_hmac !~ '^[0-9a-f]{64}$'" in export_sql
    assert "filters::text !~ '1[0-9]{10}'" not in export_sql


@pytest.mark.parametrize("ids", [[True], ["42"], [0], [2**63], [42, 43]])
def test_unmatched_uat_refuses_invalid_or_ambiguous_new_reports(
    monkeypatch: pytest.MonkeyPatch, ids: list[object]
) -> None:
    _install_recording_wait(monkeypatch)
    probe = RecordingProbe(values=["41"])
    phone = UatSuite.stub(run_id="fixed-run").phone(25, 0)
    rows = [{"id": report_id, "phone_mask": f"{phone[:3]}****{phone[-4:]}"} for report_id in ids]
    api = FakeHttp([HttpResponse(202, {}), HttpResponse(200, {"total": len(rows), "items": rows})])
    suite = UatSuite(
        api,
        FakeHttp([HttpResponse(200, {})]),
        {},
        probe=cast(ComposeProbe, probe),
        run_id="fixed-run",
    )
    suite._tokens["admin01"] = "admin-token"

    with pytest.raises(UatFailure, match="UAT-25 unmatched report"):
        suite.case_25()

    assert not probe.count_calls
    assert len(api.calls) == 2


def test_rollback_stack_runs_lifo_and_reports_only_safe_error_types() -> None:
    events: list[str] = []
    rollback = RollbackStack()
    rollback.defer(lambda: events.append("first"))

    def fail() -> None:
        events.append("second")
        raise RuntimeError("must-not-leak")

    rollback.defer(fail)
    rollback.defer(lambda: events.append("third"))

    assert rollback.restore() == ("RuntimeError",)
    assert events == ["third", "second", "first"]
    assert rollback.restore() == ()


def test_wait_until_is_bounded_and_never_leaks_predicate_values() -> None:
    ticks = iter([0.0, 0.2, 0.5, 1.1])
    with pytest.raises(UatFailure, match="UAT-05 timeout") as captured:
        wait_until(
            "05",
            lambda: None,
            timeout_s=1,
            clock=lambda: next(ticks),
            sleeper=lambda _seconds: None,
        )
    assert "must-not-leak" not in str(captured.value)


def test_wait_for_freq_minute_slack_only_sleeps_near_rollover() -> None:
    slept: list[float] = []
    wait_for_freq_minute_slack(
        min_remaining_s=8,
        clock=lambda: datetime(2026, 8, 22, 10, 0, 55, tzinfo=UTC),
        sleeper=slept.append,
    )
    assert slept == [pytest.approx(5.05)]

    slept.clear()
    wait_for_freq_minute_slack(
        min_remaining_s=8,
        clock=lambda: datetime(2026, 8, 22, 10, 0, 10, tzinfo=UTC),
        sleeper=slept.append,
    )
    assert slept == []


def test_uat_07_and_17_cover_scheduled_ci_races(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slack_at_call_count: list[int] = []
    api_07 = FakeHttp(
        [
            HttpResponse(200, {"batch_no": "a" * 32}),
            HttpResponse(200, {"accepted": 1, "removed_freq_limit": 1}),
        ]
    )
    monkeypatch.setattr(
        e2e_api,
        "wait_for_freq_minute_slack",
        lambda: slack_at_call_count.append(len(api_07.calls)),
    )
    suite_07 = UatSuite(api_07, None, {"app-iam": "iam-key"}, run_id="fixed-run")
    suite_07.case_07()
    assert slack_at_call_count == [0]
    first_payload = cast(dict[str, object], api_07.calls[0][1]["payload"])
    second_payload = cast(dict[str, object], api_07.calls[1][1]["payload"])
    assert first_payload["mobiles"] == [suite_07.phone(7, 0)]
    assert second_payload["mobiles"] == [suite_07.phone(7, 0), suite_07.phone(7, 1)]

    waits = _install_recording_wait(monkeypatch)
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    batch_no = "c" * 32
    custom_id = "c" * 24 + "0001"
    api_17 = FakeHttp(
        [
            HttpResponse(200, {"batch_no": batch_no}),
            HttpResponse(202, {}),
            HttpResponse(202, {}),
        ]
    )
    mock_17 = FakeHttp(
        [
            HttpResponse(200, {"send_latency_ms": 50}),
            HttpResponse(200, {}),
            HttpResponse(200, {}),
            HttpResponse(200, {"send_calls": []}),
            HttpResponse(200, {"send_calls": [{"customId": custom_id}]}),
            HttpResponse(200, {"send_calls": [{"customId": custom_id}]}),
            HttpResponse(200, {"send_calls": [{"customId": custom_id}]}),
            HttpResponse(200, {}),
        ]
    )
    probe_17 = RecordingProbe(
        counts=[0, 1, 0],
        values=["submitting", "uncertain", "0", "1", "uncertain", "submitted"],
    )
    suite_17 = UatSuite(
        api_17,
        mock_17,
        {"app-iam": "iam-key"},
        probe=cast(ComposeProbe, probe_17),
        run_id="fixed-run",
    )
    suite_17._tokens["admin01"] = "admin-token"

    suite_17.case_17()

    assert ("17/uncertain", 35, 0.5) in waits
    assert ("17/send-call", 15, 0.2) in waits
    assert ("17/poll-idle", 60, 0.5) in waits
    assert len(probe_17.count_calls) == 3
    assert probe_17.count_calls[1] == probe_17.count_calls[2]
    assert "job_name='poll_report'" in probe_17.count_calls[1][0]
    assert "status='running'" in probe_17.count_calls[1][0]
    assert ("17/raw", 20, 0.5) in waits
    assert "source='report'" in probe_17.value_calls[2][0]
    assert probe_17.value_calls[2][1] == {"custom_id": custom_id}
    assert ("17/submitted", 20, 0.5) in waits
    assert slept == [pytest.approx(2.2)]
    assert mock_17.calls[1][1]["payload"] == {"send_latency_ms": 12_000}
    assert mock_17.calls[2][1]["payload"] == {"send_latency_ms": 0}
    assert suite_17.rollback.restore() == ()
    assert mock_17.calls[7][1]["payload"] == {"send_latency_ms": 50}


def _template_case(
    *, new_content: str = "尊敬的{s10}，验证码{s6}", rendered: str = "尊敬的用户，验证码123456",
    rejected_batches: int = 0, sends: int = 1,
) -> tuple[UatSuite, FakeHttp, RecordingProbe]:
    batch = "c" * 32
    api = FakeHttp(
        [
            HttpResponse(200, {"id": 31}),
            HttpResponse(200, {"vendor_state": "submitting", "vendor_template_id": None}),
            HttpResponse(200, {"vendor_state": "pending", "vendor_template_id": ""}),
            HttpResponse(200, {"vendor_state": "pending", "vendor_template_id": "vt-31"}),
            HttpResponse(202, {}),
            HttpResponse(200, {"vendor_state": "pending", "vendor_template_id": "vt-31"}),
            HttpResponse(200, {"vendor_state": "approved", "vendor_template_id": "vt-31"}),
            HttpResponse(200, {"batch_no": batch, "accepted": 1}),
            HttpResponse(422, {"code": "TEMPLATE_PARAM_MISMATCH"}),
        ]
    )
    history = ["尊敬的{s10}，验证码{s6}"]
    call = {"customId": batch[:24] + "00000001", "content": rendered}
    mock = FakeHttp(
        [
            HttpResponse(200, {"template_contents": history}),
            HttpResponse(200, {"template_contents": history}),
            HttpResponse(200, {"template_contents": [*history, new_content]}),
            HttpResponse(200, {"send_calls": [call]}),
            HttpResponse(200, {"send_calls": [call] * sends}),
        ]
    )
    probe = RecordingProbe(counts=[rejected_batches])
    suite = UatSuite(
        api, mock, {"app-iam": "iam-key"}, run_id="fixed-run", probe=cast(ComposeProbe, probe),
    )
    suite._tokens["admin01"] = "admin-token"
    return suite, api, probe


def test_uat_19_waits_for_local_vendor_binding_before_manual_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits = _install_recording_wait(monkeypatch)
    suite, api, probe = _template_case()

    suite.case_19()

    endpoints = [call[0][:2] for call in api.calls]
    sync_index = endpoints.index(("POST", "/api/v1/web/templates/31/sync"))
    assert endpoints[:sync_index] == [
        ("POST", "/api/v1/web/templates"),
        ("GET", "/api/v1/web/templates/31"),
        ("GET", "/api/v1/web/templates/31"),
        ("GET", "/api/v1/web/templates/31"),
    ]
    assert endpoints[sync_index + 1 :] == [
        ("GET", "/api/v1/web/templates/31"),
        ("GET", "/api/v1/web/templates/31"),
        ("POST", "/api/v1/messages/send"),
        ("POST", "/api/v1/messages/send"),
    ]
    assert waits == [
        ("19/bind", 15, 0.25),
        ("19/vendor-id", 15, 0.25),
        ("19/approval", 15, 0.25),
        ("19/send", 15, 0.2),
    ]
    assert probe.count_calls == [
        ("SELECT count(*) FROM sms_batch WHERE biz_id=:'biz_id'", {"biz_id": "u19-fixed-run-bad"})
    ]


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("bind", "binding mismatch"),
        ("render", "rendered content mismatch"),
        ("duplicate", "duplicate vendor send"),
        ("rejection", "rejected request created a batch"),
    ],
)
def test_uat_19_rejects_stale_binding_or_incorrect_delivery(
    monkeypatch: pytest.MonkeyPatch, failure: str, reason: str,
) -> None:
    _install_recording_wait(monkeypatch)
    if failure == "bind":
        suite, api, _ = _template_case(new_content="尊敬的{s1}，验证码{s2}")
    elif failure == "render":
        suite, api, _ = _template_case(rendered="未替换{1}")
    elif failure == "duplicate":
        suite, api, _ = _template_case(sends=2)
    else:
        suite, api, _ = _template_case(rejected_batches=1)
    with pytest.raises(UatFailure, match=reason):
        suite.case_19()
    if failure == "bind":
        assert len(api.calls) == 1


@pytest.mark.parametrize(
    "receipt",
    [
        {"batch_no": "c" * 32, "accepted": True},
        {"batch_no": "c" * 24 + "xxxxxxxx", "accepted": 1},
    ],
)
def test_uat_19_rejects_an_invalid_receipt_before_matching_send(
    monkeypatch: pytest.MonkeyPatch, receipt: dict[str, object],
) -> None:
    _install_recording_wait(monkeypatch)
    suite, api, _ = _template_case()
    api.responses[-2] = HttpResponse(200, receipt)
    with pytest.raises(UatFailure, match="template acceptance mismatch"):
        suite.case_19()
    assert len(api.responses) == 1


def test_key_file_requires_fixed_apps_without_echoing_values(tmp_path: Path) -> None:
    path = tmp_path / "keys.json"
    path.write_text(json.dumps({"app-iam": "secret-value"}), encoding="utf-8")
    with pytest.raises(ValueError, match="API keys are incomplete") as captured:
        load_keys(path)
    assert "secret-value" not in str(captured.value)


def test_phone_space_is_valid_unique_and_not_embedded_in_source() -> None:
    suite = UatSuite.stub(run_id="fixed-run")
    values = {suite.phone(1, index) for index in range(10)}
    assert len(values) == 10
    assert all(
        len(value) == 11 and value.startswith("1") and value.isdecimal() for value in values
    )

    for module_name in E2E_MODULE_PARTS:
        tree = ast.parse((SCRIPTS / module_name).read_text(encoding="utf-8"), filename=module_name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(not alias.name.startswith("app") for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                assert not node.module.startswith("app")

    source = _e2e_source()
    assert re.search(r"(?<!\d)1\d{10}(?!\d)", source) is None
    assert "dev_iam_verify_key" not in source


def test_uat_24_checks_ciphertext_at_rest_and_masked_authorized_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_recording_wait(monkeypatch)
    batch_no = "d" * 32
    custom_id = "d" * 24 + "0001"
    api = FakeHttp(
        [
            HttpResponse(200, {"batch_no": batch_no}),
            HttpResponse(200, {"content": "验证码******"}),
        ]
    )
    mock = FakeHttp(
        [HttpResponse(200, {"send_calls": [{"customId": custom_id, "content": "验证码246810"}]})]
    )
    probe = RecordingProbe(counts=[1])
    suite = UatSuite(
        api,
        mock,
        {"app-iam": "iam-key"},
        probe=cast(ComposeProbe, probe),
        run_id="fixed-run",
    )

    suite.case_24()

    batch_sql, batch_vars = probe.count_calls[0]
    assert batch_vars == {"batch_no": batch_no}
    assert "content='[encrypted]'" in batch_sql
    assert "display_content_enc IS NOT NULL" in batch_sql
    assert "octet_length(display_content_enc)>32" in batch_sql
    assert "content LIKE '%******%'" not in batch_sql

    unmasked_suite = UatSuite(
        FakeHttp(
            [
                HttpResponse(200, {"batch_no": batch_no}),
                HttpResponse(200, {"content": "验证码246810"}),
            ]
        ),
        FakeHttp(
            [
                HttpResponse(
                    200, {"send_calls": [{"customId": custom_id, "content": "验证码246810"}]}
                )
            ]
        ),
        {"app-iam": "iam-key"},
        probe=cast(ComposeProbe, RecordingProbe(counts=[1])),
        run_id="fixed-run",
    )
    with pytest.raises(UatFailure, match="UAT-24 persisted OTP was not masked"):
        unmasked_suite.case_24()


def test_compose_probe_uses_argv_variables_and_safe_scalar_counts(tmp_path: Path) -> None:
    runner = FakeRunner([b"cancelled\n", b"7\n"])
    probe = ComposeProbe(
        runner,
        compose_file=tmp_path / "compose.yml",
        repository_root=tmp_path,
    )

    assert probe.psql_value("SELECT :'batch_no'", batch_no="a" * 32) == "cancelled"
    assert probe.redis_int("quota:app:2:20260712") == 7
    assert all(call[:3] == ["docker", "compose", "-f"] for call in runner.calls)
    assert "batch_no=" + "a" * 32 not in runner.calls[0]
    assert runner.calls[0][-1] == "SELECT '" + "a" * 32 + "'"
    assert runner.calls[1][-8:] == [
        "exec",
        "-T",
        "redis-control",
        "sh",
        "-ec",
        (
            'exec redis-cli --user sms_control --askpass --raw GET "$1" '
            "< /run/secrets/redis_control_password"
        ),
        "sh",
        "quota:app:2:20260712",
    ]

    with pytest.raises(ValueError, match="invalid database probe variable"):
        probe.psql_value("SELECT 1", unsafe="line\nbreak")


def test_compose_probe_count_only_and_beat_stop_registers_start_first(
    tmp_path: Path,
) -> None:
    runner = FakeRunner([b"1\n", b"", b""])
    probe = ComposeProbe(
        runner,
        compose_file=tmp_path / "compose.yml",
        repository_root=tmp_path,
    )
    rollback = RollbackStack()

    assert probe.psql_count("SELECT count(*) FROM sms_batch") == 1
    with pytest.raises(ValueError, match="count-only"):
        probe.psql_count("SELECT content FROM sms_batch")

    probe.stop_beat(rollback)
    assert runner.calls[1][-2:] == ["stop", "beat"]
    assert rollback.restore() == ()
    assert runner.calls[2][-2:] == ["start", "beat"]


def test_callback_signature_verifier_rejects_stale_timestamp() -> None:
    secret = "memory-only-secret"
    raw_body = '{"event":"batch.finished"}'
    timestamp = "1000"
    signature = hmac.new(
        secret.encode(),
        f"{timestamp}.{raw_body}".encode(),
        hashlib.sha256,
    ).hexdigest()

    assert verify_callback_signature(
        secret,
        raw_body=raw_body,
        timestamp=timestamp,
        signature=signature,
        now_s=1300,
    )
    assert not verify_callback_signature(
        secret,
        raw_body=raw_body,
        timestamp=timestamp,
        signature=signature,
        now_s=1301,
    )


def test_heartbeat_case_waits_real_interval_without_mutating_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits = _install_recording_wait(monkeypatch)
    probe = RecordingProbe(counts=[3, 3, 4, 4, 4, 5])
    api = FakeHttp(
        [
            HttpResponse(200, {"token": "admin-token", "user": {"account_id": 1}}),
            HttpResponse(202, {}),
            HttpResponse(
                200, {"items": [{"id": 10, "detail": {"job_name": "dispatch_callbacks"}}]}
            ),
            HttpResponse(
                200, {"items": [{"id": 10, "detail": {"job_name": "dispatch_callbacks"}}]}
            ),
            HttpResponse(
                200,
                {
                    "items": [
                        {"id": 10, "detail": {"job_name": "dispatch_callbacks"}},
                        {"id": 11, "detail": {"job_name": "dispatch_callbacks"}},
                    ]
                },
            ),
            HttpResponse(200, [{"job_name": "dispatch_callbacks", "stalled": True}]),
            HttpResponse(202, {}),
            HttpResponse(
                200,
                [{"job_name": "dispatch_callbacks", "last_status": "success", "stalled": False}],
            ),
            HttpResponse(200, {"items": [{"object_id": "dispatch_callbacks"}]}),
        ]
    )
    suite = UatSuite(
        api,
        None,
        {},
        mock_password="synthetic-password",
        probe=cast(ComposeProbe, probe),
        run_id="fixed-run",
    )

    suite.case_27()

    login_payload = cast(dict[str, object], api.calls[0][1]["payload"])
    assert api.calls[0][0][:2] == ("POST", "/api/v1/web/auth/login")
    assert login_payload["provider_code"] == "ad"
    assert waits == [("27", 20, 0.5), ("27", 130, 1), ("27", 20, 0.5)]
    assert probe.executed == []
    assert probe.beat_events == ["stop", "start"]
    assert suite.rollback.restore() == ()
    assert probe.beat_events == ["stop", "start", "start"]


def test_role_update_uses_account_id_from_login_response() -> None:
    http = FakeHttp(
        [
            HttpResponse(
                200,
                {
                    "token": "operator-token",
                    "user": {
                        "account_id": 42,
                        "identity_id": 84,
                        "provider_code": "ad",
                        "username": "operator01",
                        "display_name": "Operator",
                        "dept": "Operations",
                        "role": "operator",
                    },
                },
            ),
            HttpResponse(200, {"token": "role-grant"}),
            HttpResponse(200, {}),
        ]
    )
    suite = UatSuite(http, None, {}, mock_password="synthetic-password")
    suite._tokens["admin01"] = "admin-token"

    suite.login("operator01")
    suite._set_role("approver", True)

    assert http.calls[2][0][:2] == (
        "PUT",
        "/api/v1/web/admin/users/42/role",
    )
    assert http.calls[2][1]["payload"] == {
        "role": "approver",
        "role_override": True,
    }
    assert http.calls[1][0][:2] == ("POST", "/api/v1/web/admin/step-up")
    assert http.calls[1][1]["payload"] == {
        "operation": "user_role_change", "target_id": "42",
        "parameters": {"role": "approver", "role_override": True},
        "password": "synthetic-password",
    }
    assert http.calls[2][1]["headers"] == {
        "Authorization": "Bearer admin-token", "X-Admin-Step-Up": "role-grant",
    }


def _callback_dead_case(
    monkeypatch: pytest.MonkeyPatch,
    fault: str = "",
) -> tuple[list[tuple[str, float, float]], FakeHttp]:
    max_polls = 8
    waits = _install_recording_wait(monkeypatch, max_polls=max_polls)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    fixed_now = 1_700_000_000
    monkeypatch.setattr(time, "time", lambda: float(fixed_now))
    batch_no = "f" * 32
    custom_id = "f" * 24 + "0001"
    event_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    receipts = [{"raw_body": "older unrelated history"}]
    for index in range(7):
        body = {
            "event": "batch.finished",
            "event_id": "other" if fault == "event" else event_id,
            "batch_no": "other" if fault == "batch" else batch_no,
            "total": 2 if fault == "snapshot" and index == 2 else 1,
        }
        raw_body = "invalid" if fault == "json" and index == 1 else json.dumps(body)
        ts = str(fixed_now - (301 if fault == "expired" and index == 0 else 6 - index))
        sig = hmac.new(b"cb-secret", f"{ts}.{raw_body}".encode(), hashlib.sha256).hexdigest()
        receipts.append({"raw_body": raw_body, "timestamp": ts, "signature": sig})
    if fault == "signature":
        receipts[4]["signature"] = "0" * 64
    if fault == "missing":
        receipts.pop(1)
    if fault == "extra":
        receipts.append(receipts[-1])
    if fault == "header":
        del receipts[5]["timestamp"]
    previous = {"id": 1, "detail": {"callback_task_id": 999, "app_id": 9}}
    matched = {"id": 2, "detail": {"callback_task_id": 77, "app_id": 9}}
    alerts = [previous] * max_polls if fault == "alert" else [previous, matched]
    task = {"id": 77, "batch_no": batch_no, "event_id": event_id}
    done = {**task, "status": "done", "last_http_code": 201 if fault == "manual" else 200}

    retry_responses: list[HttpResponse] = []
    for retry_count in range(1, 6):
        retry_responses.append(
            HttpResponse(
                200,
                {
                    "items": [
                        {"id": 999, "batch_no": batch_no, "retry_count": 0, "status": "dead"},
                        {
                            **task,
                            "retry_count": retry_count,
                            "status": "retrying",
                            "last_http_code": 400 if fault == "retry" and retry_count == 3 else 500,
                        },
                    ]
                },
            )
        )
        if retry_count < 5:
            retry_responses.append(HttpResponse(202, {}))

    api = FakeHttp(
        [
            HttpResponse(200, {"token": "app-grant"}),
            HttpResponse(200, {"id": 9, "api_key": "cb-key", "callback_secret": "cb-secret"}),
            HttpResponse(200, {"batch_no": batch_no}),
            HttpResponse(202, {}),
            HttpResponse(200, {"items": [{**task, "retry_count": 0, "status": "pending"}]}),
            HttpResponse(202, {}),
            *retry_responses,
            HttpResponse(202, {}),
            HttpResponse(
                200,
                {
                    "items": [
                        {"id": 999, "batch_no": batch_no, "status": "pending"},
                        {
                            **task,
                            "status": "dead",
                            "retry_count": 5,
                            "last_http_code": 400 if fault == "dead" else 500,
                        },
                    ]
                },
            ),
            *(HttpResponse(200, {"items": [alert]}) for alert in alerts),
            HttpResponse(200, {}),
            HttpResponse(202, {}),
            HttpResponse(200, {"items": [done]}),
        ]
    )
    mock = FakeHttp(
        [
            HttpResponse(
                200,
                {"callback_failures": 0, "callback_status": 500, "callback_count": 1},
            ),
            HttpResponse(200, {}),
            HttpResponse(200, {"send_calls": [{"customId": custom_id}]}),
            HttpResponse(200, {}),
            HttpResponse(
                200, {"callback_count": 6 if fault == "early" else 7, "callback_failures": 0}
            ),
            HttpResponse(200, receipts),
        ]
    )
    probe = RecordingProbe()
    suite = UatSuite(
        api,
        mock,
        {},
        mock_password="synthetic-password",
        probe=cast(ComposeProbe, probe),
        run_id="fixed-run",
    )
    suite._tokens["admin01"] = "admin-token"

    suite.case_20()
    return waits, api


def test_callback_dead_case_waits_for_alert_after_dead_state_is_visible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits, api = _callback_dead_case(monkeypatch)

    assert ("20-dead", 15, 0.25) in waits
    assert ("20-alert", 15, 0.25) in waits
    assert ("20-done", 15, 0.25) in waits
    alert_calls = [
        call for call in api.calls if str(call[0][1]).startswith("/api/v1/web/admin/alerts?")
    ]
    assert len(alert_calls) == 2


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("signature", "signature invalid"),
        ("expired", "signature invalid"),
        ("header", "signature fields missing"),
        ("json", "invalid JSON"),
        ("early", "automatic callback attempt count"),
        ("missing", "attempt count"),
        ("extra", "attempt count"),
        ("event", "event mismatch"),
        ("batch", "event mismatch"),
        ("snapshot", "snapshot changed"),
        ("retry", "retry result"),
        ("dead", "dead result"),
        ("manual", "manual retry result"),
        ("alert", "20-alert timeout"),
    ],
)
def test_callback_case_rejects_incomplete_or_unrelated_evidence(
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    reason: str,
) -> None:
    with pytest.raises(UatFailure, match=reason):
        _callback_dead_case(monkeypatch, fault)


def test_approval_expiration_case_waits_for_alert_after_expired_state_is_visible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits = _install_recording_wait(monkeypatch)
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    batch_no = "b" * 32
    api = FakeHttp(
        [
            config_rows("approval_threshold", "100"),
            config_rows("approval_threshold", "100"),
            HttpResponse(200, {"token": "config-grant"}),
            HttpResponse(200, []),
            HttpResponse(
                200,
                {"batch_no": batch_no, "status": "pending_approval", "quota_cost": 1},
            ),
            HttpResponse(202, {}),
            HttpResponse(200, {"status": "pending_approval"}),
            HttpResponse(200, {"status": "expired"}),
            HttpResponse(200, {"items": []}),
            HttpResponse(200, {"items": [{"detail": {"batch_no": batch_no}}]}),
        ]
    )
    probe = RecordingProbe(redis_values=[10, 10, 11, 11, 10])
    suite = UatSuite(
        api,
        None,
        {},
        probe=cast(ComposeProbe, probe),
        run_id="fixed-run",
    )
    suite._tokens.update({"admin01": "admin-token", "operator01": "operator-token"})
    monkeypatch.setattr(suite, "_wait_admission_ready_for_volume", lambda *_args: None)

    suite.case_12()

    assert slept == [6]
    assert waits == [
        ("12", 15, 0.25),
        ("12", 15, 0.5),
        ("12", 15, 0.25),
        ("12", 15, 0.25),
    ]
    assert len(probe.redis_keys) == 5


def test_scheduled_cancel_case_waits_for_durable_usage_release_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits = _install_recording_wait(monkeypatch)
    batch_no = "e" * 32
    api = FakeHttp(
        [
            HttpResponse(200, {"batch_no": batch_no, "status": "scheduled"}),
            HttpResponse(200, {}),
            HttpResponse(200, {"status": "cancelled"}),
        ]
    )
    probe = RecordingProbe(values=["2"], redis_values=[10, 11, 10])
    suite = UatSuite(
        api,
        None,
        {"app-oa": "oa-key"},
        probe=cast(ComposeProbe, probe),
        run_id="fixed-run",
    )

    suite.case_15()

    assert waits == [("15", 15, 0.25)]
    assert len(probe.redis_keys) == 3


def test_approval_threshold_does_not_send_before_admission_is_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = FakeHttp([])
    suite = UatSuite(http, None, {}, run_id="cold-approval")
    suite._tokens["operator01"] = "operator-token"

    def unavailable(_case_id: str) -> None:
        raise UatFailure("admission precondition unavailable")

    monkeypatch.setattr(suite, "_wait_admission_ready_for_volume", unavailable)
    with pytest.raises(UatFailure, match="admission precondition unavailable"):
        suite.case_11()
    assert not http.calls


@pytest.mark.parametrize(
    ("status", "code"),
    [(409, "STATE_CONFLICT"), (409, "OTHER_CONFLICT"), (200, None)],
)
def test_approval_case_requires_same_decision_to_conflict(
    monkeypatch: pytest.MonkeyPatch, status: int, code: str | None,
) -> None:
    batch = "a" * 32
    http = FakeHttp([
        HttpResponse(200, {"batch_no": batch, "status": "pending_approval"}),
        HttpResponse(200, {"items": [{"id": 19, "batch_no": batch, "generation": 2}]}),
        HttpResponse(200, {"token": "new", "user": {"account_id": 7}}),
        HttpResponse(403, {"code": "SELF_APPROVAL_DENIED"}),
        HttpResponse(200, {}),
        HttpResponse(status, {"code": code}),
    ])
    suite = UatSuite(http, None, {}, run_id="approval")
    suite._tokens.update({"operator01": "op", "admin01": "admin", "approver01": "approver"})
    monkeypatch.setattr(suite, "_wait_admission_ready_for_volume", lambda *_args: None)
    monkeypatch.setattr(suite, "_operator_role", lambda: ("operator", False))
    monkeypatch.setattr(suite, "_set_role", lambda *_args: None)
    if code == "STATE_CONFLICT":
        suite.case_11()
    else:
        with pytest.raises(UatFailure, match="expected HTTP 409"):
            suite.case_11()
    assert not http.responses
    assert http.calls[-1] == http.calls[-2]
    assert http.calls[-1][0] == ("POST", "/api/v1/web/approvals/19/decision")
    assert http.calls[-1][1]["payload"] == {
        "action": "approve", "reason": None, "expected_generation": 2,
    }


def test_billing_needs_fresh_admission_before_reading_quota(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """审批过期验收可能跨过 OPEN 的有效期，计费用例要独立检查大请求准入。"""
    api = FakeHttp([HttpResponse(200, {"est_segments": 3, "quota_cost": 300})])
    probe = RecordingProbe(values=["42"], redis_values=[8, 308])
    suite = UatSuite(
        api, None, {"app-oa": "oa-key"}, probe=cast(ComposeProbe, probe), run_id="billing"
    )

    def unavailable(case_id: str) -> None:
        assert case_id == "13"
        raise UatFailure("admission precondition unavailable")

    monkeypatch.setattr(suite, "_wait_admission_ready_for_volume", unavailable)
    with pytest.raises(UatFailure, match="admission precondition unavailable"):
        suite.case_13()
    assert not probe.redis_keys and not api.calls


@pytest.mark.parametrize(
    ("status", "quota_after", "error"),
    [
        (200, 308, None),
        (200, 307, "quota delta mismatch"),
        (503, 8, "expected HTTP 200, got 503"),
    ],
)
def test_billing_checks_single_large_request_after_refresh(
    monkeypatch: pytest.MonkeyPatch, status: int, quota_after: int, error: str | None
) -> None:
    """用独立应用刷新准入。实际计费请求只能发一次，失败与配额差异仍阻断验收。"""
    waits = _install_recording_wait(monkeypatch)
    ticks = iter([0.0, 5.2])
    probe = RecordingProbe(values=["ready", "ready", "ready", "42"], redis_values=[8, quota_after])
    api = FakeHttp(
        [HttpResponse(200, {}), HttpResponse(status, {"est_segments": 3, "quota_cost": 300})]
    )
    suite = UatSuite(
        api,
        None,
        {"app-iam": "iam-key", "app-oa": "oa-key"},
        probe=cast(ComposeProbe, probe),
        run_id="billing",
        clock=lambda: next(ticks),
    )
    if error:
        with pytest.raises(UatFailure, match=error):
            suite.case_13()
    else:
        suite.case_13()
    assert waits == [("13/admission", 75, 0.5)]
    assert len(api.calls) == 2
    refresh, billing = [cast(dict[str, object], call[1]["payload"]) for call in api.calls]
    assert refresh["category"] == "verify" and refresh["mobiles"] == [suite.phone(13, 900)]
    assert billing["category"] == "notice" and billing["content"] == "计" * 150
    mobiles = billing["mobiles"]
    assert isinstance(mobiles, list) and len(mobiles) == len(set(mobiles)) == 100
    assert len(probe.redis_keys) == (2 if status == 200 else 1)
    assert all(key.startswith("quota:app:42:") for key in probe.redis_keys)


@pytest.mark.parametrize(
    ("quota_values", "alert_items", "should_pass"),
    [
        ([10, 11, 10], [{"detail": {"batch_no": "b" * 32}}], True),
        ([10, 10], [{"detail": {"batch_no": "b" * 32}}], False),
        ([10, 11, 11], [{"detail": {"batch_no": "b" * 32}}], False),
        ([10, 11, 10], [], False),
    ],
)
def test_approval_expiration_case_requires_reserve_refund_and_alert(
    monkeypatch: pytest.MonkeyPatch,
    quota_values: list[int],
    alert_items: list[dict[str, object]],
    should_pass: bool,
) -> None:
    batch_no = "b" * 32
    http = FakeHttp(
        [
            config_rows("approval_threshold", "100"),
            config_rows("approval_threshold", "100"),
            HttpResponse(200, {"token": "config-grant"}),
            HttpResponse(200, []),
            HttpResponse(
                200,
                {
                    "batch_no": batch_no,
                    "status": "pending_approval",
                    "quota_cost": 1,
                },
            ),
            HttpResponse(202, {}),
            HttpResponse(200, {"status": "expired"}),
            HttpResponse(200, {"items": alert_items}),
        ]
    )
    probe = FakeQuotaProbe(quota_values)
    suite = UatSuite(http, None, {}, probe=probe, run_id="fixed-run")  # type: ignore[arg-type]
    suite._tokens.update({"admin01": "admin-token", "operator01": "operator-token"})
    monkeypatch.setattr(suite, "_wait_admission_ready_for_volume", lambda *_args, **_kwargs: None)

    def immediate_wait(
        case_id: str,
        predicate: object,
        **_bounds: object,
    ) -> object:
        value = predicate()  # type: ignore[operator]
        if value is None:
            raise UatFailure(f"UAT-{case_id} timeout")
        return value

    slept: list[float] = []
    monkeypatch.setattr(e2e_api, "wait_until", immediate_wait)
    monkeypatch.setattr(time, "sleep", slept.append)

    if should_pass:
        suite.case_12()
        assert slept == [6]
    else:
        with pytest.raises(UatFailure, match="UAT-12"):
            suite.case_12()


def test_retired_api_and_web_cases_exercise_negative_contracts() -> None:
    http = FakeHttp(
        [HttpResponse(400, {"code": "INVALID_PARAM"}) for _ in range(11)]
        + [HttpResponse(404, {}) for _ in range(3)]
    )
    suite = UatSuite(http, None, {"app-oa": "memory-key"}, run_id="fixed-run")
    suite._tokens["operator01"] = "synthetic-token"
    suite.case_08()
    suite.case_09()
    payload = http.calls[0][1]["payload"]
    assert isinstance(payload, dict) and payload["category"] == "market"
    assert http.calls[0][1]["headers"] == {"X-Api-Key": "memory-key"}
    assert [call[0][0] for call in http.calls[-3:]] == ["POST", "GET", "GET"]
    path = http.calls[-1][0][1]
    assert isinstance(path, str) and path.endswith("/invalid-file")
    fields: tuple[tuple[str, object], ...] = (
        ("category", "market"),
        ("is_test", True),
        ("is_test", False),
        ("consent_confirmed", True),
        ("import_id", "11111111-1111-4111-8111-111111111111"),
    )
    for index, (field, value) in enumerate(fields):
        for offset, route in enumerate(("messages/send", "billing/preview")):
            args, kwargs = http.calls[1 + 2 * index + offset]
            assert args[:2] == ("POST", f"/api/v1/web/{route}")
            body = kwargs["payload"]
            assert isinstance(body, dict) and body[field] == value
    assert not http.responses


def test_safe_stat_snapshot_roundtrip() -> None:
    stat = "2026-07-05|1|2|3|4|5;2026-07-06|6|7|8|9|10"

    assert e2e_api.parse_stat_snapshot(stat) == (
        ("2026-07-05", 1, 2, 3, 4, 5),
        ("2026-07-06", 6, 7, 8, 9, 10),
    )


def test_cleanup_http_rejects_silent_failure() -> None:
    suite = UatSuite(FakeHttp([HttpResponse(500, None)]), None, {})

    with pytest.raises(UatFailure, match="cleanup HTTP 500"):
        suite._cleanup_http("14", "DELETE", "/resource")


def test_run_emits_safe_per_case_progress(capsys: pytest.CaptureFixture[str]) -> None:
    suite = UatSuite.stub(run_id="fixed-run")
    suite.case_05 = lambda: None  # type: ignore[method-assign]

    assert suite.run(("05",)) == ["05"]
    assert json.loads(capsys.readouterr().out) == {"case": "05", "status": "success"}


def test_fault_barrier_waits_for_queued_batches_and_chunks_that_can_still_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits = _install_recording_wait(monkeypatch)
    probe = RecordingProbe(counts=[2, 0])
    suite = UatSuite(None, None, {}, probe=cast(ComposeProbe, probe), run_id="fixed-run")

    suite._wait_send_pipeline_idle("16")

    assert waits == [("16", 30, 0.5)]
    assert len(probe.count_calls) == 2
    barrier_sql, barrier_vars = probe.count_calls[0]
    assert barrier_vars == {}
    assert "FROM sms_batch b" in barrier_sql
    assert "b.status = 'queued'" in barrier_sql
    assert "c.batch_id = b.id" in barrier_sql
    expected_states = (
        "c.status IN ('pending','submitting','retrying',"
        "'split_capacity_blocked','failover_pending')"
    )
    assert expected_states in barrier_sql
    assert "b.status = 'sending'" not in barrier_sql


def test_volume_case_waits_for_open_or_expired_recovery_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits = _install_recording_wait(monkeypatch)
    ticks = iter([9.0, 10.0, 12.0, 16.0])
    api = FakeHttp(
        [
            HttpResponse(503, {"code": "DEPENDENCY_UNAVAILABLE"}),
            HttpResponse(200, {}),
        ]
    )
    probe = RecordingProbe(values=["wait", "wait", "ready", "ready", "ready", "ready"])
    suite = UatSuite(
        api,
        None,
        {"app-iam": "iam-key"},
        probe=cast(ComposeProbe, probe),
        run_id="fixed-run",
        clock=lambda: next(ticks),
    )

    suite._wait_admission_ready_for_volume("08")

    assert waits == [("08/admission", 75, 0.5)]
    open_sql, _ = probe.value_calls[0]
    assert "state='open' AND valid_until > now()" in open_sql
    assert "FROM send_admission_state WHERE scope='send'" in open_sql
    seed_sql, _ = probe.executed[0]
    assert "reason_code='recovery_hold'" in seed_sql
    assert "hold_until=now() - interval '1 second'" in seed_sql
    assert "hold_until IS NULL OR hold_until <= now()" not in seed_sql
    assert "send_admission_state.hold_until>now()" in seed_sql
    assert "send_admission_state.valid_until>now()" in seed_sql
    first_refresh = cast(dict[str, object], api.calls[0][1]["payload"])
    second_refresh = cast(dict[str, object], api.calls[1][1]["payload"])
    assert first_refresh["category"] == "verify"
    assert first_refresh["mobiles"] == [suite.phone(8, 900)]
    assert second_refresh["mobiles"] == [suite.phone(8, 901)]

    cold_26 = UatSuite(FakeHttp([]), None, {}, run_id="fixed-run")
    monkeypatch.setattr(
        cold_26,
        "_wait_admission_ready_for_volume",
        lambda case_id: (_ for _ in ()).throw(UatFailure(f"blocked-{case_id}")),
    )
    with pytest.raises(UatFailure, match="blocked-26"):
        cold_26.case_26()

    batch_18 = "1" * 32
    resent_18 = "2" * 32
    api_18 = FakeHttp(
        [
            HttpResponse(200, {"resumed_batches": 0, "paused_codes": []}),
            HttpResponse(200, {"realtime_code": None, "bulk_code": None}),
            HttpResponse(200, {"batch_no": batch_18}),
            HttpResponse(202, {}),
            HttpResponse(200, {"failed": 1}),
            HttpResponse(
                200,
                {
                    "batch_no": resent_18,
                    "resend_of": batch_18,
                    "accepted": 1,
                    "status": "queued",
                },
            ),
        ]
    )
    mock_18 = FakeHttp(
        [
            HttpResponse(200, {"send_calls": [{"customId": batch_18[:24] + "0001"}]}),
            HttpResponse(200, {"send_calls": [{"customId": resent_18[:24] + "0001"}]}),
            HttpResponse(200, {"send_calls": [{"customId": resent_18[:24] + "0001"}]}),
        ]
    )
    probe_18 = RecordingProbe(counts=[0], values=["2"], redis_values=[5, 6])
    suite_18 = UatSuite(
        api_18,
        mock_18,
        {"app-oa": "oa-key"},
        probe=cast(ComposeProbe, probe_18),
        run_id="fixed-run",
    )
    suite_18._tokens["admin01"] = "admin-token"
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        suite_18,
        "_wait_admission_ready_for_volume",
        lambda _case_id: (_ for _ in ()).throw(AssertionError("case_18 must not wait volume")),
    )
    suite_18.case_18()
    assert api_18.calls[0][0][:2] == ("POST", "/api/v1/web/admin/queue/resume?force=true")


def test_force_resume_cleanup_verifies_pause_codes_are_cleared() -> None:
    http = FakeHttp(
        [
            HttpResponse(200, {"resumed_batches": 1, "paused_codes": ["999"]}),
            HttpResponse(
                200,
                {
                    "realtime_code": None,
                    "bulk_code": None,
                    "balance": 5000,
                    "threshold": 10000,
                },
            ),
        ]
    )
    suite = UatSuite(http, None, {})
    suite._tokens["admin01"] = "safe-token"

    suite._force_resume_and_verify_unpaused("16")

    assert http.calls[0][0][:2] == ("POST", "/api/v1/web/admin/queue/resume?force=true")

    paused = FakeHttp(
        [
            HttpResponse(200, {"resumed_batches": 0, "paused_codes": ["999"]}),
            HttpResponse(
                200,
                {
                    "realtime_code": "999",
                    "bulk_code": None,
                    "balance": 5000,
                    "threshold": 10000,
                },
            ),
        ]
    )
    failed = UatSuite(paused, None, {})
    failed._tokens["admin01"] = "safe-token"
    with pytest.raises(UatFailure, match="queue pause cleanup failed"):
        failed._force_resume_and_verify_unpaused("16")


@pytest.mark.parametrize(
    "response",
    [HttpResponse(401, {"code": "STEP_UP_REQUIRED"}), HttpResponse(200, {})],
)
def test_role_uat_does_not_write_without_reauthentication_grant(response: HttpResponse) -> None:
    http = FakeHttp([response])
    suite = UatSuite(http, None, {}, mock_password="synthetic-password")
    suite._tokens["admin01"] = "admin-token"
    suite._account_ids["operator01"] = 42
    with pytest.raises(UatFailure) as failure:
        suite._set_role("approver", True)
    assert "synthetic-password" not in str(failure.value)
    assert len(http.calls) == 1
    assert http.calls[0][0][:2] == ("POST", "/api/v1/web/admin/step-up")


@pytest.mark.parametrize("path", ["/api/v1/web/auth/login", "/api/v1/web/admin/step-up"])
@pytest.mark.parametrize("delay", [15, 45, 300])
def test_authentication_uat_obeys_explicit_admission_retry(
    path: str, delay: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    busy = HttpResponse(429, {"code": "RATE_LIMITED", "detail": {
        "auth_admission_retry": True, "retry_after_seconds": delay,
    }})
    success = HttpResponse(200, {"token": "synthetic-token"})
    http = FakeHttp([busy, success])
    suite = UatSuite(http, None, {})
    delays: list[float] = []
    monkeypatch.setattr(e2e_api.time, "sleep", delays.append)
    assert suite._authentication_request(path, payload={}) == success
    assert delays == [delay]
    assert len(http.calls) == 2


@pytest.mark.parametrize("status,detail", [
    (401, {"auth_admission_retry": True, "retry_after_seconds": 1}),
    (429, None),
    (429, {"auth_admission_retry": False, "retry_after_seconds": 1}),
    (429, {"auth_admission_retry": True, "retry_after_seconds": 301}),
    (429, {"auth_admission_retry": True, "retry_after_seconds": True}),
])
def test_authentication_uat_never_retries_other_rejections(
    status: int, detail: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = HttpResponse(status, {"code": "RATE_LIMITED", "detail": detail})
    http = FakeHttp([response])
    suite = UatSuite(http, None, {})
    delays: list[float] = []
    monkeypatch.setattr(e2e_api.time, "sleep", delays.append)
    assert suite._authentication_request("/api/v1/web/auth/login", payload={}) == response
    assert delays == [] and len(http.calls) == 1


def test_authentication_uat_retry_budget_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    busy = HttpResponse(429, {"code": "RATE_LIMITED", "detail": {
        "auth_admission_retry": True, "retry_after_seconds": 150,
    }})
    http = FakeHttp([busy, busy, busy])
    suite = UatSuite(http, None, {})
    delays: list[float] = []
    monkeypatch.setattr(e2e_api.time, "sleep", delays.append)
    assert suite._authentication_request("/api/v1/web/auth/login", payload={}) == busy
    assert delays == [150, 150] and len(http.calls) == 3


def test_cleanup_reports_only_http_status_and_never_error_payload() -> None:
    rollback = RollbackStack()

    def http_failure() -> None:
        raise UatFailure("UAT admin write reauthentication returned HTTP 429 private-response")

    def unknown_failure() -> None:
        raise RuntimeError("private-secret-response")

    rollback.defer(http_failure)
    rollback.defer(unknown_failure)
    assert rollback.restore() == ("RuntimeError", "UatFailure:HTTP_429")
    assert rollback.restore() == ()


@pytest.mark.parametrize("nonce", [
    "13800138000140008000000000000000",
    "13800138000240008000000000000000",
])
def test_web_send_fixture_biz_id_cannot_collide_with_phone_detection(
    nonce: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from uuid import UUID

    from app.core.sensitive_text import reject_phone_business_id

    http = FakeHttp([HttpResponse(200, {})])
    suite = UatSuite(http, None, {}, run_id="fixed-run")
    suite._tokens["operator01"] = "synthetic-token"
    monkeypatch.setattr(e2e_api, "uuid4", lambda: UUID(hex=nonce))
    suite.web_send(
        category="notice", mobiles=[suite.phone(9, 0)], content="合成内容",
    )
    payload = http.calls[0][1]["payload"]
    assert isinstance(payload, dict)
    assert len(payload["biz_id"]) <= 32
    reject_phone_business_id(payload["biz_id"], field_name="biz_id")


def test_volume_refreshes_short_open_before_waiting_for_process_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """快到期的 OPEN 先走普通发送刷新，不能先等缓存、写入 hold 或跳过末次复查。"""
    waits = _install_recording_wait(monkeypatch)
    ticks = iter([0.0, 0.5, 1.0, 4.0, 6.2])
    api = FakeHttp([HttpResponse(200, {}), HttpResponse(200, {})])
    probe = RecordingProbe(values=["short", "short", "ready", "ready", "short", "ready"])
    suite = UatSuite(
        api,
        None,
        {"app-iam": "iam-key"},
        probe=cast(ComposeProbe, probe),
        run_id="fixed-run",
        clock=lambda: next(ticks),
    )
    suite._wait_admission_ready_for_volume("12")
    assert waits == [("12/admission", 75, 0.5)]
    assert not probe.executed
    assert len(probe.value_calls) == 6
    assert "valid_until > now() + interval '8 seconds'" in probe.value_calls[0][0]
    assert len(api.calls) == 2
    for index, call in enumerate(api.calls):
        request = cast(dict[str, object], call[1]["payload"])
        assert request["category"] == "verify"
        assert request["mobiles"] == [suite.phone(12, 900 + index)]


def test_volume_recheck_uses_a_fresh_probe_in_the_same_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UAT-26 管理写入后再次预热，不能拿到上次探针的幂等回放。"""
    waits = _install_recording_wait(monkeypatch)
    ticks = iter([0.0, 5.2, 12.0, 17.2, 20.0, 25.2])
    probe = RecordingProbe(values=["ready", "short", "ready"] * 3)
    api = FakeHttp([HttpResponse(200, {}) for _ in range(3)])
    suite = UatSuite(
        api,
        None,
        {"app-iam": "iam-key"},
        probe=cast(ComposeProbe, probe),
        clock=lambda: next(ticks),
    )
    for case in ("26", "26", "13"):
        suite._wait_admission_ready_for_volume(case)

    assert waits == [("26/admission", 75, 0.5)] * 2 + [("13/admission", 75, 0.5)]
    requests = [cast(dict[str, object], call[1]["payload"]) for call in api.calls]
    assert len({body["biz_id"] for body in requests}) == 3
    assert [body["mobiles"] for body in requests] == [
        [suite.phone(26, 900)],
        [suite.phone(26, 901)],
        [suite.phone(13, 900)],
    ]
    assert not probe.executed and not probe.values


def test_volume_does_not_rewrite_or_refresh_active_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实保持期内只读。不得用热启动覆盖期限，也不能用探针不断续租旧的降级快照。"""
    waits = _install_recording_wait(monkeypatch)
    api = FakeHttp([])
    probe = RecordingProbe(values=["hold"] * 9)
    suite = UatSuite(api, None, {"app-iam": "iam-key"}, probe=cast(ComposeProbe, probe))

    with pytest.raises(UatFailure, match="UAT-13/admission timeout"):
        suite.case_13()
    assert waits == [("13/admission", 75, 0.5)]
    assert not probe.executed and not api.calls and not probe.redis_keys
    assert "hold_until > now()" in probe.value_calls[0][0]


def test_volume_restarts_open_window_after_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_recording_wait(monkeypatch)
    ticks = iter([0.0, 4.0, 54.0, 60.5, 61.5, 65.0, 67.0])
    probe = RecordingProbe(
        values=["ready", "hold", "hold", "wait", "ready", "ready", "short", "ready"]
    )
    api = FakeHttp([HttpResponse(503, {}), HttpResponse(200, {})])
    suite = UatSuite(
        api,
        None,
        {"app-iam": "iam-key"},
        probe=cast(ComposeProbe, probe),
        clock=lambda: next(ticks),
    )
    suite._wait_admission_ready_for_volume("13")
    assert not probe.values and not probe.executed and not api.responses
    assert len(api.calls) == 2


def test_volume_does_not_accept_successful_probe_without_fresh_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_recording_wait(monkeypatch, max_polls=3)
    ticks = iter([0.0, 5.2, 5.8])
    probe = RecordingProbe(values=["ready", "short", "hold", "hold"])
    api = FakeHttp([HttpResponse(200, {})])
    suite = UatSuite(
        api,
        None,
        {"app-iam": "iam-key"},
        probe=cast(ComposeProbe, probe),
        clock=lambda: next(ticks),
    )
    with pytest.raises(UatFailure, match="UAT-13/admission timeout"):
        suite.case_13()
    assert len(api.calls) == 1 and not probe.redis_keys and not probe.executed


def test_volume_failed_final_read_invalidates_the_previous_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """末次复查时已回到保持期，再看到 OPEN 时不能沿用上一次的缓存计时。"""
    _install_recording_wait(monkeypatch, max_polls=3)
    ticks = iter([0.0, 5.2, 10.4])
    probe = RecordingProbe(values=["ready", "short", "hold", "ready", "ready"])
    api = FakeHttp([HttpResponse(200, {}), HttpResponse(200, {})])
    suite = UatSuite(
        api,
        None,
        {"app-iam": "iam-key"},
        probe=cast(ComposeProbe, probe),
        clock=lambda: next(ticks),
    )
    with pytest.raises(UatFailure, match="UAT-13/admission timeout"):
        suite._wait_admission_ready_for_volume("13")
    assert len(api.calls) == 1 and not probe.executed


def test_volume_limits_probes_while_admission_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """按最短轮询周期等待整个窗口也不能用尽专用号码范围或放过大请求。"""
    _install_recording_wait(monkeypatch, max_polls=150)
    ticks = iter(i * 0.5 for i in range(150))
    probe = RecordingProbe(values=["wait"] * 151)
    api = FakeHttp([HttpResponse(503, {})] * 150)
    suite = UatSuite(
        api,
        None,
        {"app-iam": "iam-key"},
        probe=cast(ComposeProbe, probe),
        clock=lambda: next(ticks),
    )
    with pytest.raises(UatFailure, match="UAT-13/admission timeout"):
        suite.case_13()
    assert 1 <= len(api.calls) <= 15 and len(probe.executed) == 1 and not probe.redis_keys
    for i, (_, kwargs) in enumerate(api.calls):
        request = cast(dict[str, object], kwargs["payload"])
        assert request["category"] == "verify" and request["mobiles"] == [suite.phone(13, 900 + i)]


@pytest.mark.parametrize(
    ("alert_counts", "expected_failure"),
    [
        ([0, 1, 1], None),
        ([1], "below threshold"),
        ([0, 0], "missing"),
        ([0, 1, 2], "not deduplicated"),
    ],
)
def test_anomaly_uat_isolates_repeat_runs_and_checks_both_limits(
    monkeypatch: pytest.MonkeyPatch,
    alert_counts: list[int],
    expected_failure: str | None,
) -> None:
    """保留历史同日告警时也必须验证新应用的阈值、去重和失败回滚。"""
    _install_recording_wait(monkeypatch)
    counts = [n for i, hits in enumerate(alert_counts) for n in (i, i + 1, hits)]
    probe = RecordingProbe(counts=counts, redis_values=[0, 499, 500])
    old = {"id": 40, "detail": {"app_id": 1, "category": "verify"}}
    fresh = {
        "id": 41,
        "level": "crit",
        "channels": "log-sink",
        "title": "验证码发送量异常",
        "detail": {
            "app_id": 17,
            "category": "verify",
            "recommendation": "核查来源，必要时停用",
            "current_total": 500,
            "baseline_days": 7,
        },
    }
    sizes = [499] if len(alert_counts) == 1 else [499, 1]
    batches = [str(i + 1) * 32 for i in range(len(sizes))]
    api = FakeHttp(
        [
            HttpResponse(200, {"accepted": n, "status": "scheduled", "batch_no": batch})
            for n, batch in zip(sizes, batches, strict=True)
        ]
        + [HttpResponse(200, {}) for _ in sizes]
    )
    ticks = iter([0.0, 60.0])
    suite = UatSuite(
        api, None, {}, probe=cast(ComposeProbe, probe), run_id="fixed-run",
        clock=lambda: next(ticks),
    )
    disabled: list[int] = []
    checks: list[str] = []

    class Writes:
        def create_app(self, payload: dict[str, object]) -> HttpResponse:
            assert payload["name"] == "uat-anomaly-fixed-run"
            assert payload["allowed_categories"] == ["verify"]
            return HttpResponse(200, {"id": 17, "api_key": "synthetic-key"})

    monkeypatch.setattr(suite, "_admin_writes", Writes)
    monkeypatch.setattr(suite, "_disable_app", lambda _case, app: disabled.append(app))
    monkeypatch.setattr(suite, "_wait_admission_ready_for_volume", checks.append)
    config = {"anomaly_enabled": "true", "anomaly_multiplier": "5", "anomaly_min_total": "500"}
    writes: list[tuple[str, str]] = []
    monkeypatch.setattr(suite, "_config_values", lambda: config)
    monkeypatch.setattr(suite, "_put_config", lambda k, v: writes.append((k, v)))
    monkeypatch.setattr(suite, "_trigger_job", lambda *_args: None)
    monkeypatch.setattr(suite, "_alerts", lambda *_args: [fresh, old])
    if expected_failure:
        with pytest.raises(UatFailure, match=expected_failure):
            suite.case_26()
    else:
        suite.case_26()
    assert suite.rollback.restore() == ()
    assert disabled == [17]
    assert checks == ["26", "26"]
    assert writes == [("anomaly_multiplier", "3"), ("anomaly_multiplier", "5")]
    assert len(probe.executed) == 2
    assert probe.executed[0][0].startswith("INSERT INTO stat_daily")
    assert probe.executed[1][0].startswith("DELETE FROM stat_daily")
    assert probe.executed[0][1] == probe.executed[1][1]
    assert probe.executed[0][1]["app_id"] == "17"
    assert all(":app:17:verify:" in k for k in probe.redis_keys)
    assert all(v.get("app_id") == "17" for q, v in probe.count_calls if "alert_log" in q)
    assert all(call[1]["headers"] == {"X-Api-Key": "synthetic-key"} for call in api.calls)
    submitted = [cast(dict[str, list[str]], c[1]["payload"]) for c in api.calls[: len(sizes)]]
    assert [len(p["mobiles"]) for p in submitted] == sizes
    assert len({v for p in submitted for v in p["mobiles"]}) == sum(sizes)
    assert [c[0][1] for c in api.calls[len(sizes) :]] == [
        f"/api/v1/messages/batches/{batch}/cancel" for batch in reversed(batches)
    ]
