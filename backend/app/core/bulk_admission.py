"""bulk 后台工作共享单个非阻塞准入槽，给发送保留 prefork 执行资源。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from contextvars import ContextVar
from functools import wraps
from typing import TYPE_CHECKING

from celery import current_task

from app.core.bounded_executor import BoundedWorkScope, bounded_work_scope
from app.core.jobtrack import SqlJobMonitorLease
from app.core.worker_runtime import (
    WorkerCancellationPending,
    defer_worker_cleanup,
    run_worker_async,
)

if TYPE_CHECKING:
    from app.settings import Settings

_ACTIVE: ContextVar[bool] = ContextVar("bulk_background_admitted", default=False)
_DEFERRED_ASYNC_CLEANUPS: set[asyncio.Task[None]] = set()


class BulkTaskBusy(RuntimeError):
    """已有 bulk 后台任务运行；延期前未领取任何业务事实。"""


class SqlBulkTaskLease(SqlJobMonitorLease):
    """复用专用 PG 会话 advisory 锁；进程/连接退出即释放，无过期尾部。"""

    LOCK_NAME = "sms-platform:bulk-background-admission"


def bulk_task_admission[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    """在 tracked_job 外层准入；争用时由 Celery 延期，既有业务租约保持权威。"""

    @wraps(function)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        if _ACTIVE.get():
            return function(*args, **kwargs)
        with bounded_work_scope() as work:
            return admitted(work, *args, **kwargs)

    def admitted(work: BoundedWorkScope, *args: P.args, **kwargs: P.kwargs) -> R:
        lease = SqlBulkTaskLease()

        async def release_after_work() -> None:
            await work.wait_finished()
            await lease.release()

        token = None
        release_inline = True
        try:
            if not run_worker_async(lease.try_acquire()):
                # 只把稳定异常类型交给 Celery；不在执行槽内等待锁，不记录业务成功。
                busy = BulkTaskBusy("bulk background slot busy")
                if not current_task:
                    # 手动 job.trigger 通过 OutboxExecutor 调用 task.run，无 Celery task 上下文。
                    # 异常交回现有 Outbox 失败/重投租约，仍不能把本次未执行记为成功。
                    raise busy
                raise current_task.retry(exc=busy, countdown=30, max_retries=60)
            token = _ACTIVE.set(True)
            return function(*args, **kwargs)
        except WorkerCancellationPending as error:
            release_inline = False
            defer_worker_cleanup(error, release_after_work())
            raise
        finally:
            if token is not None:
                _ACTIVE.reset(token)
            if release_inline:
                if work.has_pending:
                    defer_worker_cleanup(None, release_after_work())
                else:
                    run_worker_async(lease.release())

    return wrapper


@asynccontextmanager
async def async_bulk_task_admission(
    settings: Settings | None = None,
) -> AsyncIterator[None]:
    """在异步消费者内非阻塞获取单槽准入锁；繁忙时抛出 BulkTaskBusy。"""

    if _ACTIVE.get():
        yield
        return
    with bounded_work_scope() as work:
        lease = SqlBulkTaskLease() if settings is None else SqlBulkTaskLease(settings)

        async def release_after_work() -> None:
            await work.wait_finished()
            await lease.release()

        if not await lease.try_acquire():
            raise BulkTaskBusy("bulk background slot busy")
        token = _ACTIVE.set(True)
        try:
            yield
        finally:
            _ACTIVE.reset(token)
            current = asyncio.current_task()
            cancelling = current is not None and current.cancelling() > 0
            if work.has_pending or cancelling:
                register_deferred_bulk_cleanup(release_after_work())
            else:
                await lease.release()


def register_deferred_bulk_cleanup(
    coro: Coroutine[object, object, None],
) -> asyncio.Task[None]:
    """登记需要在后台完成并参与关闭排水的异步清理任务。"""

    try:
        cleanup = asyncio.get_running_loop().create_task(coro)
    except BaseException:
        coro.close()
        raise
    _DEFERRED_ASYNC_CLEANUPS.add(cleanup)
    cleanup.add_done_callback(_DEFERRED_ASYNC_CLEANUPS.discard)
    return cleanup


def discard_deferred_bulk_cleanups() -> None:
    """fork 后丢弃继承自父进程的延迟清理任务集合。"""

    _DEFERRED_ASYNC_CLEANUPS.clear()


async def drain_deferred_bulk_cleanups() -> None:
    """等待当前事件循环上挂起的 bulk 延迟清理任务收敛，防止遗漏会话锁释放。"""

    running = asyncio.get_running_loop()
    errors: list[BaseException] = []
    while _DEFERRED_ASYNC_CLEANUPS:
        current_tasks: list[asyncio.Task[None]] = []
        for task in tuple(_DEFERRED_ASYNC_CLEANUPS):
            if task.done() or task.get_loop() is not running or task.get_loop().is_closed():
                _DEFERRED_ASYNC_CLEANUPS.discard(task)
            else:
                current_tasks.append(task)
        if not current_tasks:
            break
        results = await asyncio.gather(*current_tasks, return_exceptions=True)
        for task in current_tasks:
            _DEFERRED_ASYNC_CLEANUPS.discard(task)
        for result in results:
            if isinstance(result, BaseException) and not isinstance(
                result, asyncio.CancelledError
            ):
                errors.append(result)
    if errors:
        raise errors[0]
