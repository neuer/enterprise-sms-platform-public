"""FastAPI 应用入口。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp

from app.api.admin import router as admin_router
from app.api.admin_step_up import router as admin_step_up_router
from app.api.approvals import router as approvals_router
from app.api.apps import router as apps_router
from app.api.auth import router as auth_router
from app.api.auth_providers import router as auth_providers_router
from app.api.blacklist import router as blacklist_router
from app.api.callbacks import router as callbacks_router
from app.api.messages import router as messages_router
from app.api.metrics import router as metrics_router
from app.api.ops import router as ops_router
from app.api.replies import router as replies_router
from app.api.reports import router as reports_router
from app.api.resend_supplement import router as resend_supplement_router
from app.api.sensitive_words import router as sensitive_words_router
from app.api.signs import router as signs_router
from app.api.templates import router as templates_router
from app.api.users import router as users_router
from app.api.web_messages import router as web_messages_router
from app.build_info import APP_VERSION
from app.core.auth.admission import drain_login_admissions
from app.core.auth.admission_policy import get_admission_policy_runtime
from app.core.auth.session_policy_sync import get_auth_session_policy_runtime
from app.core.auth.transition_sync import (
    create_auth_transition_reconciler,
    require_writer_lease_budget,
)
from app.core.bounded_executor import close_bounded_executor
from app.core.correlation import CorrelationIdMiddleware
from app.core.errors import (
    ApiError,
    api_error_handler,
    http_exception_handler,
    internal_error_handler,
    validation_error_handler,
)
from app.core.health import create_readiness_probe
from app.core.jobtrack import create_default_heartbeat_service
from app.core.request_limits import RequestBodyLimitMiddleware
from app.core.runtime_resources import (
    close_runtime_resources,
    configure_runtime_resources,
)
from app.core.runtime_telemetry import create_runtime_monitor
from app.services.usage_ledger.projection import cancel_active_rebuild_tasks
from app.settings import Settings, get_settings
from app.tasks import register_task_modules
from app.tasks.scheduler import load_and_apply_job_intervals

LOGGER = logging.getLogger(__name__)


class StartupConfigGate:
    """数据库恢复后只执行一次启动配置加载，成功前 readyz 保持失败。"""

    def __init__(self, loader: Callable[[], Awaitable[None]]) -> None:
        self.loader = loader
        self.loaded = False
        self.lock = asyncio.Lock()

    async def ensure(self) -> None:
        if self.loaded:
            return
        async with self.lock:
            if self.loaded:
                return
            await self.loader()
            self.loaded = True


def create_lifespan(
    settings: Settings,
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """构造使用唯一 Settings 来源的应用 lifespan。"""

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        """在 API 进程内启动和关闭后台任务心跳巡检。"""

        selected = getattr(application.state, "settings", settings)
        configure_runtime_resources(selected, component="api")
        require_writer_lease_budget(selected)
        heartbeat = None
        runtime_monitor = None
        session_policy = None
        admission_policy = None
        transition_audit = None
        pressure_watch = None
        bridge_watch = None
        approval_watch = None
        try:
            register_task_modules()
            startup_gate: StartupConfigGate = application.state.startup_config_gate
            try:
                await startup_gate.ensure()
            except Exception as error:
                LOGGER.warning(
                    "startup_configuration_not_ready",
                    extra={"error_type": type(error).__name__},
                )
            heartbeat = create_default_heartbeat_service()
            if any(selected.notify_flags.values()) and not selected.is_production:
                from app.services.notify.shadow import Watch

                heartbeat.notify_inspector = Watch(
                    check_heartbeats=selected.notify_flags["publisher"]
                    and (selected.notify_flags["rest_v2"] or selected.notify_flags["mcp"])
                ).scan
            runtime_monitor = create_runtime_monitor()
            policy_runtime = get_auth_session_policy_runtime(selected)
            session_policy = policy_runtime.reconciler
            admission_policy = get_admission_policy_runtime(selected)
            transition_audit = create_auth_transition_reconciler(selected)
            application.state.job_heartbeat = heartbeat
            application.state.runtime_monitor = runtime_monitor
            application.state.auth_session_policy_runtime = policy_runtime
            application.state.auth_session_policy_reconciler = session_policy
            application.state.auth_transition_reconciler = transition_audit
            heartbeat.start()
            runtime_monitor.start()
            session_policy.start()
            admission_policy.start()
            transition_audit.start()
            if selected.notify_flags["rest_v2"] or selected.notify_flags["mcp"]:
                from app.notify.pressure import control_monitor

                pressure_watch = asyncio.create_task(control_monitor(selected))
            # 入口停用后仍要释放历史草稿占用。巡检自行核对旧库和迁移完整性。
            if not selected.is_production:
                from app.services.notify.review import watch

                approval_watch = asyncio.create_task(watch(selected))
            if selected.notify_flags["sms_bridge"] and not selected.is_production:
                from app.services.notify.coordinator import monitor

                bridge_watch = asyncio.create_task(
                    monitor(selected, application.state.notify_slots)
                )
            yield
        finally:
            if approval_watch is not None:
                approval_watch.cancel()
                await asyncio.gather(approval_watch, return_exceptions=True)
            if bridge_watch is not None:
                bridge_watch.cancel()
                await asyncio.gather(bridge_watch, return_exceptions=True)
            if pressure_watch is not None:
                pressure_watch.cancel()
                await asyncio.gather(pressure_watch, return_exceptions=True)
            if admission_policy is not None:
                await admission_policy.stop()
            if session_policy is not None:
                await session_policy.stop()
            if transition_audit is not None:
                await transition_audit.stop()
            if runtime_monitor is not None:
                await runtime_monitor.stop()
            if heartbeat is not None:
                await heartbeat.stop()
            await drain_login_admissions()
            await cancel_active_rebuild_tasks()
            await close_runtime_resources()
            close_bounded_executor()

    return lifespan


def create_app(settings: Settings | None = None) -> FastAPI:
    """创建带版本元数据的 API 应用。"""

    selected_settings = settings or get_settings()
    documentation = None if selected_settings.is_production else "/docs"
    application = FastAPI(
        title="企业短信管理平台 API",
        version=APP_VERSION,
        lifespan=create_lifespan(selected_settings),
        docs_url=documentation,
        redoc_url=None if selected_settings.is_production else "/redoc",
        openapi_url=None if selected_settings.is_production else "/openapi.json",
    )
    startup_gate = StartupConfigGate(lambda: load_and_apply_job_intervals())
    application.state.settings = selected_settings
    application.state.startup_config_gate = startup_gate
    application.state.readiness_probe = create_readiness_probe(
        selected_settings,
        startup_check=startup_gate.ensure,
    )
    application.add_middleware(CorrelationIdMiddleware)
    application.add_middleware(RequestBodyLimitMiddleware)
    hosts = selected_settings.trusted_host_list
    if hosts != ["*"]:
        application.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)
    application.add_exception_handler(ApiError, api_error_handler)  # type: ignore[arg-type]
    application.add_exception_handler(
        RequestValidationError,
        validation_error_handler,  # type: ignore[arg-type]
    )
    application.add_exception_handler(
        StarletteHTTPException,
        http_exception_handler,  # type: ignore[arg-type]
    )
    application.add_exception_handler(Exception, internal_error_handler)
    application.include_router(auth_router)
    application.include_router(auth_providers_router)
    application.include_router(admin_step_up_router)
    application.include_router(admin_router)
    application.include_router(blacklist_router)
    application.include_router(callbacks_router)
    application.include_router(apps_router)
    application.include_router(approvals_router)
    application.include_router(messages_router)
    application.include_router(resend_supplement_router)
    application.include_router(metrics_router)
    application.include_router(ops_router)
    application.include_router(replies_router)
    application.include_router(reports_router)
    application.include_router(sensitive_words_router)
    application.include_router(signs_router)
    application.include_router(templates_router)
    application.include_router(users_router)
    application.include_router(web_messages_router)
    if any(selected_settings.notify_flags.values()):
        from app.notify.admission import Slots

        application.state.notify_slots = Slots()
        if selected_settings.notify_flags["rest_v2"] and not selected_settings.is_production:
            from app.api.notify import router as notify_router

            application.include_router(notify_router)
        if selected_settings.notify_flags["approval"] and not selected_settings.is_production:
            from app.api.notify_review import router as review_router

            application.include_router(review_router)

    @application.get("/livez", tags=["system"])
    async def livez() -> JSONResponse:
        """只证明事件循环仍能处理请求，不访问任何外部依赖。"""

        return JSONResponse(
            content={"status": "alive"},
            headers={"Cache-Control": "no-store"},
        )

    @application.get("/healthz", tags=["system"], deprecated=True)
    async def healthz() -> JSONResponse:
        """兼容旧探针的存活别名；新部署必须使用 livez/readyz。"""

        return JSONResponse(
            content={"status": "ok"},
            headers={"Cache-Control": "no-store"},
        )

    @application.get(
        "/readyz",
        tags=["system"],
        responses={503: {"description": "必要依赖尚未满足接流条件"}},
    )
    async def readyz() -> JSONResponse:
        """检查必要依赖；响应不返回组件名、地址或失败原因。"""

        ready = await application.state.readiness_probe.ready()
        return JSONResponse(
            status_code=200 if ready else 503,
            content={"status": "ready" if ready else "not_ready"},
            headers={"Cache-Control": "no-store"},
        )

    return application


def wrap_fastapi_with_exact_mcp(application: FastAPI) -> ASGIApp:
    """保留应用工厂和 lifespan，仅在授权部署中加载独立协议入口。"""
    settings: Settings = application.state.settings
    if not settings.notify_flags["mcp"] or settings.is_production:
        return application
    from app.mcp.transport import gateway_for

    return gateway_for(application, settings, application.state.notify_slots)


# 滚动回退复用当前 Compose，旧镜像只识别 app.main:app。
# 协议包装必须绑定在同一入口，避免旧命令启动新镜像时漏装 MCP。
http_app = create_app()
gateway = wrap_fastapi_with_exact_mcp(http_app)
app = gateway
