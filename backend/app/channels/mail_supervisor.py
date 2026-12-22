"""父监控器独占 SMTP 槽。在确认旧进程已被回收之前禁止启动下一个子进程。"""

from __future__ import annotations

import atexit
import os
import re
import signal
import socket
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass
from threading import BoundedSemaphore
from time import monotonic
from uuid import UUID

from app.channels.invocation import UNKNOWN, Invocation, Material, OutcomeRecord, PolicyError
from app.channels.mail import BUCKET
from app.channels.mail_pipe import CLOSE, GRACE, PROBE, read, start_id, write
from app.channels.transport import MockWire, validate_network
from app.channels.wecom import POST_CHECK
from app.settings import Settings

_ACCEPTED = OutcomeRecord("accepted_by_provider", "PROVIDER_OK")
_ARGV = (sys.executable, "-B", "-m", "app.channels.mail_child")


@dataclass(frozen=True, slots=True)
class Identity:
    pid: int
    started: str
    nonce: str
    attempt: UUID | None


@dataclass(slots=True, repr=False)
class Peer:
    process: subprocess.Popen[bytes]
    stream: socket.socket
    identity: Identity


class Supervisor:
    def __init__(self) -> None:
        self._one = BoundedSemaphore(1)
        self.peer: Peer | None = None

    def event(self, phase: str, identity: Identity) -> None:
        """仅在隔离夹具重载此方法记录无业务载荷的进程时间线。"""

    def _alive(self, expected: Identity) -> bool:
        child = self.peer
        if (
            child is None
            or child.process.pid != expected.pid
            or child.identity != expected
            or not expected.started
            or child.process.poll() is not None
        ):
            return False
        return start_id(expected.pid) == expected.started

    def _join(self, identity: Identity, until: float) -> bool:
        child = self.peer
        if child is None or child.identity != identity or child.process.pid != identity.pid:
            raise RuntimeError("process ownership lost")
        try:
            # POSIX Popen.wait 通过 waitpid 仅回收本进程直接派生的子进程。
            child.process.wait(timeout=max(0.0, until - monotonic()))
        except subprocess.TimeoutExpired:
            return False
        child.stream.close()
        self.peer = None
        self.event("reaped", identity)
        return True

    def _terminate(self, identity: Identity) -> None:
        child = self.peer
        if not child or not self._alive(identity):
            if not self._join(identity, monotonic()):
                raise RuntimeError("isolated process identity mismatch")
            return
        # 此处唯一持有信号量，其他代码无 waitpid 权限。绑定内核 pidfd 后再核一次。
        if sys.platform.startswith("linux") and hasattr(os, "pidfd_open"):
            try:
                fd = os.pidfd_open(identity.pid)
            except ProcessLookupError:
                if not self._join(identity, monotonic() + PROBE):
                    raise RuntimeError("quarantine") from None
                return
            try:
                if self._alive(identity):
                    self.event("kill", identity)
                    with suppress(ProcessLookupError):
                        signal.pidfd_send_signal(fd, signal.SIGKILL)
            finally:
                os.close(fd)
        elif self._alive(identity):
            self.event("kill", identity)
            child.process.kill()
        if not self._join(identity, monotonic() + PROBE):
            raise RuntimeError("unreaped mail process")

    def _start(self, until: float) -> Peer:
        if self.peer is not None:
            raise RuntimeError("slot occupied")
        left, right = socket.socketpair()
        with right:
            try:
                process = subprocess.Popen(
                    _ARGV,
                    stdin=right.fileno(),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                )
            except OSError:
                left.close()
                raise
        pid = process.pid
        # Popen 成功即占槽。读取内核启动标识也可能失败，未核身时只能关管道并等待。
        child = Peer(process, left, Identity(pid, "", "", None))
        self.peer = child
        try:
            child.identity = Identity(pid, start_id(pid), "", None)
            self.event("spawn", child.identity)
            hello = read(left, min(until, monotonic() + PROBE))
            if (
                len(hello) != 5
                or hello[:3] != ["ready", pid, child.identity.started]
                or hello[4] != os.getpid()
                or not isinstance(hello[3], str)
                or not re.fullmatch("[0-9a-f]{32}", hello[3])
            ):
                raise RuntimeError("child probe failed")
            child.identity = Identity(pid, child.identity.started, hello[3], None)
            self.event("ready", child.identity)
            return child
        except (OSError, EOFError, ValueError, RuntimeError):
            with suppress(OSError):
                child.stream.shutdown(socket.SHUT_RDWR)
            if child.identity.started:
                self._terminate(child.identity)
            else:
                self._join(child.identity, min(until, monotonic() + PROBE))
            raise

    def _quarantine(self, identity: Identity, until: float) -> None:
        self.event("isolate", identity)
        if self.peer and self.peer.identity == identity:
            with suppress(OSError):
                self.peer.stream.shutdown(socket.SHUT_RDWR)
        if not self._join(identity, until + GRACE):
            self._terminate(identity)
        self._start(monotonic() + PROBE)

    def issue(self, permit: Invocation, material: Material, mock: bool) -> OutcomeRecord:
        """只允许一次 issue 帧。失联、部分写和关闭超时均不给业务代码二次尝试机会。"""
        if permit.channel != "email" or permit.bucket != BUCKET:
            return POST_CHECK
        permit.consume("email")
        if not self._one.acquire(blocking=False):
            return UNKNOWN
        try:
            if self.peer is not None:
                if self.peer.process.poll() is not None:
                    self._join(self.peer.identity, monotonic())
                elif not self.peer.identity.nonce or self.peer.identity.attempt is not None:
                    # 未完成握手或旧尝试未回收，不能发业务帧，也不能创建替身。
                    return UNKNOWN
            child = self.peer or self._start(permit.expires)
            nonce = child.identity.nonce
            idle = child.identity
            task = str(permit.attempt_id)
            current = Identity(idle.pid, idle.started, nonce, permit.attempt_id)
            child.identity = current
            try:
                write(
                    child.stream,
                    ["arm", nonce, task, int(permit.expires * 1_000_000)],
                    permit.expires,
                )
                if read(child.stream, permit.expires) != ["armed", nonce, task] or not self._alive(
                    current
                ):
                    raise RuntimeError("arm failed")
                self.event("armed", current)
                write(
                    child.stream,
                    ["issue", nonce, task, mock, material.target, material.rendered],
                    permit.expires,
                )
                try:
                    result = read(child.stream, permit.expires + CLOSE)
                except TimeoutError:
                    self.event("close_timeout", current)
                    raise
                if len(result) != 4 or result[:3] != ["done", nonce, task]:
                    raise RuntimeError("foreign attempt")
                child.identity = idle
                self.event("complete", current)
                if monotonic() >= permit.expires:
                    return UNKNOWN
                return (
                    _ACCEPTED
                    if result[3] == "accepted"
                    else POST_CHECK
                    if result[3] == "policy"
                    else UNKNOWN
                )
            except (OSError, ValueError, EOFError, RuntimeError):
                self._quarantine(current, min(permit.expires + CLOSE, monotonic()))
                return UNKNOWN
        except (OSError, ValueError, EOFError, RuntimeError):
            return UNKNOWN
        finally:
            self._one.release()

    def close(self) -> None:
        with self._one:
            if self.peer:
                child = self.peer
                with suppress(OSError):
                    child.stream.shutdown(socket.SHUT_RDWR)
                if not self._join(child.identity, monotonic() + CLOSE):
                    self._terminate(child.identity)


_POOL = Supervisor()
atexit.register(_POOL.close)


def deliver(
    settings: Settings, permit: Invocation, material: Material, wire: MockWire | None
) -> OutcomeRecord:
    """工作器并发锁定为一。父进程独立于 SMTP 线程和会话 socket 做超时核身。"""
    try:
        validate_network(settings, wire)
        return _POOL.issue(permit, material, settings.channel_mock)
    except PolicyError:
        return UNKNOWN
