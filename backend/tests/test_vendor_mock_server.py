from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.vendor.mock_server as mock_module
from app.vendor.mock_catalog import FileCatalogStore

AUTH = {"secretName": "dev-name", "secretKey": "dev-key"}


@pytest.fixture(autouse=True)
def reset_mock() -> None:
    with TestClient(mock_module.app) as client:
        assert client.post(
            "/_mock/state",
            json={"reset": True, "reset_catalog": True},
        ).status_code == 200


def post(client: TestClient, path: str, payload: dict[str, Any] | None = None) -> Any:
    response = client.post(path, json=AUTH | (payload or {}))
    assert response.status_code == 200
    return response.json()


def test_send_generates_reports_after_two_seconds_and_pull_consumes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [100.0]
    monkeypatch.setattr(mock_module, "monotonic", lambda: now[0])
    with TestClient(mock_module.app) as client:
        sent = post(
            client,
            "/Sms/Api/Send",
            {
                "mobile": "13800138000,19900001234,19910001234",
                "content": "测试内容",
                "templateId": "",
                "extCode": "",
                "signName": "",
                "timing": "",
                "customId": "custom-1",
            },
        )
        assert sent == {"code": 0, "msg": None, "data": "1"}
        assert post(client, "/Sms/Api/GetReport")["data"] == []

        now[0] += 2.0
        reports = post(client, "/Sms/Api/GetReport")["data"]
        assert [(item["phone"], item["reportStatus"]) for item in reports] == [
            ("13800138000", 1),
            ("19900001234", 2),
        ]
        assert all(item["customId"] == "custom-1" for item in reports)
        assert post(client, "/Sms/Api/GetReport")["data"] == []


@pytest.mark.asyncio
async def test_send_finishes_after_client_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    original_sleep = mock_module.asyncio.sleep

    async def marked_sleep(seconds: float) -> None:
        started.set()
        await original_sleep(seconds)

    monkeypatch.setattr(mock_module.asyncio, "sleep", marked_sleep)
    mock_module.STATE.reset()
    mock_module.STATE.send_latency_ms = 40
    payload = {
        "mobile": "13800138000",
        "content": "超时验收",
        "customId": "timeout-1",
    }

    async def cancelled_client() -> None:
        await mock_module.send(payload)

    task = asyncio.create_task(cancelled_client())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.08)
    assert [item["customId"] for item in mock_module.STATE.send_calls] == ["timeout-1"]
    assert [item["customId"] for item in mock_module.STATE.pending_reports] == ["timeout-1"]


def test_error_balance_and_latency_are_deterministically_injected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    with TestClient(mock_module.app) as client:
        client.post(
            "/_mock/state",
            json={"next_send_code": 5002, "times": 1, "balance": 4321, "latency_ms": 25},
        )
        payload = {
            "mobile": "13800138000",
            "content": "验证码123456",
            "customId": "x",
        }
        assert post(client, "/Sms/Api/Send", payload)["code"] == 5002
        assert post(client, "/Sms/Api/Send", payload)["code"] == 0
        assert post(client, "/Sms/Api/GetBalance")["data"] == 4321
        assert sleeps == [0.025, 0.025, 0.025]

        state = client.get("/_mock/state").json()
        assert state["send_calls"][0]["mobile"] == "138****8000"
        assert state["send_calls"][0]["content"] == "验证码123456"
        assert "13800138000" not in str(state)


def test_enqueue_pull_requeue_and_phone_validation() -> None:
    with TestClient(mock_module.app) as client:
        injected = {
            "taskId": "legacy-1",
            "customId": "legacy-x",
            "phone": "13800138000",
            "reportStatus": 1,
        }
        assert client.post("/_mock/state", json={"enqueue_report": injected}).status_code == 200
        first = post(client, "/Sms/Api/GetReport")["data"]
        assert first[0]["taskId"] == "legacy-1"
        client.post("/_mock/state", json={"requeue_reports": True})
        assert post(client, "/Sms/Api/GetReport")["data"][0]["customId"] == "legacy-x"

        reply = {
            "taskId": "1",
            "customId": "x",
            "phone": "13900139000",
            "contents": "TD",
        }
        assert client.post("/_mock/state", json={"enqueue_reply": reply}).status_code == 200
        assert post(client, "/Sms/Api/GetReply")["data"][0]["contents"] == "TD"
        assert post(client, "/Sms/Api/GetReply")["data"] == []
        assert (
            client.post(
                "/_mock/state",
                json={"enqueue_report": injected | {"phone": "not-phone"}},
            ).status_code
            == 422
        )


def test_template_sign_and_state_endpoints_follow_contract() -> None:
    with TestClient(mock_module.app) as client:
        template_id = post(
            client,
            "/Sms/Api/BindTemplate",
            {"templateContent": "验证码{s6}"},
        )["data"]
        sign_id = post(client, "/Sms/Api/BindSign", {"signName": "【青鸾】"})["data"]
        template_state = post(
            client,
            "/Sms/Api/GetTemplateState",
            {"templateIds": [template_id]},
        )["data"]
        sign_state = post(client, "/Sms/Api/GetSignState", {"signIds": [sign_id]})["data"]
        assert template_state == [{"id": template_id, "checkType": 1, "checkRemark": None}]
        assert sign_state == [{"id": sign_id, "checkType": 1, "checkRemark": None}]
        assert client.get("/_mock/state").json()["template_contents"] == ["验证码{s6}"]


