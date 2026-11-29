"""Web 批次列表、消息检索、时间线与受控单号解密查询端点。"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, cast

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials

from app.api.auth import ERROR_RESPONSE, bearer_scheme
from app.api.authorization import WebActor, require_approver_actor
from app.api.web_messages_schemas import (
    BatchPageModel,
    DecryptedPhoneModel,
    MessageQueryModel,
    MessageQueryPageModel,
    MessageSearchRequest,
    MessageTimelineRequest,
    PhoneBadgeModel,
    TimelineEventModel,
    TimelineModel,
)
from app.core.audit import audited
from app.core.auth.jwt import JwtClaims
from app.core.client_ip import trusted_client_ip
from app.core.errors import ApiError
from app.core.query_bounds import PAGE_MAX, SIGNED_BIGINT_MAX
from app.services.batch_query import BatchAccessScope, BatchQueryService
from app.services.crypto import CryptoService
from app.services.operations_query import (
    OperationsQueryService,
    QueryNotFound,
    SqlOperationsQueryRepository,
)
from app.services.sensitive_read_audit import (
    SensitiveReadAuditor,
    get_sensitive_read_auditor,
)
from app.settings import Settings

router = APIRouter(prefix="/api/v1/web", tags=["messages"])


def _current_settings() -> Settings:
    import app.api.web_messages as web_messages_module

    return web_messages_module.get_settings()


def get_batch_query_service(_actor: WebActor) -> BatchQueryService:
    settings = _current_settings()
    return BatchQueryService(settings, CryptoService.from_settings(settings))


def get_operations_query_service(_actor: WebActor) -> OperationsQueryService:
    settings = _current_settings()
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
    app_id: Annotated[int | None, Query(ge=1, le=SIGNED_BIGINT_MAX)] = None,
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
    id: int,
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
