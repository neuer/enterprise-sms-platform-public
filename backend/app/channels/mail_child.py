"""一个 SMTP 进程只有一个执行线程。主线程独立控制截止和连接关闭。"""

from __future__ import annotations

import ctypes
import os
import secrets
import signal
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from time import monotonic
from uuid import UUID

from app.channels import smtp
from app.channels.mail_pipe import CLOSE, PROBE, read, start_id, write
from app.channels.transport import MailSocket


def _serve(sock: socket.socket, pool: ThreadPoolExecutor, nonce: str) -> None:
    """先确认 attempt 归属再接收受保护的业务数据，超时后不接收新命令。"""
    frame = read(sock, None)
    if (
        len(frame) != 4
        or frame[:2] != ["arm", nonce]
        or not isinstance(frame[2], str)
        or type(frame[3]) is not int
    ):
        raise ValueError()
    task = frame[2]
    limit = frame[3] / 1_000_000
    if str(UUID(task)) != task or not 0 < limit - monotonic() <= 10:
        raise ValueError()
    write(sock, ["armed", nonce, task], limit)
    data = read(sock, limit)
    if (
        len(data) != 6
        or data[:3] != ["issue", nonce, task]
        or type(data[3]) is not bool
        or not isinstance(data[4], str)
        or not isinstance(data[5], str)
    ):
        raise ValueError()
    clock = MailSocket(limit)
    clock.timeout()
    future = pool.submit(smtp.run, clock, data[4], data[5], data[3])
    try:
        outcome = future.result(timeout=max(0.0, limit - monotonic()))
    except TimeoutError:
        clock.close()
        # 线程不退出则保持本进程隔离，父进程负责最后的终止与 waitpid。
        future.result(timeout=CLOSE)
        outcome = "unknown"
    if monotonic() >= limit:
        outcome = "unknown"
    write(sock, ["done", nonce, task, outcome], limit + CLOSE)


def main() -> None:
    """Linux 绑定直接父进程生命周期。仅使用继承的本地 socketpair。"""
    parent = os.getppid()
    if sys.platform.startswith("linux"):
        if (
            parent == 1
            or ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) != 0
            or os.getppid() != parent
        ):
            raise SystemExit(2)
    nonce = secrets.token_hex(16)
    with socket.socket(fileno=os.dup(0)) as sock, ThreadPoolExecutor(max_workers=1) as pool:
        pid = os.getpid()
        write(sock, ["ready", pid, start_id(pid), nonce, parent], monotonic() + PROBE)
        while True:
            try:
                _serve(sock, pool, nonce)
            except (OSError, ValueError, EOFError, RuntimeError):
                return


if __name__ == "__main__":
    main()
