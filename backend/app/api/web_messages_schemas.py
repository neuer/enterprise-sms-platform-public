"""Web 消息发送、批次/明细检索、时间线与导入接口的数据契约。"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_serializer, model_validator

from app.api.messages import BatchModel
from app.core.query_bounds import PAGE_MAX
from app.core.sensitive_text import reject_phone_business_id
from app.services.operations_query import SHANGHAI, shanghai_isoformat

Category = Literal["notice", "market"]
Phone = Annotated[str, Field(pattern=r"^1\d{10}$")]

DisplayStatus = Literal[
    "pending",
    "sent",
    "delivered",
    "failed",
    "unknown",
    "other",
    "cancelled",
    "rejected",
    "expired",
    "needs_review",
]


class WebContentModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "oneOf": [
                {"required": ["content"], "not": {"required": ["template_id"]}},
                {
                    "required": ["template_id", "template_params"],
                    "not": {"required": ["content"]},
                },
            ]
        },
    )

    category: Category
    content: str | None = Field(default=None, max_length=500)
    template_id: int | None = None
    template_params: list[Annotated[str, Field(max_length=200)]] | None = Field(
        default=None,
        max_length=20,
    )
    sign_name: str | None = Field(default=None, max_length=32)
    consent_confirmed: bool = False

    @model_validator(mode="after")
    def content_or_template(self) -> WebContentModel:
        if (self.content is None) == (self.template_id is None):
            raise ValueError("content 与 template_id 必须且只能提供一个")
        return self


class MessageSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phone: Phone
    start: datetime | None = None
    end: datetime | None = None
    category: Literal["verify", "notice", "market"] | None = None
    status: Literal["pending", "sent", "delivered", "failed", "unknown", "other"] | None = None
    display_status: DisplayStatus | None = None
    page: int = Field(default=1, ge=1, le=PAGE_MAX)
    size: int = Field(default=20, ge=1, le=100)


class MessageTimelineRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phone: Phone
    start: datetime | None = None
    end: datetime | None = None


class BillingPreviewRequest(WebContentModel):
    accepted_count: int = Field(ge=0, le=50_000)
    is_test: bool = False


class WebSendRequest(WebContentModel):
    mobiles: list[Phone] | None = Field(default=None, min_length=1, max_length=50_000)
    import_id: UUID | None = None
    biz_id: str = Field(min_length=1, max_length=32)
    scheduled_at: datetime | None = None
    is_test: bool = False
    remark: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def recipient_source(self) -> WebSendRequest:
        reject_phone_business_id(self.biz_id, field_name="biz_id")
        if (self.mobiles is None) == (self.import_id is None):
            raise ValueError("mobiles 与 import_id 必须且只能提供一个")
        return self


class ImportResponse(BaseModel):
    import_id: UUID
    valid: int
    invalid: int
    duplicate: int
    blacklisted: int
    invalid_download_url: str | None
    expires_at: datetime
    status: Literal["pending", "processing", "ready", "failed"]
    error: str | None


class WebSendResponse(BaseModel):
    batch_no: str
    idempotent: bool
    accepted: int
    removed_duplicate: int
    removed_blacklist: int
    removed_freq_limit: int
    est_segments: int
    quota_cost: int
    status: Literal[
        "pending_approval",
        "rejected",
        "scheduled",
        "queued",
        "sending",
        "completed",
        "completed_unknown",
        "cancelled",
        "balance_blocked",
        "expired",
    ]
    deferred_reason: str | None
    scheduled_at: datetime | None


class BatchPageModel(BaseModel):
    total: int
    status_counts: dict[str, int]
    items: list[BatchModel]


class MessageQueryModel(BaseModel):
    id: int
    phone: str
    status: str
    batch_status: str
    display_status: DisplayStatus
    report_desc: str | None
    report_time: datetime | None
    created_at: datetime
    batch_no: str
    category: str
    content: str
    sender: str | None


class PhoneBadgeModel(BaseModel):
    blacklisted: bool
    blacklist_source: str | None
    recv_30d: int


class MessageQueryPageModel(BaseModel):
    total: int
    badge: PhoneBadgeModel
    items: list[MessageQueryModel]


class TimelineEventModel(BaseModel):
    """号码时间线事件。JSON 边界统一写成上海时区，不改变绝对时刻。"""

    ts: datetime
    direction: Literal["out", "in"]
    category: str | None
    batch_no: str | None
    content: str
    status: str | None
    sender: str | None
    batch_status: str | None
    display_status: str | None
    exclusion_reason: str | None = None

    @field_serializer("ts", when_used="json")
    def serialize_ts(self, value: datetime) -> datetime:
        """外发与上行共用这一路径；JSON 再按上海时刻的 ISO8601 写出。"""

        shanghai_isoformat(value)
        return value.astimezone(SHANGHAI)


class TimelineModel(BaseModel):
    badge: PhoneBadgeModel
    events: list[TimelineEventModel]
    truncated: bool


class DecryptedPhoneModel(BaseModel):
    phone: Phone
