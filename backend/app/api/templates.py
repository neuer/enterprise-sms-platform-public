"""模板 CRUD、厂商提交与手动状态同步接口。"""

from __future__ import annotations

import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import ERROR_RESPONSE
from app.api.authorization import ReaderActor, WriterActor
from app.api.parameters import BigintId
from app.core.audit import audited
from app.core.client_ip import trusted_client_ip
from app.core.correlation import REQUEST_ID_HEADER, current_correlation_id
from app.core.errors import ApiError
from app.services.ops_dispatch import TemplateSyncSender
from app.services.sensitive_read_audit import (
    SensitiveReadAuditor,
    get_sensitive_read_auditor,
)
from app.services.template import MAX_TEMPLATE_PARAMS, TemplateParamMismatch
from app.services.template_management import (
    TemplateManagementService,
    TemplateNotFound,
    TemplateRecord,
    TemplateStateConflict,
)
from app.services.template_repository import SqlTemplateRepository
from app.settings import get_settings
from app.vendor.zhihui import VendorError

router = APIRouter(prefix="/api/v1/web/templates", tags=["templates"])
_TEMPLATE_API_ERRORS = (
    ApiError,
    TemplateNotFound,
    TemplateStateConflict,
    TemplateParamMismatch,
    ValueError,
    VendorError,
    SQLAlchemyError,
)


class VarSpecModel(BaseModel):
    pos: int = Field(strict=True, ge=1)
    max_len: int = Field(strict=True, ge=1, le=100)


