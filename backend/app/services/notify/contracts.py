"""REST 与工具共用输入。每种目标仅可表达一个收件人，引用不承担寻址。"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, ValidationInfo, field_validator, model_validator

from app.core.errors import ApiError
from app.core.sensitive_text import PHONE_IN_TEXT
from app.notify.plan import normalized
from app.services.notify.config import Id, Lane, Name, Strict, Version


def invalid() -> ApiError:
    return ApiError(422, "VALIDATION_ERROR", "通知请求不符合约定", None)


def _opaque(value: str) -> str:
    if PHONE_IN_TEXT.search(value) or re.search(r"1[0-9]{10}|ql2_(svc|agt)_", value, re.I):
        raise ValueError("unsafe reference")
    return value


Reference = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:-]{1,64}$"), AfterValidator(_opaque)]
Parameter = Annotated[str, Field(min_length=1, max_length=256)]
OrderNumber = Annotated[str, Field(pattern=r"^[a-z0-9]{32}$")]


class NotifyCoordinates(Strict):
    wecom_app: str = Field(pattern=r"^[A-Za-z0-9_@.-]{1,64}$", repr=False)

    @field_validator("wecom_app")
    @classmethod
    def single(cls, value: str) -> str:
        if value.startswith("@") or "@" in value or value.lower() == "all":
            raise ValueError("only individual users")
        return value


class NotifyTarget(Strict):
    recipient_ref: Reference
    channel_coords: NotifyCoordinates = Field(repr=False)


class NotifyService(Strict):
    mode: Literal["service_direct"]
    intent_id: Reference
    service_targets: list[NotifyTarget] = Field(min_length=1, max_length=1, repr=False)


class NotifyStrategy(Strict):
    mode: Literal["single"]
    ordered_channels: list[Literal["wecom_app"]] = Field(min_length=1, max_length=1)
    allow_sms: Literal[False]
    max_sms_segments: Literal[0]

    @field_validator("allow_sms", "max_sms_segments", mode="before")
    @classmethod
    def no_coercion(cls, value: object, info: ValidationInfo) -> object:
        if type(value) is not (bool if info.field_name == "allow_sms" else int):
            raise ValueError("ambiguous limit")
        return value


class NotifyContent(Strict):
    kind: Literal["template"]
    template_kind: Literal["group_v2"]
    template_id: Id
    template_version: Version
    variables: dict[Name, Parameter] = Field(max_length=16, repr=False)


class NotifyPreview(Strict):
    auth_envelope: NotifyService
    incident_ref: Reference | None = None
    category: Literal["notice"]
    lane: Lane
    strategy: NotifyStrategy
    content_spec: NotifyContent
    expires_at: str = Field(
        pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})$",
        max_length=32,
    )
    otp_expires_at: None = None

    @model_validator(mode="before")
    @classmethod
    def canonical(cls, value: object) -> object:
        return normalized(value)

    @field_validator("expires_at")
    @classmethod
    def expiry(cls, value: str) -> str:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None or not 2000 <= dt.year <= 9998:
            raise ValueError("invalid timestamp")
        return value


class NotifySend(NotifyPreview):
    biz_id: Reference


class NotifyCapabilities(Strict):
    policy_version: int
    allowed_channels: list[str]
    allowed_categories: list[str]
    allowed_lanes: list[str]
    max_recipients: int
    scopes: list[str]


class NotifyGrant(Strict):
    channel: str
    template_kind: str
    template_id: int
    template_version: int
    category: str
    variable_names: list[str]


class NotifyGrants(Strict):
    items: list[NotifyGrant]
    truncated: bool


class NotifyEstimate(Strict):
    valid: bool
    plan_digest: str
    requires_human_approval: bool
    estimated_sms_segments: int
    predicted_earliest_start_at: str
    valid_until: str


class NotifyLegSummary(Strict):
    leg_ordinal: int
    channel: str
    status: str


class NotifyReceipt(Strict):
    order_no: OrderNumber
    overall_status: str
    state_version: int
    result_version: int
    failure_code: str | None
    legs: list[NotifyLegSummary]
