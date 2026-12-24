"""一次性 Mock 进程故障注入。仅首个邮件会话无响应，替换进程使用原始模块。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from time import monotonic_ns
from unittest.mock import patch

# 仅由外部一次性容器通过标准命令传入，不加入任何运行镜像或业务入口。
_STUCK = """
import time
from app.channels import mail_child, smtp
def stuck(clock, recipient, body, mock):
    if not mock:
        raise RuntimeError()
    time.sleep(120)
    raise TimeoutError()
smtp.run = stuck
mail_child.main()
"""


@contextmanager
def install() -> Iterator[None]:
    """记录身份摘要、PID 和单调时刻，不采集地址、消息和任何令牌。"""
    from app.channels import mail_supervisor as parent

    launch = patch.object(parent, "_ARGV", (sys.executable, "-B", "-c", _STUCK))

    def observe(self: parent.Supervisor, phase: str, identity: parent.Identity) -> None:
        if phase == "armed":
            launch.stop()
        event = {
            "ns": monotonic_ns(),
            "phase": phase,
            "pid": identity.pid,
            "start": identity.started,
            "nonce": hashlib.sha256(identity.nonce.encode()).hexdigest()[:16],
            "attempt": None if not identity.attempt else identity.attempt.hex,
        }
        line = (
            "G2_SMTP_EVENT="
            + json.dumps(event, sort_keys=True, separators=(",", ":"))
            + "\n"
        )
        os.write(1, line.encode("ascii"))

    # 只在首个会话前使用无响应进程。启动中断也必须撤销进程内替换。
    launch.start()
    try:
        with patch.object(parent.Supervisor, "event", observe):
            yield
    finally:
        launch.stop()


def main() -> None:
    from app.channels import worker
    from app.settings import get_settings

    cfg = get_settings()
    if (
        cfg.sms_component != "channel"
        or not cfg.channel_mock
        or not cfg.vendor_mock
        or cfg.environment not in ("test", "development")
        or not re.fullmatch(
            "[a-z][a-z0-9-]{10,62}", os.environ.get("G2_DISPOSABLE_RUN", "")
        )
    ):
        raise RuntimeError("isolated Mock required")
    with install():
        worker.main()


if __name__ == "__main__":
    main()
