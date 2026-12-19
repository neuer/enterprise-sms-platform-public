"""签名 CRUD、厂商提交与手动状态同步接口。"""

from __future__ import annotations

import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import ERROR_RESPONSE
from app.api.authorization import AdminActor, ReaderActor
from app.api.parameters import BigintId
from app.core.audit import audited
from app.core.client_ip import trusted_client_ip
from app.core.correlation import REQUEST_ID_HEADER, current_correlation_id
from app.core.errors import ApiError
from app.services.ops_dispatch import (
    SignAdoptionConflict,
    SignAdoptionSender,
    SignAdoptionUnavailable,
    SignSyncSender,
)
from app.services.sign_management import (
    SignManagementService,
    SignNotFound,
    SignRecord,
    SignStateConflict,
)
from app.services.sign_repository import SqlSignRepository
from app.settings import get_settings
from app.vendor.zhihui import VendorError

router = APIRouter(prefix="/api/v1/web/signs", tags=["signs"])
_SIGN_API_ERRORS = (
    ApiError,
    SignAdoptionConflict,
    SignAdoptionUnavailable,
    SignNotFound,
    SignStateConflict,
    ValueError,
    VendorError,
    SQLAlchemyError,
)


class SignPayload(BaseModel):
    name: str = Field(min_length=1, max_length=20)


class SignAdoptionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vendor_sign_id: int = Field(strict=True, ge=1, le=2_147_483_647)
    confirmed_name: str = Field(min_length=1, max_length=20)


class SignModel(BaseModel):
    id: int
    name: str
    vendor_sign_id: str | None
    vendor_state: Literal["pending", "approved", "rejected"]
    vendor_reject_reason: str | None


def get_sign_service(_actor: ReaderActor) -> SignManagementService:
    settings = get_settings()
    return SignManagementService(SqlSignRepository(settings))


def get_sign_write_service(
    _actor: AdminActor,
    service: Annotated[SignManagementService, Depends(get_sign_service)],
) -> SignManagementService:
    """先通过写入角色校验，再构造业务服务。"""
    return service


def get_sign_job_sender(_actor: AdminActor) -> SignSyncSender:
    return SignSyncSender(get_settings())


def get_sign_adoption_sender(_actor: AdminActor) -> SignAdoptionSender:
    return SignAdoptionSender(get_settings())


def _model(record: SignRecord) -> SignModel:
    return SignModel.model_validate(record, from_attributes=True)


def _error(error: Exception) -> ApiError:
    if isinstance(error, ApiError):
        return error
    if isinstance(error, SignAdoptionConflict):
        return ApiError(409, "STATE_CONFLICT", str(error), None)
    if isinstance(error, SignAdoptionUnavailable):
        return ApiError(
            503,
            "DEPENDENCY_UNAVAILABLE",
            "关联意图暂时无法安全持久化",
            None,
        )
    if isinstance(error, SignNotFound):
        return ApiError(404, "NOT_FOUND", str(error), None)
    if isinstance(error, SignStateConflict):
        return ApiError(409, "STATE_CONFLICT", str(error), None)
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


@router.get("", response_model=list[SignModel])
async def list_signs(
    service: Annotated[SignManagementService, Depends(get_sign_service)],
    claims: ReaderActor,
) -> list[SignModel]:
    return [_model(record) for record in await service.list_all()]


@router.post("", response_model=SignModel, responses={400: ERROR_RESPONSE})
@audited("sign_create")
async def create_sign(
    payload: SignPayload,
    service: Annotated[SignManagementService, Depends(get_sign_write_service)],
    claims: AdminActor,
) -> SignModel:
    try:
        return _model(await service.create(name=payload.name, actor=claims.username))
    except _SIGN_API_ERRORS as error:
        raise _error(error) from None


@router.get("/{id}", response_model=SignModel, responses={404: ERROR_RESPONSE})
async def get_sign(
    id: BigintId,
    service: Annotated[SignManagementService, Depends(get_sign_service)],
    claims: ReaderActor,
) -> SignModel:
    try:
        return _model(await service.get(id))
    except SignNotFound as error:
        raise _error(error) from None


@router.put("/{id}", response_model=SignModel, responses={409: ERROR_RESPONSE})
@audited("sign_update")
async def update_sign(
    id: BigintId,
    payload: SignPayload,
    service: Annotated[SignManagementService, Depends(get_sign_write_service)],
    claims: AdminActor,
) -> SignModel:
    try:
        return _model(await service.update(id, name=payload.name, actor=claims.username))
    except _SIGN_API_ERRORS as error:
        raise _error(error) from None


@router.delete("/{id}", status_code=204, response_class=Response, responses={409: ERROR_RESPONSE})
@audited("sign_delete")
async def delete_sign(
    id: BigintId,
    service: Annotated[SignManagementService, Depends(get_sign_write_service)],
    claims: AdminActor,
) -> Response:
    try:
        await service.delete(id, actor=claims.username)
    except _SIGN_API_ERRORS as error:
        raise _error(error) from None
    return Response(status_code=204)


@router.post(
    "/{id}/adopt-existing",
    status_code=202,
    response_class=Response,
    responses={
        400: ERROR_RESPONSE,
        401: ERROR_RESPONSE,
        403: ERROR_RESPONSE,
        404: ERROR_RESPONSE,
        409: ERROR_RESPONSE,
        500: ERROR_RESPONSE,
        503: ERROR_RESPONSE,
    },
)
@audited("sign_adopt")
async def adopt_existing_sign(
    id: BigintId,
    payload: SignAdoptionPayload,
    request: Request,
    service: Annotated[SignManagementService, Depends(get_sign_write_service)],
    sender: Annotated[SignAdoptionSender, Depends(get_sign_adoption_sender)],
    claims: AdminActor,
) -> Response:
    try:
        current = await service.prepare_adoption(id, confirmed_name=payload.confirmed_name)
        await sender.send_sign(
            current.id,
            payload.vendor_sign_id,
            principal=claims.principal,
            ip=trusted_client_ip(request),
        )
    except _SIGN_API_ERRORS as error:
        raise _error(error) from None
    return Response(status_code=202)


@router.post(
    "/{id}/sync",
    status_code=202,
    response_class=Response,
    responses={404: ERROR_RESPONSE, 409: ERROR_RESPONSE},
)
@audited("sign_sync")
async def sync_sign(
    id: BigintId,
    request: Request,
    service: Annotated[SignManagementService, Depends(get_sign_write_service)],
    sender: Annotated[SignSyncSender, Depends(get_sign_job_sender)],
    claims: AdminActor,
) -> Response:
    try:
        current = await service.get(id)
        if (
            current.vendor_state not in {"pending", "approved", "rejected"}
            or current.vendor_sign_id is None
        ):
            raise SignStateConflict("仅已有厂商编号的签名可同步")
        await sender.send_sign(
            current.id,
            principal=claims.principal,
            ip=trusted_client_ip(request),
        )
    except _SIGN_API_ERRORS as error:
        raise _error(error) from None
    return Response(status_code=202)
