"""验证码强制隔离、模板类别与付费请求的封闭边界。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.services.billing import calculate_segments
from app.services.notify.config import Template
from app.services.notify.contracts import NotifySend
from app.services.pipeline.acceptance import prepare_otp
from app.services.template import otp_slot
from tests.integration.test_notify_orders_postgres import payload


def verification() -> dict:
    result = payload(
        category="verify",
        lane="realtime",
        otp_expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
    )
    result["auth_envelope"]["service_targets"][0]["channel_coords"] = {"sms": "1" + "2" * 10}
    result["strategy"].update(ordered_channels=["sms"], allow_sms=True, max_sms_segments=1)
    result["content_spec"].update(template_kind="sms_v1", variables={"otp_code": "583279"})
    return result


def test_otp_deadline_rejects_normalized_invalid_offset() -> None:
    plan = verification()
    plan["expires_at"] = "2028-01-01T10:00:00+05:45"
    plan["otp_expires_at"] = "2028-01-01T09:59:59.123456+05:45"
    assert NotifySend.model_validate(plan).otp_expires_at == plan["otp_expires_at"]
    plan["otp_expires_at"] = "2028-01-01T09:59:59.123456+05:60"
    with pytest.raises(ValidationError):
        NotifySend.model_validate(plan)


@pytest.mark.parametrize("length", range(4, 9))
@pytest.mark.parametrize("n", [1, 55, 61, 62, 63, 66, 67, 68, 70, 129, 131, 133, 385])
def test_render_before_mask_and_charge(length: int, n: int) -> None:
    code = "0" * length
    source = "文" * n + "{1}后"
    sign = "【样】"
    result = prepare_otp(source, 8, code, sign)
    assert result.persisted_content == "文" * n + "*" * length + "后"
    assert result.send_content == "文" * n + code + "后"
    assert result.segments == calculate_segments(sign + result.send_content)
    assert code not in result.persisted_content


@pytest.mark.parametrize(
    "value",
    [
        "",
        "000",
        "123456789",
        "１２３４",
        "１２345",
        "٣٤٥٦",
        " 1234",
        "12 34",
        "1-234",
        "0000\n",
        None,
        1234,
        True,
        {},
    ],
)
def test_otp_invalid_input(value: object) -> None:
    body = verification()
    body["content_spec"]["variables"]["otp_code"] = value
    with pytest.raises(ValidationError):
        NotifySend.model_validate(body)
    with pytest.raises(ValueError):
        otp_slot(body["content_spec"]["variables"])


@pytest.mark.parametrize(
    "target",
    [
        "1" + "2" * 9,
        "+86" + "1" + "2" * 10,
        "1" + "２" * 10,
        "0" * 11,
        "1" * 12,
        "1" * 11 + "\n",
        {"sms": "x"},
        None,
    ],
    ids=(
        "short",
        "country-prefix",
        "full-width",
        "bad-prefix",
        "long",
        "trailing-newline",
        "mapping",
        "null",
    ),
)
def test_exact_target(target: object) -> None:
    body = verification()
    body["auth_envelope"]["service_targets"][0]["channel_coords"]["sms"] = target
    with pytest.raises(ValidationError):
        NotifySend.model_validate(body)


@pytest.mark.parametrize(
    "source,sign",
    [("{1}{1}", "【签】"), ("1234{1}", "【签】"), ("缺失", "【签】"), ("{1}", "【签1234】")],
)
def test_ambiguous_slot_denied(source: str, sign: str) -> None:
    with pytest.raises(ValueError):
        prepare_otp(source, 8, "1234", sign)


@pytest.mark.parametrize(
    "bad",
    [
        "lane",
        "category",
        "otp_expires_at",
        "late",
        "biz_id",
        "double",
        "raw",
        "var",
        "mode",
        "max",
        "key",
        "cost",
    ],
)
def test_cannot_expand_verify(bad: str) -> None:
    body = verification()
    clean = NotifySend.model_validate(body)
    assert "583279" not in repr(clean) and "2" * 10 not in repr(clean)
    if bad == "lane":
        body["lane"] = "bulk"
    if bad == "category":
        body["category"] = "notice"
    if bad == "otp_expires_at":
        body["otp_expires_at"] = None
    if bad == "late":
        body["otp_expires_at"] = (datetime.now(UTC) + timedelta(hours=3)).isoformat()
    if bad == "biz_id":
        body["biz_id"] = "tag-583279"
    if bad == "double":
        body["auth_envelope"]["service_targets"][0]["channel_coords"]["wecom_app"] = "user"
    if bad == "raw":
        body["content_spec"]["content"] = "任意正文"
    if bad == "var":
        body["content_spec"]["variables"]["dup"] = "test"
    if bad == "mode":
        body["strategy"]["mode"] = "fallback"
    if bad == "max":
        body["strategy"]["max_sms_segments"] = False
    if bad == "key":
        body["strategy"]["allow_sms"] = 1
    if bad == "cost":
        body["strategy"]["max_sms_segments"] = 0
    with pytest.raises(ValidationError):
        NotifySend.model_validate(body)


@pytest.mark.parametrize(
    "field,value",
    [("name", "code"), ("source", "text"), ("max_len", 9), ("max_len", 3), ("pos", 2)],
)
def test_template_reject_another_slot(field: str, value: object) -> None:
    spec = {
        "op": "template.create",
        "app_id": 1,
        "channel": "sms",
        "category": "verify",
        "sign_id": 2,
        "template_id": 4,
        "version": 1,
        "variables": [{"name": "otp_code", "source": "host_injected", "pos": 1, "max_len": 8}],
    }
    assert Template.model_validate(spec).kind == "sms_v1"
    spec["variables"][0][field] = value
    with pytest.raises(ValidationError):
        Template.model_validate(spec)
