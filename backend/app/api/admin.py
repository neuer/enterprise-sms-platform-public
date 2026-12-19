"""管理员审计日志与系统参数接口。"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field

from app.api.admin_step_up import AdminStepUp, AdminStepUpToken
from app.api.auth import ERROR_RESPONSE, bearer_scheme
from app.api.authorization import AdminActor
from app.api.parameters import BigintId
from app.core.audit import audited
from app.core.auth.runtime import get_auth_facade
from app.core.auth.session_policy import AuthSessionPolicy
from app.core.client_ip import trusted_client_ip
from app.core.errors import ApiError
from app.core.query_bounds import PAGE_MAX
from app.services.admin import (
    AdminService,
    AuditQuery,
    ConfigUpdate,
    InvalidAdminQuery,
    config_write_parameters,
)
from app.services.admin_repository import SqlAdminRepository
from app.services.admin_step_up import admin_intent
from app.settings import get_settings

router = APIRouter(prefix="/api/v1/web/admin", tags=["admin"])


class AuditModel(BaseModel):
    id: int
    correlation_id: UUID
    actor: str
    actor_subject_kind: Literal["human", "api_app", "system", "legacy_unknown"]
    actor_account_id: Annotated[int | None, Field(ge=1)]
    actor_identity_id: Annotated[int | None, Field(ge=1)]
    actor_app_id: Annotated[int | None, Field(ge=1)]
    role: str | None
    ip: str | None
    action: str
    object_type: str | None
    object_id: str | None
    before_val: dict[str, object] | None
    after_val: dict[str, object] | None
    created_at: datetime


class AuditPageModel(BaseModel):
    items: list[AuditModel]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=100)


class ConfigModel(BaseModel):
    key: str
    value: str | None
    value_type: Literal["str", "int", "bool", "json"]
    description: str | None
    group: str
    sensitive: bool
    configured: bool
    beat_restart_required: bool
    updated_by: str | None
    updated_at: datetime | None
    default: str
    min_value: int | None
    max_value: int | None


class ConfigUpdateModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_updated_at: datetime
    key: str = Field(min_length=1, max_length=64)
    value: str | None = Field(default=None, max_length=512)


class ConfigBatchUpdateModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[ConfigUpdateModel] = Field(min_length=1, max_length=50)


def get_admin_service(_actor: AdminActor) -> AdminService:
    settings = get_settings()
    facade = get_auth_facade()

    async def publish_session_policy(policy: AuthSessionPolicy) -> None:
        await facade.tokens.publish_ad_session_policy(
            policy.ad_session_max_age_minutes,
            policy.revision,
        )

    return AdminService(
        SqlAdminRepository(settings),
        allowed_smtp_hosts=settings.alert_smtp_allowed_host_set,
        session_policy_publisher=publish_session_policy,
    )


@router.get(
    "/audit-logs",
    response_model=AuditPageModel,
    responses={400: ERROR_RESPONSE, 401: ERROR_RESPONSE, 403: ERROR_RESPONSE},
)
async def list_audit_logs(
    request: Request,
    service: Annotated[AdminService, Depends(get_admin_service)],
    claims: AdminActor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    actor: Annotated[str | None, Query(max_length=64)] = None,
    actor_account_id: Annotated[BigintId | None, Query()] = None,
    correlation_id: UUID | None = None,
    action: Annotated[str | None, Query(max_length=48)] = None,
    exclude_action: Annotated[str | None, Query(max_length=48)] = None,
    object_type: Annotated[str | None, Query(max_length=32)] = None,
    object_id: Annotated[str | None, Query(max_length=64)] = None,
    start: datetime | None = None,
    end: datetime | None = None,
    page: Annotated[int, Query(ge=1, le=PAGE_MAX)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> AuditPageModel:
    try:
        items, total = await service.list_audits(
            AuditQuery(
                actor,
                action,
                object_type,
                start,
                end,
                page,
                page_size,
                actor_account_id=actor_account_id,
                correlation_id=correlation_id,
                object_id=object_id,
                exclude_action=exclude_action,
            )
        )
    except InvalidAdminQuery as error:
        raise ApiError(400, "INVALID_PARAM", str(error), None) from None
    return AuditPageModel(
        items=[AuditModel.model_validate(item, from_attributes=True) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/audit-logs/actions",
    response_model=list[str],
    responses={401: ERROR_RESPONSE, 403: ERROR_RESPONSE},
)
async def list_audit_actions(
    request: Request,
    service: Annotated[AdminService, Depends(get_admin_service)],
    claims: AdminActor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> list[str]:
    return list(await service.list_audit_actions())


@router.get(
    "/configs",
    response_model=list[ConfigModel],
    responses={401: ERROR_RESPONSE, 403: ERROR_RESPONSE},
)
async def list_configs(
    request: Request,
    service: Annotated[AdminService, Depends(get_admin_service)],
    claims: AdminActor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> list[ConfigModel]:
    return [
        ConfigModel.model_validate(item, from_attributes=True)
        for item in await service.list_configs()
    ]


@router.put(
    "/configs",
    response_model=list[ConfigModel],
    responses={
        400: ERROR_RESPONSE,
        401: ERROR_RESPONSE,
        403: ERROR_RESPONSE,
        409: ERROR_RESPONSE,
        422: ERROR_RESPONSE,
        503: ERROR_RESPONSE,
    },
)
@audited("config_update")
async def update_configs(
    payload: ConfigBatchUpdateModel,
    request: Request,
    service: Annotated[AdminService, Depends(get_admin_service)],
    claims: AdminActor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    step_up: AdminStepUp,
    step_up_token: AdminStepUpToken = None,
) -> list[ConfigModel]:
    principal, ip = claims.principal, trusted_client_ip(request)
    try:
        updates = tuple(
            ConfigUpdate(item.key, item.value, item.expected_updated_at) for item in payload.items
        )
        # 先做参数规范化与非脱敏字段手机号校验，拒绝时不得消耗单次 step-up 令牌。
        intent = admin_intent("config_update", "default", config_write_parameters(updates))
        authorization = await step_up.consume(
            step_up_token,
            claims=claims,
            access_token=credentials.credentials if credentials is not None else "",
            ip=ip,
            intent=intent,
        )
        values = await service.update_configs(
            updates,
            authorization=authorization,
            principal=principal,
            ip=ip,
        )
    except InvalidAdminQuery as error:
        raise ApiError(400, "INVALID_PARAM", str(error), None) from None
    return [ConfigModel.model_validate(item, from_attributes=True) for item in values]
