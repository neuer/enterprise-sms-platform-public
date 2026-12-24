"""本地受控开通的封闭输入。缺一项、未知字段和隐式类型转换均不接受。"""

from __future__ import annotations

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from app.core.auth.notify import Kind, Scope
from app.core.sensitive_text import PHONE_IN_METADATA, PHONE_IN_TEXT
from app.notify.plan import decode, encode

Id = Annotated[int, Field(ge=1, le=9007199254740991)]
Count = Annotated[int, Field(ge=0, le=100_000_000)]
Version = Annotated[int, Field(ge=1, le=2147483647)]
Domain = Annotated[
    str,
    Field(
        max_length=253,
        pattern=r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$",
    ),
]
Name = Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_]{0,31}$")]
Channel = Literal["sms", "wecom_app", "wecom_bot", "email", "webhook"]
Category = Literal["verify", "notice"]
Lane = Literal["bulk", "realtime"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class Change(Strict):
    app_id: Id


class Policy(Change):
    principal_id: UUID
    policy_id: UUID
    version: Version
    channels: list[Channel] = Field(min_length=1, max_length=5)
    lanes: list[Lane] = Field(min_length=1, max_length=2)
    categories: list[Category] = Field(min_length=1, max_length=2)
    email_domains: list[Domain] = Field(default_factory=list, max_length=64)
    link_domains: list[Domain] = Field(default_factory=list, max_length=64)
    auto_sms: bool = False
    free_limit: Count = 0
    max_recipients: int = Field(ge=1, le=100)
    daily_segments: Count = 0
    inline: dict[Literal["wecom_app", "wecom_bot", "email", "webhook"], bool] = Field(
        default_factory=dict
    )

    @model_validator(mode="after")
    def bounded(self) -> Self:
        if self.free_limit > self.max_recipients or not set(self.inline) <= set(self.channels):
            raise ValueError("policy limits")
        if (
            "verify" in self.categories
            and ("realtime" not in self.lanes or "sms" not in self.channels)
        ) or (self.auto_sms and ("sms" not in self.channels or self.daily_segments == 0)):
            raise ValueError("category limits")
        if any(
            len(set(x)) != len(x)
            for x in (
                self.channels,
                self.categories,
                self.lanes,
                self.email_domains,
                self.link_domains,
            )
        ):
            raise ValueError("duplicate policy item")
        return self


class CreatePrincipal(Policy):
    op: Literal["principal.create"]
    kind: Kind
    name: str = Field(min_length=1, max_length=64, pattern=r"^[\p{L}\p{N}_.-]+$")
    owner_id: Id
    host_issuer: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    require_initiator: bool = False
    version: Version = 1

    @model_validator(mode="after")
    def host(self) -> Self:
        if (
            self.version != 1
            or (self.kind == "ai_agent" or self.require_initiator)
            and not self.host_issuer
        ):
            raise ValueError("issuer required")
        if self.kind == "ai_agent" and (self.auto_sms or any(self.inline.values())):
            raise ValueError("agent escalation")
        if self.host_issuer == "service_direct" or PHONE_IN_TEXT.search(
            self.name + " " + (self.host_issuer or "")
        ):
            raise ValueError("invalid service identifier")
        return self


class AdvancePolicy(Policy):
    op: Literal["policy.advance"]
    owner_generation: Id


class Budget(Change):
    op: Literal["budget.advance"]
    version: Version
    daily_segments: Count


class Bound(Change):
    principal_id: UUID
    owner_generation: Id


class Disable(Bound):
    op: Literal["principal.disable"]


class Handover(Bound):
    op: Literal["handover.request", "handover.confirm"]
    owner_id: Id


class Credential(Bound):
    op: Literal["credential.create"]
    credential_id: UUID
    scopes: list[Scope] = Field(min_length=1, max_length=6)
    daily_cap: Count | None = None
    ttl_seconds: int = Field(ge=1, le=31536000)

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len(set(self.scopes)) != len(self.scopes):
            raise ValueError("duplicate scope")
        return self


class Rotate(Change):
    op: Literal["credential.rotate"]
    credential_id: UUID
    expected: int = Field(ge=1, le=32766)
    grace: int = Field(ge=1, le=900)


class Revoke(Change):
    op: Literal["credential.revoke"]
    credential_id: UUID


class Callback(Change):
    op: Literal["callback.rotate"]
    version: Version
    key_version: int = Field(ge=1, le=32767)
    enabled: bool


class Variable(Strict):
    name: Name
    pos: int = Field(ge=1, le=16)
    max_len: int = Field(ge=1, le=100)
    source: Literal["text", "host_injected", "closed_enum", "validated_id_regex"]
    choices: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(
        default_factory=list, max_length=32
    )

    @model_validator(mode="after")
    def check(self) -> Self:
        if PHONE_IN_METADATA.search(self.name) or self.name.lower().startswith(
            ("ql2_svc_", "ql2_agt_")
        ):
            raise ValueError("unsafe variable name")
        if bool(self.choices) != (self.source == "closed_enum") or len(self.choices) != len(
            set(self.choices)
        ):
            raise ValueError("closed enum required")
        if any(
            len(v) > self.max_len or PHONE_IN_TEXT.search(v) or not v.isprintable()
            for v in self.choices
        ):
            raise ValueError("invalid choice")
        return self


class TemplateKey(Change):
    template_id: Id
    version: Version
    channel: Channel

    @property
    def kind(self) -> str:
        return "sms_v1" if self.channel == "sms" else "group_v2"


class DisableTemplate(TemplateKey):
    op: Literal["template.disable"]


class Alias(Strict):
    alias_id: Name
    alias_version: Version
    account: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")

    @model_validator(mode="after")
    def safe(self) -> Self:
        if PHONE_IN_METADATA.search(self.alias_id) or PHONE_IN_METADATA.search(self.account):
            raise ValueError("unsafe alias")
        return self


class Template(TemplateKey):
    op: Literal["template.create"]
    category: Category
    sign_id: Id | None = None
    source: str | None = Field(default=None, min_length=1, max_length=500, repr=False)
    aliases: list[Alias] = Field(default_factory=list, max_length=100)
    variables: list[Variable] = Field(default_factory=list, max_length=16)

    @model_validator(mode="after")
    def check(self) -> Self:
        if (self.channel in ("wecom_bot", "webhook")) != bool(self.aliases) or len(
            {a.alias_id for a in self.aliases}
        ) != len(self.aliases):
            raise ValueError("alias requires registered provider")
        if (self.channel == "sms") != (self.source is None) or (self.channel == "sms") != (
            self.sign_id is not None
        ):
            raise ValueError("template source")
        if self.category != "verify" and any(v.name == "otp_code" for v in self.variables):
            raise ValueError("reserved OTP slot")
        if self.category == "verify" and (
            self.channel != "sms"
            or len(self.variables) != 1
            or self.variables[0].name != "otp_code"
            or self.variables[0].source != "host_injected"
            or not 4 <= self.variables[0].max_len <= 8
        ):
            raise ValueError("invalid OTP template")
        if [v.pos for v in self.variables] != list(range(1, len(self.variables) + 1)) or len(
            set(v.name for v in self.variables)
        ) != len(self.variables):
            raise ValueError("template variables")
        return self


type Command = (
    CreatePrincipal
    | AdvancePolicy
    | Budget
    | Credential
    | Rotate
    | Revoke
    | Disable
    | Handover
    | Template
    | DisableTemplate
    | Callback
)
_COMMAND: TypeAdapter[Command] = TypeAdapter(Annotated[Command, Field(discriminator="op")])


def parse_command(raw: bytes) -> Command:
    """先检查键重复、规范化和体积，再由操作类型决定唯一的允许字段集合。"""
    return _COMMAND.validate_json(encode(decode(raw)), strict=True)