class TemplatePayload(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    content: str = Field(min_length=1, max_length=500)
    var_specs: list[VarSpecModel] = Field(default_factory=list, max_length=MAX_TEMPLATE_PARAMS)


class TemplateUpdatePayload(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    content: str = Field(min_length=1, max_length=500)
    var_specs: list[VarSpecModel] = Field(max_length=MAX_TEMPLATE_PARAMS)


class TemplateModel(BaseModel):
    id: int
    name: str
    content: str
    var_specs: list[VarSpecModel]
    dept: str = Field(
        deprecated=True,
        description="历史兼容字段；模板为全局资源，该值不参与查询、授权或发送判断",
    )
    vendor_template_id: str | None
    vendor_state: Literal["draft", "pending", "approved", "rejected"]
    vendor_reject_reason: str | None


def get_template_read_auditor(
    _actor: ReaderActor,
    auditor: Annotated[SensitiveReadAuditor, Depends(get_sensitive_read_auditor)],
) -> SensitiveReadAuditor:
    """模板敏感读取审计资源同样只能在角色校验后构造。"""
    return auditor


def get_template_service(_actor: ReaderActor) -> TemplateManagementService:
    settings = get_settings()
    return TemplateManagementService(SqlTemplateRepository(settings))


def get_template_write_service(
    _actor: WriterActor,
    service: Annotated[TemplateManagementService, Depends(get_template_service)],
) -> TemplateManagementService:
    """先通过写入角色校验，再构造业务服务。"""
    return service


def get_template_job_sender(_actor: WriterActor) -> TemplateSyncSender:
    return TemplateSyncSender(get_settings())


def _model(record: TemplateRecord) -> TemplateModel:
    return TemplateModel.model_validate(record, from_attributes=True)


def _error(error: Exception) -> ApiError:
    if isinstance(error, ApiError):
        return error
    if isinstance(error, TemplateNotFound):
        return ApiError(404, "NOT_FOUND", str(error), None)
    if isinstance(error, TemplateStateConflict):
        return ApiError(409, "STATE_CONFLICT", str(error), None)
    if isinstance(error, TemplateParamMismatch):
        return ApiError(422, error.code, str(error), error.detail)
    if isinstance(error, ValueError):
        return ApiError(400, "INVALID_PARAM", str(error), None)
    correlation_id = current_correlation_id()
    logging.getLogger(__name__).error(
        "catalog operation failed",
        extra={"error_type": type(error).__name__, "correlation_id": str(correlation_id)},
    )
    return ApiError(
        500, "INTERNAL_ERROR", "服务内部错误", None,
        headers={REQUEST_ID_HEADER: str(correlation_id)} if correlation_id is not None else None,
    )


@router.get("", response_model=list[TemplateModel])
async def list_templates(
    request: Request,
    auditor: Annotated[SensitiveReadAuditor, Depends(get_template_read_auditor)],
    service: Annotated[TemplateManagementService, Depends(get_template_service)],
    claims: ReaderActor,
) -> list[TemplateModel]:
    records = await service.list_all(dept=None)
    await auditor.record(
        action="template_content_read",
        object_type="template_page",
        object_id="list",
        ip=trusted_client_ip(request),
        count=len(records),
    )
    return [_model(record) for record in records]


@router.post("", response_model=TemplateModel, responses={422: ERROR_RESPONSE})
@audited("template_create")
async def create_template(
    payload: TemplatePayload,
    service: Annotated[TemplateManagementService, Depends(get_template_write_service)],
    claims: WriterActor,
) -> TemplateModel:
    try:
        return _model(
            await service.create(
                name=payload.name,
                content=payload.content,
                var_specs=[item.model_dump() for item in payload.var_specs],
                dept="",
                actor=claims.username,
            )
        )
    except _TEMPLATE_API_ERRORS as error:
        raise _error(error) from None


@router.get("/{id}", response_model=TemplateModel, responses={404: ERROR_RESPONSE})
async def get_template(
    id: BigintId,
    request: Request,
    auditor: Annotated[SensitiveReadAuditor, Depends(get_template_read_auditor)],
    service: Annotated[TemplateManagementService, Depends(get_template_service)],
    claims: ReaderActor,
) -> TemplateModel:
    try:
        record = await service.get(id, dept=None)
    except TemplateNotFound as error:
        raise _error(error) from None
    await auditor.record(
        action="template_content_read",
        object_type="template",
        object_id=str(id),
        ip=trusted_client_ip(request),
        count=1,
    )
    return _model(record)


@router.put("/{id}", response_model=TemplateModel, responses={409: ERROR_RESPONSE})
@audited("template_update")
async def update_template(
    id: BigintId,
    payload: TemplateUpdatePayload,
    service: Annotated[TemplateManagementService, Depends(get_template_write_service)],
    claims: WriterActor,
) -> TemplateModel:
    try:
        current = await service.get(id, dept=None)
        return _model(
            await service.update(
                current.id,
                name=payload.name,
                content=payload.content,
                var_specs=[item.model_dump() for item in payload.var_specs],
                actor=claims.username,
            )
        )
    except _TEMPLATE_API_ERRORS as error:
        raise _error(error) from None


@router.delete("/{id}", status_code=204, response_class=Response, responses={409: ERROR_RESPONSE})
@audited("template_delete")
async def delete_template(
    id: BigintId,
    service: Annotated[TemplateManagementService, Depends(get_template_write_service)],
    claims: WriterActor,
) -> Response:
    try:
        current = await service.get(id, dept=None)
        await service.delete(current.id, actor=claims.username)
    except _TEMPLATE_API_ERRORS as error:
        raise _error(error) from None
    return Response(status_code=204)


@router.post(
    "/{id}/sync",
    status_code=202,
    response_class=Response,
    responses={404: ERROR_RESPONSE, 409: ERROR_RESPONSE},
)
@audited("template_sync")
async def sync_template(
    id: BigintId,
    request: Request,
    service: Annotated[TemplateManagementService, Depends(get_template_write_service)],
    sender: Annotated[TemplateSyncSender, Depends(get_template_job_sender)],
    claims: WriterActor,
) -> Response:
    try:
        current = await service.get(id, dept=None)
        if (
            current.vendor_state not in {"pending", "approved", "rejected"}
            or current.vendor_template_id is None
        ):
            raise TemplateStateConflict("仅已有厂商编号的模板可同步")
        await sender.send_template(
            current.id,
            principal=claims.principal,
            ip=trusted_client_ip(request),
        )
        return Response(status_code=202)
    except _TEMPLATE_API_ERRORS as error:
        raise _error(error) from None
