"""REST 与工具共用输入。每种目标仅可表达一个收件人，引用不承担寻址。"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Literal, Self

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
    webhook: Name | None = Field(default=None, repr=False)
    email: str | None = Field(default=None, min_length=3, max_length=320, repr=False)
    wecom_bot: Name | None = Field(default=None, repr=False)
    sms: str | None = Field(default=None, pattern=r"^1[0-9]{10}$", repr=False)
    wecom_app: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_@.-]{1,64}$", repr=False)

    @field_validator("wecom_app")
    @classmethod
    def single(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if value.startswith("@") or "@" in value or value.lower() == "all":
            raise ValueError("only individual users")
        return value


class NotifyTarget(Strict):
    recipient_ref: Reference
    channel_coords: NotifyCoordinates = Field(repr=False)


class NotifyService(Strict):
    mode: Literal["service_direct"]
    intent_id: Reference
    service_targets: list[NotifyTarget] = Field(min_length=1, max_length=20, repr=False)


class NotifyHost(Strict):
    mode: Literal["host_intent_token"]
    intent_token: str = Field(
        min_length=16, max_length=8192, repr=False, json_schema_extra={"writeOnly": True}
    )


class NotifyStrategy(Strict):
    mode: Literal["single", "parallel", "fallback"]
    ordered_channels: list[Literal["wecom_app", "wecom_bot", "email", "webhook", "sms"]] = Field(
        min_length=1, max_length=3
    )
    allow_sms: bool
    max_sms_segments: int = Field(ge=0, le=100)

    @field_validator("allow_sms", "max_sms_segments", mode="before")
    @classmethod
    def no_coercion(cls, value: object, info: ValidationInfo) -> object:
        if type(value) is not (bool if info.field_name == "allow_sms" else int):
            raise ValueError("ambiguous limit")
        return value


class NotifyContent(Strict):
    kind: Literal["template"]
    template_kind: Literal["group_v2", "sms_v1"]
    template_id: Id
    template_version: Version
    variables: dict[Name, Parameter] = Field(max_length=16, repr=False)


class NotifyInline(Strict):
    kind: Literal["inline_ast"]
    subject: str = Field(max_length=128, pattern=r"^[^\r\n\x00]*$", repr=False)
    inline_markdown: str = Field(min_length=1, max_length=8192, repr=False)


class NotifyMixed(Strict):
    kind: Literal["mixed"]
    primary: NotifyContent | NotifyInline = Field(discriminator="kind", repr=False)
    sms: NotifyContent = Field(repr=False)

    @model_validator(mode="after")
    def types(self) -> Self:
        if self.sms.template_kind != "sms_v1" or (
            isinstance(self.primary, NotifyContent) and self.primary.template_kind != "group_v2"
        ):
            raise ValueError("mixed grant mismatch")
        return self


class NotifyPreview(Strict):
    auth_envelope: NotifyService | NotifyHost = Field(discriminator="mode", repr=False)
    incident_ref: Reference | None = None
    category: Literal["notice", "verify"]
    lane: Lane
    strategy: NotifyStrategy
    content_spec: NotifyContent | NotifyInline | NotifyMixed = Field(
        discriminator="kind", repr=False
    )
    expires_at: str = Field(
        pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})$",
        max_length=32,
    )
    otp_expires_at: str | None = Field(
        default=None,
        pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})$",
        max_length=32,
    )

    def part(self, channel: str) -> NotifyContent | NotifyInline:
        spec = self.content_spec
        if isinstance(spec, NotifyMixed):
            return spec.sms if channel == "sms" else spec.primary
        return spec

    def variable_names(self) -> set[str]:
        return {
            k
            for channel in self.strategy.ordered_channels
            if isinstance((part := self.part(channel)), NotifyContent)
            for k in part.variables
        }

    @model_validator(mode="after")
    def consistent(self) -> Self:
        channels = self.strategy.ordered_channels
        sms = "sms" in channels
        mixed = sms and len(channels) > 1
        spec = self.content_spec
        if (
            len(set(channels)) != len(channels)
            or (self.strategy.mode == "single") != (len(channels) == 1)
            or self.strategy.mode == "fallback"
            and (
                channels != ["wecom_app", "sms"]
                or self.category != "notice"
                or not isinstance(spec, NotifyMixed)
                or not isinstance(spec.primary, NotifyContent)
            )
            or sms != self.strategy.allow_sms
            or sms != (self.strategy.max_sms_segments > 0)
            or mixed != isinstance(spec, NotifyMixed)
            or not mixed
            and sms != (isinstance(spec, NotifyContent) and spec.template_kind == "sms_v1")
        ):
            raise ValueError("unexpected channel, grant or cost")
        if isinstance(self.auth_envelope, NotifyService):
            targets = self.auth_envelope.service_targets
            if (
                len({t.recipient_ref for t in targets}) != len(targets)
                or sms
                and len(targets) != 1
                or any(
                    set(t.channel_coords.model_dump(exclude_none=True)) != set(channels)
                    for t in targets
                )
            ):
                raise ValueError("unexpected target")
        if self.category == "verify":
            from app.services.template import otp_slot

            if (
                not isinstance(self.auth_envelope, NotifyService)
                or channels != ["sms"]
                or not isinstance(spec, NotifyContent)
                or self.lane != "realtime"
                or self.otp_expires_at is None
            ):
                raise ValueError("invalid verification plan")
            if datetime.fromisoformat(self.otp_expires_at) > datetime.fromisoformat(
                self.expires_at
            ):
                raise ValueError("invalid OTP deadline")
            code = otp_slot(spec.variables)
            if any(
                code in value
                for value in (
                    self.auth_envelope.intent_id,
                    self.auth_envelope.service_targets[0].recipient_ref,
                    self.incident_ref or "",
                    getattr(self, "biz_id", ""),
                )
            ):
                raise ValueError("unsafe metadata")
        elif self.otp_expires_at is not None or "otp_code" in self.variable_names():
            raise ValueError("unauthorized OTP slot")
        return self

    @model_validator(mode="before")
    @classmethod
    def canonical(cls, value: object) -> object:
        return normalized(value)

    @field_validator("expires_at", "otp_expires_at")
    @classmethod
    def expiry(cls, value: str | None) -> str | None:
        if value is None:
            return value
        # fromisoformat 会把 +08:60 进位成 +09:00。带偏移的输入必须先核对分钟。
        if not value.endswith("Z") and int(value[-2:]) >= 60:
            raise ValueError("invalid timestamp offset")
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
