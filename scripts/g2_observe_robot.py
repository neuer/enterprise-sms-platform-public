"""隔离 G2 专用 worker 入口。在 MockWire 实际被调用时仅输出单调时钟。"""

from __future__ import annotations

import os
import re
from time import monotonic_ns
from unittest.mock import patch


def main() -> None:
    import httpx

    from app.channels import worker
    from app.channels.transport import MockWire, Operation
    from app.settings import get_settings

    config = get_settings()
    if (
        config.sms_component != "channel"
        or not config.channel_mock
        or not config.vendor_mock
        or config.environment not in ("test", "development")
        or not re.fullmatch(r"[a-z][a-z0-9-]{10,62}", os.environ.get("G2_DISPOSABLE_RUN", ""))
    ):
        raise RuntimeError("disposable Mock only")

    original = MockWire.response

    def observed(self: MockWire, operation: Operation) -> httpx.Response:
        if operation == "robot":
            os.write(1, f"G2_ROBOT_INVOKE_NS={monotonic_ns()}\n".encode("ascii"))
        return original(self, operation)

    # 本脚本不复制进运行镜像，由隔离覆盖文件传入。保留实际的注册表、队列和传输。
    with patch.object(MockWire, "response", observed):
        worker.main()


if __name__ == "__main__":
    main()
