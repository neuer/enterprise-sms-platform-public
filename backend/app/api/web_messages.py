"""Web 人工发送、服务端计费预览与批次/明细检索。"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Literal, cast

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, field_serializer, model_validator
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import ERROR_RESPONSE, bearer_scheme
from app.api.authorization import WebActor, WriterActor, require_approver_actor
from app.api.messages import UNAVAILABLE_RESPONSE, BatchModel, _error
from app.api.parameters import BigintId, JsonBigintId, Phone
from app.core.apikey import ApiAppContext
from app.core.audit import audited
from app.core.auth.jwt import JwtClaims
from app.core.client_ip import trusted_client_ip
from app.core.errors import ApiError
from app.core.query_bounds import PAGE_MAX
from app.core.sensitive_text import reject_phone_business_id
from app.services.batch_query import BatchAccessScope, BatchQueryService
from app.services.billing_preview import BillingPreview, QuotaSummary, build_billing_preview
from app.services.crypto import CryptoService
from app.services.operations_query import (
    SHANGHAI,
    OperationsQueryService,
    QueryNotFound,
    SqlOperationsQueryRepository,
    shanghai_isoformat,
)
from app.services.pipeline import (
    BatchResponse,
    SendPipeline,
    SendRequest,
    build_send_pipeline,
)
from app.services.pipeline_repository import SqlPipelineStore, SqlTemplateRenderer
from app.services.runtime_policy import RuntimePolicy
from app.services.sensitive_read_audit import SensitiveReadAuditor, get_sensitive_read_auditor
from app.services.sign import SignResolver
from app.services.sign_repository import SqlSignRepository
from app.services.template import MAX_TEMPLATE_PARAMS, TemplateParamMismatch
from app.settings import get_settings

LOGGER = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/web", tags=["messages"])


Category = Literal["notice"]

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
    template_id: JsonBigintId | None = None
    template_params: list[Annotated[str, Field(max_length=200)]] | None = Field(
        default=None,
        max_length=MAX_TEMPLATE_PARAMS,
    )
    sign_name: str | None = Field(default=None, max_length=32)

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
    accepted_count: int = Field(strict=True, ge=0, le=50_000)


class WebSendRequest(WebContentModel):
    mobiles: list[Phone] = Field(min_length=1, max_length=50_000)
    biz_id: str = Field(min_length=1, max_length=32)
    scheduled_at: datetime | None = None
    remark: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def valid_business_id(self) -> WebSendRequest:
        reject_phone_business_id(self.biz_id, field_name="biz_id")
        return self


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
    deferred_reason: None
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


def get_batch_query_service(_actor: WebActor) -> BatchQueryService:
    settings = get_settings()
    return BatchQueryService(settings, CryptoService.from_settings(settings))


def get_operations_query_service(_actor: WebActor) -> OperationsQueryService:
    settings = get_settings()
    crypto = CryptoService.from_settings(settings)
    return OperationsQueryService(
        SqlOperationsQueryRepository(settings, crypto),
        crypto,
    )


def _query_scope(claims: JwtClaims, requested_dept: str | None = None) -> BatchAccessScope:
    if claims.role in {"approver", "admin"}:
        return (
            BatchAccessScope(dept=requested_dept)
            if requested_dept is not None
            else BatchAccessScope(all_departments=True)
        )
    if requested_dept is not None and requested_dept != claims.dept:
        raise ApiError(403, "FORBIDDEN", "不能查询其他部门数据", None)
    return BatchAccessScope(dept=claims.dept)


@router.get(
    "/batches",
    response_model=BatchPageModel,
)
async def list_web_batches(
    request: Request,
    auditor: Annotated[SensitiveReadAuditor, Depends(get_sensitive_read_auditor)],
    service: Annotated[BatchQueryService, Depends(get_batch_query_service)],
    claims: WebActor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    category: Annotated[Literal["verify", "notice", "market"] | None, Query()] = None,
    status: Annotated[str | None, Query(max_length=128)] = None,
    channel: Annotated[Literal["api", "web"] | None, Query()] = None,
    app_id: Annotated[BigintId | None, Query()] = None,
    dept: Annotated[str | None, Query(max_length=128)] = None,
    is_test: Annotated[bool | None, Query()] = None,
    batch_no: Annotated[str | None, Query(max_length=64)] = None,
    start: Annotated[datetime | None, Query()] = None,
    end: Annotated[datetime | None, Query()] = None,
    page: Annotated[int, Query(ge=1, le=PAGE_MAX)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict[str, object]:
    statuses = tuple(part.strip() for part in status.split(",") if part.strip()) if status else None
    try:
        result = await service.list_batches(
            scope=_query_scope(claims, dept),
            category=category,
            statuses=statuses,
            channel=channel,
            app_id=app_id,
            is_test=is_test,
            batch_no=batch_no,
            start=start,
            end=end,
            page=page,
            size=size,
        )
    except ValueError as error:
        raise ApiError(400, "INVALID_PARAM", str(error), None) from None
    items = result.get("items", [])
    await auditor.record(
        action="batch_content_read",
        object_type="batch_page",
        object_id="list",
        ip=trusted_client_ip(request),
        count=len(items) if isinstance(items, list) else 0,
    )
    return result


@router.post(
    "/messages",
    response_model=MessageQueryPageModel,
)
async def search_web_messages(
    request: Request,
    payload: MessageSearchRequest,
    auditor: Annotated[SensitiveReadAuditor, Depends(get_sensitive_read_auditor)],
    service: Annotated[OperationsQueryService, Depends(get_operations_query_service)],
    claims: WebActor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> MessageQueryPageModel:
    try:
        result = await service.search_messages(
            phone=payload.phone,
            start=payload.start,
            end=payload.end,
            category=payload.category,
            status=payload.status,
            display_status=payload.display_status,
            page=payload.page,
            size=payload.size,
            scope=_query_scope(claims),
        )
    except ValueError as error:
        raise ApiError(400, "INVALID_PARAM", str(error), None) from None
    await auditor.record(
        action="message_content_read",
        object_type="message_page",
        object_id="search",
        ip=trusted_client_ip(request),
        count=len(result.items),
    )
    return MessageQueryPageModel(
        total=result.total,
        badge=PhoneBadgeModel(
            blacklisted=result.badge.blacklisted,
            blacklist_source=result.badge.blacklist_source,
            recv_30d=result.badge.recv_30d,
        ),
        items=[
            MessageQueryModel(
                id=item.id,
                phone=item.phone_mask,
                status=item.status,
                batch_status=item.batch_status,
                display_status=item.display_status or item.status,
                report_desc=item.report_desc,
                report_time=item.report_time,
                created_at=item.created_at,
                batch_no=item.batch_no,
                category=item.category,
                content=item.content,
                sender=item.sender,
            )
            for item in result.items
        ],
    )


@router.post(
    "/messages/timeline",
    response_model=TimelineModel,
)
async def message_timeline(
    request: Request,
    payload: MessageTimelineRequest,
    auditor: Annotated[SensitiveReadAuditor, Depends(get_sensitive_read_auditor)],
    service: Annotated[OperationsQueryService, Depends(get_operations_query_service)],
    claims: WebActor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> TimelineModel:
    try:
        result = await service.timeline(
            phone=payload.phone,
            start=payload.start,
            end=payload.end,
            scope=_query_scope(claims),
        )
    except ValueError as error:
        raise ApiError(400, "INVALID_PARAM", str(error), None) from None
    await auditor.record(
        action="message_content_read",
        object_type="message_timeline",
        object_id="timeline",
        ip=trusted_client_ip(request),
        count=len(result.events),
    )
    return TimelineModel(
        badge=PhoneBadgeModel(
            blacklisted=result.badge.blacklisted,
            blacklist_source=result.badge.blacklist_source,
            recv_30d=result.badge.recv_30d,
        ),
        events=[
            TimelineEventModel(
                ts=item.ts,
                direction=cast(Literal["out", "in"], item.direction),
                category=item.category,
                batch_no=item.batch_no,
                content=item.content,
                status=item.status,
                sender=item.sender,
                batch_status=item.batch_status,
                display_status=item.display_status,
                exclusion_reason=item.exclusion_reason,
            )
            for item in result.events
        ],
        truncated=result.truncated,
    )


@router.post(
    "/messages/{id}/phone/decrypt",
    dependencies=[Depends(require_approver_actor)],
    response_model=DecryptedPhoneModel,
    responses={403: ERROR_RESPONSE, 404: ERROR_RESPONSE},
)
@audited("message_phone_decrypt")
async def decrypt_message_phone(
    id: BigintId,
    request: Request,
    response: Response,
    service: Annotated[OperationsQueryService, Depends(get_operations_query_service)],
    claims: WebActor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> DecryptedPhoneModel:
    if claims.role not in {"approver", "admin"}:
        raise ApiError(403, "FORBIDDEN", "当前角色无手机号解密权限", None)
    try:
        phone = await service.decrypt_phone(
            id,
            scope=_query_scope(claims),
            principal=claims.principal,
            ip=trusted_client_ip(request),
        )
    except QueryNotFound as error:
        raise ApiError(404, "NOT_FOUND", str(error), None) from None
    response.headers["Cache-Control"] = "no-store"
    return DecryptedPhoneModel(phone=phone)


def get_pipeline_store(_actor: WriterActor) -> SqlPipelineStore:
    return SqlPipelineStore()


def get_template_renderer(_actor: WriterActor) -> SqlTemplateRenderer:
    return SqlTemplateRenderer()


def get_sign_resolver(_actor: WriterActor) -> SignResolver:
    return SignResolver(SqlSignRepository())


@asynccontextmanager
async def _pipeline_for(claims: JwtClaims) -> AsyncIterator[SendPipeline]:
    yield await build_send_pipeline(
        dept=claims.dept,
        include_acceptance_limiter=False,
    )


async def _render(
    payload: WebContentModel,
    renderer: SqlTemplateRenderer,
    dept: str,
) -> str:
    if payload.content is not None:
        return payload.content
    if payload.template_id is None:
        raise ValueError("模板编号不能为空")
    return await renderer.render(
        payload.template_id,
        payload.template_params or (),
        dept,
    )


async def _dept_quota_summary(
    store: SqlPipelineStore,
    dept: str,
    values: Mapping[str, str],
) -> QuotaSummary | None:
    """部门日配额只读摘要；投影读取失败降级为 None，不阻断预检。

    预检是只读估算，发送入口的配额判定仍以 usage_ledger 事实账本为准；
    摘要不可用时前端仅降级展示，不得把缺失当作零。
    """

    try:
        limit = int(values.get("dept_daily_quota", "0"))
        used = await store.read_dept_quota_usage(dept)
    except (
        SQLAlchemyError,
        RedisError,
        OSError,
        TimeoutError,
        RuntimeError,
        ValueError,
        TypeError,
    ) as error:
        LOGGER.warning(
            "dept quota summary unavailable; preview degrades",
            extra={"error_type": type(error).__name__},
        )
        return None
    remaining = max(0, limit - used) if limit > 0 else None
    return QuotaSummary(used=used, limit=limit, remaining=remaining)


@router.post(
    "/billing/preview",
    response_model=BillingPreview,
    responses={
        400: ERROR_RESPONSE,
        401: ERROR_RESPONSE,
        403: ERROR_RESPONSE,
        422: ERROR_RESPONSE,
    },
)
async def billing_preview(
    payload: BillingPreviewRequest,
    store: Annotated[SqlPipelineStore, Depends(get_pipeline_store)],
    renderer: Annotated[SqlTemplateRenderer, Depends(get_template_renderer)],
    signs: Annotated[SignResolver, Depends(get_sign_resolver)],
    claims: WriterActor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> BillingPreview:
    try:
        content = await _render(payload, renderer, claims.dept)
        values = await store.load_config(claims.dept)
        policy = RuntimePolicy.from_mapping(values)
        sign_name = await signs.resolve(payload.sign_name) if payload.sign_name else None
        quota = await _dept_quota_summary(store, claims.dept, values)
        return build_billing_preview(
            category=payload.category,
            content=content,
            sign_name=sign_name,
            accepted_count=payload.accepted_count,
            verify_otp_mask=policy.verify_otp_mask,
            notice_threshold=policy.approval_threshold,
            quota=quota,
        )
    except (TemplateParamMismatch, ValueError) as error:
        raise _error(error) from None


@router.post(
    "/messages/send",
    response_model=WebSendResponse,
    responses={
        400: ERROR_RESPONSE,
        401: ERROR_RESPONSE,
        403: ERROR_RESPONSE,
        409: ERROR_RESPONSE,
        422: ERROR_RESPONSE,
        429: ERROR_RESPONSE,
        503: UNAVAILABLE_RESPONSE,
    },
)
@audited("message_send")
async def send_web_message(
    payload: WebSendRequest,
    claims: WriterActor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> BatchResponse:
    try:
        app = ApiAppContext(
            0,
            "web",
            claims.dept,
            frozenset({"notice"}),
            daily_quota=0,
        )
        async with _pipeline_for(claims) as pipeline:
            return await pipeline.accept(
                app,
                SendRequest(
                    category=payload.category,
                    mobiles=payload.mobiles,
                    content=payload.content,
                    template_id=payload.template_id,
                    template_params=payload.template_params,
                    sign_name=payload.sign_name,
                    scheduled_at=payload.scheduled_at,
                    biz_id=payload.biz_id,
                    channel="web",
                    actor=claims.principal,
                    remark=payload.remark,
                ),
            )
    except Exception as error:
        mapped = _error(error)
        if mapped.status_code == 500:
            raise
        raise mapped from None
