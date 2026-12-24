"""单槽 Celery 通道进程。专用应用不导入普通任务包，不需要 v1 身份或数据密钥。"""

from __future__ import annotations

import logging

from celery import Celery
from celery.exceptions import Reject
from kombu import Exchange, Queue  # type: ignore[import-untyped]

from app.channels.reference import CHANNEL_TASK, QUEUE, Reference
from app.core.broker_authorization import BrokerTask, broker_transport_options
from app.settings import Settings, get_settings

WORKER_ARGS = (
    "worker",
    "-Q",
    "channel",
    "-c",
    "1",
    "--pool=prefork",
    "--prefetch-multiplier=1",
    "--max-memory-per-child=327680",
    "--without-gossip",
    "--without-mingle",
    "--without-heartbeat",
    "--loglevel=CRITICAL",
)


class ChannelDelivery(BrokerTask):
    name = CHANNEL_TASK
    ignore_result = True
    acks_late = True

    def run(self, **kwargs: object) -> None:
        """Celery 的 before_start 校验来源，最终执行仍由数据库独立核权。"""
        settings = get_settings()
        ref = Reference.parse(kwargs)
        if (
            settings.sms_component != "channel"
            or settings.redis_broker_role != QUEUE
            or settings.db_runtime_role != "channel"
            or not settings.notify_flags["channel"]
            or self.request.called_directly
            or self.request.id != str(ref.id)
        ):
            raise Reject("channel unavailable", requeue=False)
        from sqlalchemy.exc import SQLAlchemyError

        from app.channels.delivery import deliver
        from app.core.worker_runtime import run_worker_async

        try:
            run_worker_async(deliver(settings, ref))
        except (OSError, SQLAlchemyError, RuntimeError, ValueError, TimeoutError):
            # 任何不确定结果只由受限数据库回收逻辑处理。禁止 Broker 立即重投。
            raise Reject("channel result awaits reconciliation", requeue=False) from None


def build_worker(settings: Settings) -> Celery:
    """只消费指定 Redis 队列。普通任务、远程控制及隐式队列均不可用。"""
    if (
        settings.sms_component != "channel"
        or settings.redis_broker_role != QUEUE
        or settings.db_runtime_role != "channel"
    ):
        raise ValueError("channel component required")
    broker = settings.redis_broker_url
    app = Celery(
        "qingluan_channel", broker=broker, task_cls=BrokerTask, set_as_current=False, fixups=[]
    )
    app.conf.update(
        timezone="Asia/Shanghai",
        enable_utc=True,
        accept_content=["json"],
        task_serializer="json",
        result_serializer="json",
        task_ignore_result=True,
        task_store_errors_even_if_ignored=False,
        task_acks_late=True,
        task_reject_on_worker_lost=False,
        worker_concurrency=1,
        worker_max_memory_per_child=327680,
        worker_prefetch_multiplier=1,
        worker_enable_remote_control=False,
        worker_send_task_events=False,
        task_send_sent_event=False,
        task_create_missing_queues=False,
        broker_connection_retry_on_startup=True,
        broker_use_ssl=settings.redis_tls_options or False,
        task_default_queue=QUEUE,
        task_default_exchange=QUEUE,
        task_default_routing_key=QUEUE,
        # broker 不得重新入队。失联只按数据库租约和开始调用事实恢复。
        broker_transport_options={**broker_transport_options(QUEUE), "ack_emulation": False},
        result_backend_transport_options={"global_keyprefix": "result:channel:"},
        task_queues=(Queue(QUEUE, Exchange(QUEUE), routing_key=QUEUE, no_declare=True),),
    )
    app.finalize()
    for name in tuple(app.tasks):
        app.tasks.unregister(name)
    app.register_task(ChannelDelivery())
    if set(app.tasks) != {CHANNEL_TASK}:
        raise RuntimeError("unexpected channel registration")
    return app


def main() -> None:
    """拒绝命令行覆盖资源锁和队列。运行事实以 PG 受控证据记录。"""
    import sys

    if sys.argv[1:]:
        raise SystemExit(2)
    logging.disable(logging.CRITICAL)
    settings = get_settings()
    build_worker(settings).worker_main(list(WORKER_ARGS))


if __name__ == "__main__":
    main()
