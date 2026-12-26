"""异步导出创建、状态与鉴权流式下载接口。"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from typing import Annotated, Literal, cast
from uuid import UUID

from cryptography.exceptions import InvalidTag
from fastapi import APIRouter, Depends, Header, Query, Request, status
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, SecretStr, field_validator
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.exc import TimeoutError as SqlAlchemyTimeoutError
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.concurrency import run_in_threadpool
from starlette.types import Receive, Scope, Send

from app.api.auth import ERROR_RESPONSE, bearer_scheme
from app.api.authorization import (
    WebActor,
    require_admin_actor,
    require_approver_actor,
)
from app.api.parameters import JsonBigintId, Phone
from app.core.audit import AuditEvent, audited, insert_audit
from app.core.auth.accounts import PlatformAccount
from app.core.auth.export_authorization import ExportDownloadAuthorization
from app.core.auth.runtime import AuthFacade, get_auth_facade
from app.core.auth.users import load_security_session_from_connection
from app.core.client_ip import trusted_client_ip
from app.core.errors import ApiError
from app.core.jobtrack import JOB_SPECS
from app.core.query_bounds import PAGE_MAX
from app.core.runtime_resources import database_engine, redis_client
from app.core.sensitive_text import reject_phone_in_text
from app.services.crypto import CryptoService
from app.services.current_alerts import CurrentAlertService
from app.services.current_alerts_repository import SqlCurrentAlertRepository
from app.services.dashboard import DashboardService, DashboardSnapshot
from app.services.dashboard_repository import SqlDashboardRepository
from app.services.export import (
    ExportForbidden,
    ExportNotFound,
    ExportRequestFilters,
    ExportService,
    ExportTaskInfo,
    ExportTooLarge,
    validate_export_batch_no,
)
from app.services.export_file import ExportFileCodec, PreparedExportDownload
from app.services.export_repository import SqlExportRepository
from app.services.export_step_up import (
    EXPORT_STEP_UP_TTL_SECONDS,
    ExportStepUpExpired,
    ExportStepUpService,
)
from app.services.reporting import (
    Granularity,
    GroupBy,
    ReportCategory,
    ReportFilterNotReady,
    ReportingResult,
    ReportingService,
    ReportMetric,
    ReportOrder,
    ReportSort,
)
from app.services.reporting_repository import SqlReportingRepository
from app.settings import get_settings
from app.tasks import register_task_modules

router = APIRouter(prefix="/api/v1/web/reports", tags=["reports"])


def _blank_is_test_means_all(value: object) -> object:
    """查询串里的空值与未传一样，表示不按测试标记过滤。"""

    if isinstance(value, str) and value.strip() == "":
        return None
    return value


class ExportFiltersModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: datetime | None = None
    end: datetime | None = None
    end_exclusive: datetime | None = None
    category: Literal["verify", "notice", "market"] | None = None
    status: Literal["pending", "sent", "delivered", "failed", "unknown", "other"] | None = None
    display_status: Literal[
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
    ] | None = None
    app_id: JsonBigintId | None = None
    dept: str | None = Field(default=None, max_length=128)
    batch_no: str | None = Field(
        default=None,
        max_length=32,
        description="32 位小写 hex 批次引用允许数字片段；其他值不得包含手机号",
    )
    phone: Phone | None = None
    is_test: bool | None = None

    @field_validator("batch_no")
    @classmethod
    def safe_batch_reference(cls, value: str | None) -> str | None:
        return validate_export_batch_no(value)

    @field_validator("dept")
    @classmethod
    def safe_metadata(cls, value: str | None) -> str | None:
        reject_phone_in_text(value, field_name="export metadata")
        return value


class ExportCreateModel(BaseModel):
    filters: ExportFiltersModel = Field(default_factory=ExportFiltersModel)
    decrypted: bool = False


class ExportTaskModel(BaseModel):
    id: UUID
    status: Literal["pending", "running", "done", "failed"]
    decrypted: bool
    row_count: int | None
    download_url: str | None
    expires_at: datetime | None
    created_at: datetime


class ExportStepUpRequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    password: SecretStr = Field(min_length=1, max_length=1024)


class ExportStepUpResponseModel(BaseModel):
    token: str
    expires_in: int = EXPORT_STEP_UP_TTL_SECONDS


class DashboardCategoryModel(BaseModel):
    category: Literal["verify", "notice", "market"]
    total: int
    total_segments: int
    delivered: int
    failed: int
    unknown: int
    success_rate: float


class DashboardTrendPointModel(BaseModel):
    stat_date: date
    verify: int
    notice: int
    market: int


class DashboardBalancePointModel(BaseModel):
    stat_date: date
    balance: int


class BalanceSnapshotModel(BaseModel):
    current_balance: int | None
    checked_at: datetime | None


class DashboardAlertModel(BaseModel):
    level: Literal["info", "warn", "crit"]
    title: str
    created_at: datetime


class DashboardJobModel(BaseModel):
    job_name: str
    last_run_at: datetime | None
    last_status: Literal["running", "success", "failed"] | None
    stalled: bool


class DashboardDispositionsModel(BaseModel):
    uncertain: int
    unmatched: int
    callback_dead: int


class DashboardChannelMonitorModel(BaseModel):
    realtime_queue: int | None
    bulk_queue: int | None
    qps_used: int | None
    qps_rate: int = Field(ge=1)
    reserved_realtime_qps: int = Field(ge=0)
    stale: bool
    degraded_reason: Literal["redis_unavailable", "snapshot_incomplete"] | None = None


class DashboardOperationsModel(BaseModel):
    current_balance: int | None
    balances: list[DashboardBalancePointModel]
    alerts: list[DashboardAlertModel]
    dispositions: DashboardDispositionsModel
    jobs: list[DashboardJobModel]
    channel_monitor: DashboardChannelMonitorModel
    balance_alert_threshold: int = Field(ge=1)


class DashboardModel(BaseModel):
    refreshed_at: datetime
    categories: list[DashboardCategoryModel]
    overall_success_rate: float
    pending_approvals: int
    trend: list[DashboardTrendPointModel]
    operations: DashboardOperationsModel | None = None


class ReportingRowModel(BaseModel):
    period_start: date
    dim_value: str
    dim_label: str
    total: int
    total_segments: int
    delivered: int
    failed: int
    unknown: int
    success_rate: float


class ReportingSummaryModel(BaseModel):
    total: int
    total_segments: int
    delivered: int
    failed: int
    unknown: int
    success_rate: float


class ReportingDimSummaryModel(BaseModel):
    """维度级区间汇总；success_rate 为服务端 stats.py 口径。"""

    dim_value: str
    dim_label: str
    total: int
    total_segments: int
    delivered: int
    failed: int
    unknown: int
    success_rate: float

    is_other: bool


class ReportingTrendSeriesModel(BaseModel):
    dim_value: str
    dim_label: str
    total: list[int]
    total_segments: list[int]
    is_other: bool


class ReportingTrendModel(BaseModel):
    periods: list[date]
    series: list[ReportingTrendSeriesModel]


class ReportingModel(BaseModel):
    granularity: Granularity
    group_by: GroupBy
    category: ReportCategory
    start: date
    end: date
    can_export_decrypted: bool
    summary: ReportingSummaryModel
    dim_summary: list[ReportingDimSummaryModel]
    items: list[ReportingRowModel]
    total: int
    page: int
    size: int
    metric: ReportMetric
    dimension_total: int
    trend: ReportingTrendModel


async def get_export_service(_actor: WebActor) -> ExportService:
    settings = get_settings()
    repository = SqlExportRepository(settings)
    crypto = CryptoService.from_settings(settings)
    try:
        retention_days = await repository.retention_days()
    except (TimeoutError, SqlAlchemyTimeoutError):
        raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "导出状态暂不可用") from None
    return ExportService(repository, crypto, retention_days=retention_days)


def get_export_step_up_service(
    _actor: WebActor,
    facade: Annotated[AuthFacade, Depends(get_auth_facade)],
) -> ExportStepUpService:
    settings = get_settings()

    async def audit_step_up(event: AuditEvent) -> None:
        async with database_engine(settings.database_url).begin() as connection:
            await insert_audit(connection, event)

    return ExportStepUpService(
        facade,
        redis_client(settings.redis_auth_url),
        audit_sink=audit_step_up,
    )


def get_dashboard_service(_actor: WebActor) -> DashboardService:
    register_task_modules()
    specs = tuple(JOB_SPECS[name] for name in sorted(JOB_SPECS))
    return DashboardService(
        SqlDashboardRepository(),
        specs,
        current_alerts=CurrentAlertService(SqlCurrentAlertRepository(), specs),
    )


def get_balance_repository(_actor: WebActor) -> SqlDashboardRepository:
    return SqlDashboardRepository()


def get_reporting_service(_actor: WebActor) -> ReportingService:
    return ReportingService(SqlReportingRepository())


def get_export_codec(_actor: WebActor) -> ExportFileCodec:
    settings = get_settings()
    return ExportFileCodec(
        CryptoService.from_settings(settings),
        settings.export_storage_dir,
    )


def _request_filters(value: ExportFiltersModel) -> ExportRequestFilters:
    return ExportRequestFilters(**value.model_dump())


def _response(task: ExportTaskInfo) -> ExportTaskModel:
    available = (
        task.status == "done"
        and task.file_path is not None
        and task.expires_at is not None
        and task.expires_at > datetime.now(UTC)
    )
    return ExportTaskModel(
        id=task.public_id,
        status=cast(Literal["pending", "running", "done", "failed"], task.status),
        decrypted=task.decrypted,
        row_count=task.row_count,
        download_url=(
            f"/api/v1/web/reports/export/{task.public_id}/download" if available else None
        ),
        expires_at=task.expires_at,
        created_at=task.created_at,
    )


def _dashboard_response(snapshot: DashboardSnapshot) -> DashboardModel:
    operations = snapshot.operations
    return DashboardModel(
        refreshed_at=snapshot.refreshed_at,
        categories=[
            DashboardCategoryModel.model_validate(item, from_attributes=True)
            for item in snapshot.categories
        ],
        overall_success_rate=snapshot.overall_success_rate,
        pending_approvals=snapshot.pending_approvals,
        trend=[
            DashboardTrendPointModel.model_validate(item, from_attributes=True)
            for item in snapshot.trend
        ],
        operations=(
            DashboardOperationsModel(
                current_balance=operations.current_balance,
                balances=[
                    DashboardBalancePointModel.model_validate(
                        item,
                        from_attributes=True,
                    )
                    for item in operations.balances
                ],
                alerts=[
                    DashboardAlertModel.model_validate(item, from_attributes=True)
                    for item in operations.alerts
                ],
                dispositions=DashboardDispositionsModel(
                    uncertain=operations.uncertain,
                    unmatched=operations.unmatched,
                    callback_dead=operations.callback_dead,
                ),
                jobs=[
                    DashboardJobModel.model_validate(item, from_attributes=True)
                    for item in operations.jobs
                ],
                channel_monitor=DashboardChannelMonitorModel(
                    realtime_queue=operations.realtime_queue,
                    bulk_queue=operations.bulk_queue,
                    qps_used=operations.qps_used,
                    qps_rate=operations.qps_rate,
                    reserved_realtime_qps=operations.reserved_realtime_qps,
                    stale=operations.channel_stale,
                    degraded_reason=operations.degraded_reason,
                ),
                balance_alert_threshold=operations.balance_alert_threshold,
            )
            if operations is not None
            else None
        ),
    )


def _reporting_response(result: ReportingResult) -> ReportingModel:
    return ReportingModel(
        granularity=result.granularity,
        group_by=result.group_by,
        category=result.category,
        start=result.start,
        end=result.end,
        can_export_decrypted=result.can_export_decrypted,
        total=result.total,
        page=result.page,
        size=result.size,
        metric=result.metric,
        dimension_total=result.dimension_total,
        trend=ReportingTrendModel.model_validate(result.trend, from_attributes=True),
        summary=ReportingSummaryModel.model_validate(
            result.summary,
            from_attributes=True,
        ),
        dim_summary=[
            ReportingDimSummaryModel.model_validate(item, from_attributes=True)
            for item in result.dim_summary
        ],
        items=[
            ReportingRowModel.model_validate(item, from_attributes=True) for item in result.items
        ],
    )


@router.get(
    "/balance",
    dependencies=[Depends(require_admin_actor)],
    response_model=BalanceSnapshotModel,
    responses={401: ERROR_RESPONSE, 403: ERROR_RESPONSE},
)
async def get_balance(
    repository: Annotated[SqlDashboardRepository, Depends(get_balance_repository)],
    claims: WebActor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> BalanceSnapshotModel:
    """管理员顶栏仅取余额事实；未知余额保持 null。"""

    if claims.role != "admin":
        raise ApiError(403, "FORBIDDEN", "仅管理员可查询平台余额", None)
    snapshot = await repository.load_balance()
    return BalanceSnapshotModel(
        current_balance=snapshot.current_balance,
        checked_at=snapshot.checked_at,
    )


@router.get(
    "/dashboard",
    response_model=DashboardModel,
    response_model_exclude_none=True,
    responses={401: ERROR_RESPONSE},
)
async def get_dashboard(
    service: Annotated[DashboardService, Depends(get_dashboard_service)],
    claims: WebActor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> DashboardModel:
    return _dashboard_response(await service.get(role=claims.role, dept=claims.dept))


@router.get(
    "/stats",
    response_model=ReportingModel,
    responses={400: ERROR_RESPONSE, 401: ERROR_RESPONSE, 503: ERROR_RESPONSE},
)
async def get_reporting_stats(
    service: Annotated[ReportingService, Depends(get_reporting_service)],
    claims: WebActor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    granularity: Granularity = "day",
    group_by: GroupBy = "app",
    category: ReportCategory = "all",
    is_test: Annotated[bool | None, BeforeValidator(_blank_is_test_means_all), Query()] = None,
    start: date | None = None,
    end: date | None = None,
    page: Annotated[int, Query(ge=1, le=PAGE_MAX)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
    sort: ReportSort = "period_start",
    order: ReportOrder = "desc",
    metric: ReportMetric = "total",
) -> ReportingModel:
    try:
        result = await service.get(
            granularity=granularity,
            group_by=group_by,
            category=category,
            start=start,
            end=end,
            role=claims.role,
            dept=claims.dept,
            page=page,
            size=size,
            sort=sort,
            order=order,
            metric=metric,
            is_test=is_test,
        )
    except ReportFilterNotReady as error:
        raise ApiError(
            503,
            "REPORT_FILTER_NOT_READY",
            "筛选数据尚未就绪",
            {
                "start": error.start.isoformat(),
                "end": error.end.isoformat(),
                "missing_date": error.missing_date.isoformat(),
            },
        ) from None
    except ValueError as error:
        raise ApiError(400, "INVALID_PARAM", str(error), None) from None
    return _reporting_response(result)


@router.post(
    "/export",
    response_model=ExportTaskModel,
    status_code=status.HTTP_202_ACCEPTED,
    responses={400: ERROR_RESPONSE, 401: ERROR_RESPONSE, 403: ERROR_RESPONSE},
)
@audited("export_create")
async def create_export(
    payload: ExportCreateModel,
    service: Annotated[ExportService, Depends(get_export_service)],
    claims: WebActor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> ExportTaskModel:
    try:
        task = await service.create(
            _request_filters(payload.filters),
            decrypted=payload.decrypted,
            principal=claims.principal,
        )
    except ExportForbidden as error:
        raise ApiError(403, "FORBIDDEN", str(error), None) from None
    except (ExportTooLarge, ValueError) as error:
        raise ApiError(400, "INVALID_PARAM", str(error), None) from None
    return _response(task)


@router.get(
    "/export/{public_id}",
    response_model=ExportTaskModel,
    responses={404: ERROR_RESPONSE},
)
async def get_export(
    public_id: UUID,
    service: Annotated[ExportService, Depends(get_export_service)],
    claims: WebActor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> ExportTaskModel:
    try:
        return _response(
            await service.get(
                public_id,
                principal=claims.principal,
            )
        )
    except ExportNotFound as error:
        raise ApiError(404, "NOT_FOUND", str(error), None) from None
    except (TimeoutError, SqlAlchemyTimeoutError):
        raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "导出状态暂不可用") from None


@router.post(
    "/export/{public_id}/step-up",
    dependencies=[Depends(require_approver_actor)],
    response_model=ExportStepUpResponseModel,
    responses={
        400: ERROR_RESPONSE,
        401: ERROR_RESPONSE,
        403: ERROR_RESPONSE,
        404: ERROR_RESPONSE,
        423: ERROR_RESPONSE,
        429: ERROR_RESPONSE,
        503: ERROR_RESPONSE,
    },
)
@audited("export_step_up")
async def export_step_up(
    public_id: UUID,
    payload: ExportStepUpRequestModel,
    request: Request,
    export_service: Annotated[ExportService, Depends(get_export_service)],
    step_up_service: Annotated[
        ExportStepUpService,
        Depends(get_export_step_up_service),
    ],
    claims: WebActor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> ExportStepUpResponseModel:
    try:
        task = await export_service.get(
            public_id,
            principal=claims.principal,
        )
    except ExportNotFound as error:
        raise ApiError(404, "NOT_FOUND", str(error), None) from None
    except (SQLAlchemyError, OSError, TimeoutError):
        raise ApiError(503, "AUTH_SESSION_UNAVAILABLE", "二次认证授权暂不可用", None) from None
    if not task.decrypted:
        raise ApiError(400, "INVALID_PARAM", "掩码导出不需要二次认证", None)
    try:
        token = await step_up_service.issue(
            claims=claims,
            password=payload.password.get_secret_value(),
            ip=_ip(request),
            public_id=public_id,
        )
    except ExportStepUpExpired:
        raise ApiError(401, "STEP_UP_REQUIRED", "二次认证失败", None) from None
    except (RedisError, SQLAlchemyError, OSError, TimeoutError):
        raise ApiError(503, "AUTH_SESSION_UNAVAILABLE", "二次认证授权暂不可用", None) from None
    return ExportStepUpResponseModel(token=token)


class _ExportDownloadResponse(StreamingResponse):
    def __init__(self, resource: PreparedExportDownload, public_id: UUID) -> None:
        self.resource = resource
        super().__init__(
            resource.iter_decrypted(),
            media_type="text/csv; charset=utf-8",
            headers={
                "Cache-Control": "no-store",
                "Content-Disposition": f'attachment; filename="sms-export-{public_id}.csv"',
            },
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """即使迭代尚未开始或 ASGI 发送失败，也立即释放已验证资源。"""
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.resource.close()


async def _prepare_export_download(
    codec: ExportFileCodec,
    task: ExportTaskInfo,
) -> PreparedExportDownload:
    if task.file_path is None:
        raise ExportNotFound("导出文件不存在或已过期")
    work = asyncio.create_task(
        run_in_threadpool(
            codec.prepare_download,
            task.file_path,
            expected_task_id=task.id,
        )
    )
    try:
        prepared = await asyncio.shield(work)
    except (OSError, ValueError, InvalidTag) as error:
        raise ExportNotFound("导出文件不存在、不可用或已过期") from error
    except BaseException:
        # 客户端取消不会让线程结果遗失；迟到句柄也必须显式关闭。
        def close_late(result: asyncio.Task[PreparedExportDownload]) -> None:
            if not result.cancelled() and result.exception() is None:
                result.result().close()

        work.add_done_callback(close_late)
        raise
    if prepared.row_count is not None and prepared.row_count != task.row_count:
        prepared.close()
        raise ExportNotFound("导出文件不存在、不可用或已过期")
    return prepared


@router.get(
    "/export/{public_id}/download",
    response_class=StreamingResponse,
    responses={400: ERROR_RESPONSE, 401: ERROR_RESPONSE, 404: ERROR_RESPONSE, 503: ERROR_RESPONSE},
)
async def download_export(
    public_id: UUID,
    request: Request,
    service: Annotated[ExportService, Depends(get_export_service)],
    codec: Annotated[ExportFileCodec, Depends(get_export_codec)],
    step_up_service: Annotated[ExportStepUpService, Depends(get_export_step_up_service)],
    claims: WebActor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    auth: Annotated[AuthFacade, Depends(get_auth_facade)],
    export_step_up_token: Annotated[
        str | None,
        Header(alias="X-Export-Step-Up", min_length=1, max_length=256),
    ] = None,
) -> StreamingResponse:
    prepared: PreparedExportDownload | None = None
    response_owns_resource = False
    try:
        task = await service.precheck_downloadable(public_id, principal=claims.principal)
        if task.decrypted and export_step_up_token is None:
            raise ExportStepUpExpired("明文导出需要二次认证")
        prepared = await _prepare_export_download(codec, task)
        if task.decrypted:
            assert export_step_up_token is not None
            await step_up_service.consume(
                export_step_up_token,
                claims=claims,
                ip=_ip(request),
                public_id=public_id,
            )
        authorization = ExportDownloadAuthorization.from_claims(claims)

        def check_file() -> None:
            assert prepared is not None
            try:
                prepared.assert_current()
            except (OSError, ValueError, InvalidTag) as error:
                raise ExportNotFound("导出文件不存在、不可用或已过期") from error

        async def recheck_session(connection: AsyncConnection) -> None:
            if credentials is None:
                raise ApiError(401, "UNAUTHORIZED", "登录会话已失效", None)

            async def load_authority(account_id: int, identity_id: int) -> PlatformAccount:
                return await load_security_session_from_connection(
                    connection,
                    account_id,
                    identity_id,
                )

            fresh = await auth.verify(
                credentials.credentials,
                security_session_loader=load_authority,
            )
            if (
                ExportDownloadAuthorization.from_claims(fresh) != authorization
                or fresh.jti != claims.jti
            ):
                raise ApiError(401, "UNAUTHORIZED", "登录会话已变化", None)

        await service.get_downloadable(
            public_id,
            authorization=authorization,
            expected=task,
            check_file=check_file,
            recheck_session=recheck_session,
            ip=_ip(request),
        )
        response = _ExportDownloadResponse(prepared, public_id)
        response_owns_resource = True
        return response
    except ExportStepUpExpired as error:
        raise ApiError(401, "STEP_UP_REQUIRED", str(error), None) from None
    except RedisError:
        raise ApiError(
            503, "AUTH_SESSION_UNAVAILABLE", "下载二次认证状态暂不可用", None
        ) from None
    except ExportNotFound:
        raise ApiError(404, "NOT_FOUND", "导出文件不存在、不可用或已过期", None) from None
    except (SQLAlchemyError, OSError, TimeoutError):
        raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "下载状态暂不可用", None) from None
    finally:
        if prepared is not None and not response_owns_resource:
            prepared.close()


def _ip(request: Request) -> str:
    return trusted_client_ip(request)
