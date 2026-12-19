"""管理员按稳定 account_id 维护本地与外部账号。"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, NoReturn, cast

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.api.admin_step_up import AdminStepUp, AdminStepUpToken
from app.api.auth import ERROR_RESPONSE, bearer_scheme
from app.api.authorization import bearer_token, verify_admin_credentials
from app.api.parameters import BigintId
from app.core.audit import audited
from app.core.auth.accounts import AccountSourceConflict
from app.core.auth.admin_authorization import AdminAuthorization
from app.core.auth.backends import ProviderCapacityUnavailable
from app.core.auth.department import InvalidAccountDepartment, normalize_account_department
from app.core.auth.identity import InvalidLoginName
from app.core.auth.jwt import JwtClaims
from app.core.auth.password_screening import PasswordScreeningUnavailable
from app.core.auth.passwords import PasswordPolicyViolation
from app.core.auth.roles import Role
from app.core.auth.runtime import AuthFacade, get_auth_facade
from app.core.client_ip import trusted_client_ip
from app.core.errors import ApiError
from app.core.query_bounds import PAGE_MAX
from app.services.admin_step_up import admin_intent
from app.services.user_management import (
    LastAdminProtected,
    ProviderActionUnsupported,
    RoleMappingConflict,
    SelfDisableDenied,
    UserManagementService,
    UserNotFound,
    UserPage,
    UserRecord,
)
from app.services.user_repository import SqlUserManagementRepository
from app.settings import get_settings

router = APIRouter(prefix="/api/v1/web/admin/users", tags=["admin"])


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UserModel(StrictModel):
    account_id: int = Field(ge=1)
    identity_id: int = Field(ge=1)
    provider_code: str
    username: str
    display_name: str
    dept: str
    role: Role
    role_override: bool
    status: Literal[0, 1]
    identity_status: Literal[0, 1]
    credential_status: Literal["active", "must_change"] | None
    temporary_password_expires_at: datetime | None
    source_groups: list[str]
    sync_status: Literal["local", "synced", "pending", "disabled"]
    last_synced_at: datetime | None
    last_login_at: datetime | None


class UserPageModel(StrictModel):
    items: list[UserModel]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=100)


class LocalUserCreateModel(StrictModel):
    username: str = Field(min_length=1, max_length=64)
    display_name: str = Field(min_length=1, max_length=128)
    dept: str = Field(max_length=128)
    role: Role = "viewer"
    temporary_password: str = Field(
        min_length=1,
        max_length=128,
        json_schema_extra={"writeOnly": True},
    )

    @field_validator("dept", mode="before")
    @classmethod
    def trim_department(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def validate_department(self) -> LocalUserCreateModel:
        from app.core.sensitive_text import PHONE_IN_TEXT

        for field_name in ("username", "display_name", "dept"):
            val = getattr(self, field_name)
            if isinstance(val, str) and PHONE_IN_TEXT.search(val):
                raise ValueError(f"{field_name}不得包含手机号")
        self.dept = normalize_account_department(self.role, self.dept)
        return self


class RoleUpdateModel(StrictModel):
    role: Role
    role_override: bool = True


class StatusUpdateModel(StrictModel):
    status: Literal[0, 1]


class PasswordResetModel(StrictModel):
    temporary_password: str = Field(
        min_length=1,
        max_length=128,
        json_schema_extra={"writeOnly": True},
    )


async def require_admin(
    facade: Annotated[AuthFacade, Depends(get_auth_facade)],
    credentials: Annotated[
        HTTPAuthorizationCredentials | None,
        Depends(bearer_scheme),
    ],
) -> JwtClaims:
    """在构造管理员业务依赖前完成 Bearer 与角色校验。"""

    claims, _ = await verify_admin_credentials(
        facade,
        credentials,
        forbidden_message="仅管理员可管理用户",
    )
    return claims


async def get_user_management_service(
    _actor: Annotated[JwtClaims, Depends(require_admin)],
    facade: Annotated[AuthFacade, Depends(get_auth_facade)],
) -> UserManagementService:
    return UserManagementService(
        SqlUserManagementRepository(get_settings()),
        passwords=facade.passwords,
        policy=facade.policy,
    )


def _ip(request: Request) -> str:
    return trusted_client_ip(request)


def _model(user: UserRecord) -> UserModel:
    return UserModel(
        account_id=user.account_id,
        identity_id=user.identity_id,
        provider_code=user.provider_code,
        username=user.username,
        display_name=user.display_name,
        dept=user.dept,
        role=user.role,
        role_override=user.role_override,
        status=cast(Literal[0, 1], user.status),
        identity_status=cast(Literal[0, 1], user.identity_status),
        credential_status=user.credential_status,
        temporary_password_expires_at=user.temporary_password_expires_at,
        source_groups=list(user.source_groups),
        sync_status=user.sync_status,
        last_synced_at=user.last_synced_at,
        last_login_at=user.last_login_at,
    )


def _page_model(page: UserPage) -> UserPageModel:
    return UserPageModel(
        items=[_model(item) for item in page.items],
        total=page.total,
        page=page.page,
        page_size=page.page_size,
    )


def _raise_user_error(error: Exception) -> NoReturn:
    if isinstance(error, UserNotFound):
        raise ApiError(404, "NOT_FOUND", "用户不存在", None) from None
    if isinstance(error, AccountSourceConflict):
        raise ApiError(
            409,
            "ACCOUNT_SOURCE_CONFLICT",
            "登录名已由其他认证源占用",
            None,
        ) from None
    if isinstance(error, PasswordScreeningUnavailable):
        raise ApiError(
            503,
            "AUTH_PROVIDER_UNAVAILABLE",
            "密码安全检查暂不可用，请联系管理员",
            None,
        ) from None
    if isinstance(error, PasswordPolicyViolation):
        raise ApiError(
            422,
            "PASSWORD_POLICY_VIOLATION",
            str(error),
            None,
        ) from None
    if isinstance(error, (InvalidLoginName, InvalidAccountDepartment)):
        raise ApiError(400, "INVALID_PARAM", str(error), None) from None
    if isinstance(error, LastAdminProtected):
        raise ApiError(
            409,
            "LAST_ADMIN_PROTECTED",
            "不能禁用或降级最后一个有效管理员",
            None,
        ) from None
    if isinstance(error, SelfDisableDenied):
        raise ApiError(403, "FORBIDDEN", "管理员不能禁用自己", None) from None
    if isinstance(error, RoleMappingConflict):
        raise ApiError(409, "STATE_CONFLICT", str(error), None) from None
    if isinstance(error, ProviderActionUnsupported):
        raise ApiError(409, "STATE_CONFLICT", str(error), None) from None
    if isinstance(error, ProviderCapacityUnavailable):
        raise ApiError(
            503,
            "AUTH_PROVIDER_UNAVAILABLE",
            "认证源容量暂不可用，请稍后重试",
            None,
        ) from None
    raise error


USER_ERRORS = (
    InvalidAccountDepartment,
    UserNotFound,
    AccountSourceConflict,
    PasswordPolicyViolation,
    PasswordScreeningUnavailable,
    InvalidLoginName,
    LastAdminProtected,
    SelfDisableDenied,
    RoleMappingConflict,
    ProviderActionUnsupported,
    ProviderCapacityUnavailable,
)


@router.get(
    "",
    response_model=UserPageModel,
    responses={401: ERROR_RESPONSE, 403: ERROR_RESPONSE},
)
async def list_users(
    _actor: Annotated[JwtClaims, Depends(require_admin)],
    service: Annotated[UserManagementService, Depends(get_user_management_service)],
    keyword: Annotated[str | None, Query(max_length=128)] = None,
    provider_code: Annotated[str | None, Query(max_length=64)] = None,
    role: Role | None = None,
    status: Annotated[int | None, Query(ge=0, le=1)] = None,
    page: Annotated[int, Query(ge=1, le=PAGE_MAX)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> UserPageModel:
    try:
        page_result = await service.list(
            keyword,
            provider_code,
            role,
            status,
            page,
            page_size,
        )
    except ValueError as error:
        raise ApiError(400, "INVALID_PARAM", str(error), None) from None
    return _page_model(page_result)


@router.post(
    "/local",
    response_model=UserModel,
    responses={
        400: ERROR_RESPONSE,
        401: ERROR_RESPONSE,
        403: ERROR_RESPONSE,
        409: ERROR_RESPONSE,
        422: ERROR_RESPONSE,
        503: ERROR_RESPONSE,
    },
)
@audited("local_account_create")
async def create_local_user(
    payload: LocalUserCreateModel,
    request: Request,
    actor: Annotated[JwtClaims, Depends(require_admin)],
    service: Annotated[UserManagementService, Depends(get_user_management_service)],
    step_up: AdminStepUp,
    step_up_token: AdminStepUpToken = None,
) -> UserModel:
    authorization = AdminAuthorization.from_claims(actor)
    if payload.role == "admin":
        authorization = await step_up.consume(
            step_up_token,
            access_token=request.headers.get("Authorization", "").split(" ", 1)[-1],
            claims=actor,
            ip=_ip(request),
            intent=admin_intent(
                "user_create_admin", "new", payload.model_dump(exclude={"temporary_password"})
            ),
        )

    try:
        return _model(
            await service.create_local(
                username=payload.username,
                display_name=payload.display_name,
                dept=payload.dept,
                role=payload.role,
                temporary_password=payload.temporary_password,
                authorization=authorization,
                actor=actor.login_name,
                ip=_ip(request),
            )
        )
    except USER_ERRORS as error:
        _raise_user_error(error)


@router.put(
    "/{account_id}/role",
    response_model=UserModel,
    responses={
        401: ERROR_RESPONSE,
        403: ERROR_RESPONSE,
        404: ERROR_RESPONSE,
        409: ERROR_RESPONSE,
    },
)
@audited("role_override")
async def update_user_role(
    account_id: BigintId,
    payload: RoleUpdateModel,
    request: Request,
    actor: Annotated[JwtClaims, Depends(require_admin)],
    service: Annotated[UserManagementService, Depends(get_user_management_service)],
    step_up: AdminStepUp,
    step_up_token: AdminStepUpToken = None,
) -> UserModel:
    authorization = await step_up.consume(
        step_up_token,
        access_token=request.headers.get("Authorization", "").split(" ", 1)[-1],
        claims=actor,
        ip=_ip(request),
        intent=admin_intent("user_role_change", str(account_id), payload.model_dump()),
    )

    try:
        return _model(
            await service.change_role(
                account_id,
                payload.role,
                payload.role_override,
                authorization=authorization,
                actor=actor.login_name,
                ip=_ip(request),
            )
        )
    except USER_ERRORS as error:
        _raise_user_error(error)


@router.put(
    "/{account_id}/status",
    response_model=UserModel,
    responses={401: ERROR_RESPONSE, 403: ERROR_RESPONSE, 404: ERROR_RESPONSE, 409: ERROR_RESPONSE},
)
@audited("account_status_change")
async def update_user_status(
    account_id: BigintId,
    payload: StatusUpdateModel,
    request: Request,
    actor: Annotated[JwtClaims, Depends(require_admin)],
    service: Annotated[UserManagementService, Depends(get_user_management_service)],
    step_up: AdminStepUp,
    step_up_token: AdminStepUpToken = None,
) -> UserModel:
    authorization = await step_up.consume(
        step_up_token,
        access_token=request.headers.get("Authorization", "").split(" ", 1)[-1],
        claims=actor,
        ip=_ip(request),
        intent=admin_intent("user_status_change", str(account_id), payload.model_dump()),
    )

    try:
        return _model(
            await service.change_status(
                account_id,
                payload.status,
                actor_account_id=actor.account_id,
                authorization=authorization,
                actor=actor.login_name,
                ip=_ip(request),
            )
        )
    except USER_ERRORS as error:
        _raise_user_error(error)


@router.post(
    "/{account_id}/password/reset",
    response_model=UserModel,
    responses={
        401: ERROR_RESPONSE,
        403: ERROR_RESPONSE,
        404: ERROR_RESPONSE,
        409: ERROR_RESPONSE,
        422: ERROR_RESPONSE,
        503: ERROR_RESPONSE,
    },
)
@audited("local_password_reset")
async def reset_user_password(
    account_id: BigintId,
    payload: PasswordResetModel,
    request: Request,
    actor: Annotated[JwtClaims, Depends(require_admin)],
    service: Annotated[UserManagementService, Depends(get_user_management_service)],
    step_up: AdminStepUp,
    step_up_token: AdminStepUpToken = None,
) -> UserModel:
    authorization = await step_up.consume(
        step_up_token,
        access_token=request.headers.get("Authorization", "").split(" ", 1)[-1],
        claims=actor,
        ip=_ip(request),
        intent=admin_intent("user_password_reset", str(account_id), {"action": "reset"}),
    )

    try:
        return _model(
            await service.reset_password(
                account_id,
                payload.temporary_password,
                authorization=authorization,
                actor=actor.login_name,
                ip=_ip(request),
            )
        )
    except USER_ERRORS as error:
        _raise_user_error(error)


@router.post(
    "/{account_id}/sessions/revoke",
    response_class=Response,
    responses={401: ERROR_RESPONSE, 403: ERROR_RESPONSE, 404: ERROR_RESPONSE},
)
@audited("force_logout")
async def revoke_user_sessions(
    account_id: BigintId,
    request: Request,
    _actor: Annotated[JwtClaims, Depends(require_admin)],
    facade: Annotated[AuthFacade, Depends(get_auth_facade)],
    credentials: Annotated[
        HTTPAuthorizationCredentials | None,
        Depends(bearer_scheme),
    ],
) -> Response:
    token = bearer_token(credentials)
    await facade.force_logout(token, account_id, _ip(request))
    return Response(status_code=200)
