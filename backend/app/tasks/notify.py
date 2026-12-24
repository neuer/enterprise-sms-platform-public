"""仅在已启用 v2 回调的 callback worker 注册。"""

from __future__ import annotations

from celery.exceptions import Reject
from sqlalchemy.exc import SQLAlchemyError

from app.channels.reference import CALLBACK_TASK, Reference
from app.core.runtime_resources import database_engine
from app.core.worker_runtime import run_worker_async
from app.notify.callback import deliver
from app.services.app_management import CallbackUrlValidator
from app.services.crypto import CryptoService
from app.services.runtime_policy import SqlRuntimePolicyLoader
from app.settings import get_settings
from app.tasks import celery_app
from app.tasks.callback_worker import _callback_transport


async def _deliver(ref: Reference) -> None:
    """只可用回调职责的连接、证书与策略。"""
    settings = get_settings()
    if (
        settings.sms_component != "worker"
        or settings.db_runtime_role != "callback"
        or settings.redis_broker_role != "callback"
        or not settings.notify_flags["callback_v2"]
    ):
        raise PermissionError("callback unavailable")
    policy = await SqlRuntimePolicyLoader(settings).load()
    validator = CallbackUrlValidator(
        policy.callback_allow_cidrs,
        deployment_allow_cidrs=settings.callback_egress_networks,
        deployment_allow_ports=settings.callback_egress_port_set,
        allow_http=settings.environment != "production",
    )
    await deliver(
        database_engine(settings.database_url_for("callback")),
        ref,
        CryptoService.from_settings(settings),
        validator,
        _callback_transport(),
        policy.callback_timeout_seconds,
    )


@celery_app.task(name=CALLBACK_TASK, bind=True, ignore_result=True)  # type: ignore[untyped-decorator]
def deliver_callback(self: object, **kwargs: object) -> None:
    """由任务基类校验来源，再按数据库的完整引用领取。"""
    ref = Reference.parse(kwargs)
    req = getattr(self, "request", None)
    if not req or req.called_directly or req.id != str(ref.id):
        raise Reject("invalid reference", requeue=False)
    try:
        run_worker_async(_deliver(ref))
    except (SQLAlchemyError, OSError, RuntimeError, ValueError, TimeoutError):
        raise Reject("callback awaits reconciliation", requeue=False) from None