def test_review_override_is_scoped_temporary_and_reversible() -> None:
    with TestClient(mock_module.app) as client:
        template = post(client, "/Sms/Api/BindTemplate", {"templateContent": "任务已完成"})["data"]
        sign = post(client, "/Sms/Api/BindSign", {"signName": "【青鸾】"})["data"]
        assert template == sign  # 同号不同资源不得串状态。
        control = "/_mock/state"

        def states() -> list[dict[str, Any]]:
            return [
                post(client, f"/Sms/Api/Get{kind}State", {f"{kind.lower()}Ids": [item]})["data"][0]
                for kind, item in (("Template", template), ("Sign", sign))
            ]

        def review(kind: str, code: int) -> None:
            payload = {"review": {"kind": kind, "id": sign, "checkType": code}}
            assert client.post(control, json=payload).status_code == 200

        catalog = client.get(control).json()["catalog"]
        review("template", 2)
        review("sign", 0)
        rejected, pending = states()
        assert rejected["checkType"] == 2 and rejected["checkRemark"]
        assert pending == {"id": sign, "checkType": 0, "checkRemark": None}
        review("template", 1)
        assert states()[0] == {"id": template, "checkType": 1, "checkRemark": None}
        review("sign", 2)
        assert states()[1]["checkType"] == 2
        assert client.post(control, json={"reset": True}).status_code == 200
        assert all(row["checkType"] == 1 and row["checkRemark"] is None for row in states())
        assert client.get(control).json()["catalog"] == catalog


def test_review_rejects_unknown_id_and_invalid_input_before_any_reset() -> None:
    with TestClient(mock_module.app) as client:
        endpoint = "/_mock/state"
        assert client.post(endpoint, json={"balance": 37}).status_code == 200
        valid = {"kind": "sign", "id": 1, "checkType": 2}
        assert client.post(endpoint, json={"review": valid}).status_code == 404
        for invalid in (
            {"id": True},
            {"checkType": False},
            {"checkType": 3},
            {"kind": "other"},
            {"checkRemark": "x"},
        ):
            assert client.post(endpoint, json={"review": valid | invalid}).status_code == 422
        assert client.post(endpoint, json={"review": valid, "reset": True}).status_code == 422
        assert client.get(endpoint).json()["balance"] == 37


def test_callback_sink_fails_n_times_then_records_success() -> None:
    with TestClient(mock_module.app) as client:
        client.post("/_mock/state", json={"callback_failures": 2, "callback_status": 503})
        headers = {"X-Sms-Signature": "abc", "X-Sms-Timestamp": "123"}
        statuses = [
            client.post(
                "/_mock/callback",
                content=b'{"event":"delivered"}',
                headers=headers,
            ).status_code
            for _ in range(3)
        ]
        assert statuses == [503, 503, 200]
        callbacks = client.get("/_mock/callbacks").json()
        assert len(callbacks) == 3
        assert callbacks[0]["raw_body"] == '{"event":"delivered"}'
        assert callbacks[0]["signature"] == "abc"
        assert client.delete("/_mock/callbacks").status_code == 200
        assert client.get("/_mock/callbacks").json() == []


def test_mock_control_restores_faults_and_retains_prior_callback_prefix() -> None:
    with TestClient(mock_module.app) as client:
        assert (
            client.post(
                "/_mock/state",
                json={"next_send_code": 999, "times": 3, "callback_failures": 2},
            ).status_code
            == 200
        )
        headers = {"X-Sms-Signature": "safe", "X-Sms-Timestamp": "123"}
        for _ in range(2):
            client.post("/_mock/callback", content=b"{}", headers=headers)

        state = client.get("/_mock/state").json()
        assert state["callback_failures"] == 0
        assert state["callback_status"] == 500
        assert state["callback_count"] == 2

        restored = client.post(
            "/_mock/state",
            json={
                "clear_send_error": True,
                "callback_failures": 0,
                "callback_status": 503,
                "retain_callback_count": 1,
            },
        )
        assert restored.status_code == 200
        state = restored.json()
        assert state["next_send_code"] is None and state["next_send_times"] == 0
        assert state["callback_status"] == 503 and state["callback_count"] == 1
        assert len(client.get("/_mock/callbacks").json()) == 1
        assert client.post("/_mock/state", json={"retain_callback_count": 2}).status_code == 422


def test_send_latency_does_not_delay_consuming_report_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    with TestClient(mock_module.app) as client:
        assert client.post("/_mock/state", json={"send_latency_ms": 12_000}).status_code == 200
        assert client.get("/_mock/state").json()["send_latency_ms"] == 12_000
        post(client, "/Sms/Api/Send", {"mobile": "13800138000", "content": "test"})
        assert sleeps == [12.0]
        post(client, "/Sms/Api/GetReport")
        post(client, "/Sms/Api/GetReply")
        assert sleeps == [12.0]
        assert client.post("/_mock/state", json={"send_latency_ms": -1}).status_code == 422
        assert client.post("/_mock/state", json={"send_latency_ms": 60_001}).status_code == 422
        assert client.post("/_mock/state", json={"reset": True}).status_code == 200
        assert client.get("/_mock/state").json()["send_latency_ms"] == 0


def test_mock_state_response_hides_catalog_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "catalog.json"
    path.write_text("{", encoding="utf-8")
    monkeypatch.setattr(mock_module, "STATE", mock_module.MockState(FileCatalogStore(path)))
    with TestClient(mock_module.app) as client:
        listed = client.get("/_mock/state")
        refused = client.post("/_mock/state", json={"reset_catalog": True})
    body = listed.text
    assert listed.status_code == 200
    assert listed.json()["catalog"]["status"] == "invalid"
    assert listed.json()["catalog"]["error"] == "Mock 目录无效"
    assert "Traceback" not in body
    assert "JSONDecodeError" not in body
    assert "无法读取" not in body
    assert str(path) not in body
    assert refused.status_code == 409
    assert refused.json()["detail"] == "Mock 目录无效"
    assert "Traceback" not in refused.text
    assert str(path) not in refused.text
