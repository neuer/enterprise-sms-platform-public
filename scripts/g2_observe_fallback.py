"""仅供可销毁 G2 栈依次模拟主通道成功、全员拒绝和矛盾回执。"""

from __future__ import annotations

import os
import re
from collections import deque
from unittest.mock import patch


def main() -> None:
    import httpx

    from app.channels import worker
    from app.channels.transport import MockReply, MockWire, Operation
    from app.notify.plan import encode
    from app.settings import get_settings

    config = get_settings()
    if (
        config.sms_component != "channel"
        or not config.channel_mock
        or not config.vendor_mock
        or config.environment not in ("test", "development")
        or not config.notify_flags["paid_fallback"]
        or not config.notify_fallback_app_id
        or not re.fullmatch(r"[a-z][a-z0-9-]{10,62}", os.environ.get("G2_DISPOSABLE_RUN", ""))
    ):
        raise RuntimeError("disposable Mock only")

    original = MockWire.response
    cases = deque([{"errcode": 0}, {"errcode": 81013}, {"errcode": 81013, "msgid": "conflict"}])

    def observed(self: MockWire, operation: Operation) -> httpx.Response:
        if operation == "application":
            if not cases or self.replies:
                raise RuntimeError("unexpected application invocation")
            self.replies.append(MockReply(body=encode(cases.popleft())))
            os.write(1, b"G2_FALLBACK_PRIMARY\n")
        return original(self, operation)

    # 只替换协议响应，调用权、授权、解析、状态提交和队列仍由真实入口负责。
    with patch.object(MockWire, "response", observed):
        worker.main()


if __name__ == "__main__":
    main()
