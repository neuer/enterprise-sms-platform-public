"""离线通道调用所需的网络隔离、模拟配置和调用许可。"""

from __future__ import annotations

import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import uuid4

import httpx
import pytest

from app.channels import wecom
from app.channels.invocation import Invocation
from app.notify.plan import encode
from app.settings import Settings, get_settings


@pytest.fixture(autouse=True)
def no_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        pytest.fail("test opened network")

    monkeypatch.setattr(socket.socket, "connect", fail)
    monkeypatch.setattr(socket, "getaddrinfo", fail)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fail)


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Settings:
    key = tmp_path / "wecom"
    key.touch(mode=0o600)
    key.write_bytes(encode({"mock": True}))
    monkeypatch.setattr(wecom, "_CREDENTIALS", key)
    return get_settings().model_copy(
        update={
            "environment": "test",
            "sms_component": "channel",
            "db_runtime_role": "channel",
            "redis_broker_role": "channel",
            "channel_mock": True,
            "notify_flags": {"channel": True},
            "notify_approved_flags": frozenset({"channel"}),
        }
    )


def permit(**kw: Any) -> Invocation:
    now = datetime.now(UTC)
    return Invocation.after_commit(
        **dict(
            {
                "decision": "invoke",
                "confirmed": True,
                "attempt_id": uuid4(),
                "channel": "wecom_app",
                "bucket": "wecom-app-default",
                "started": now,
                "deadline": now + timedelta(seconds=25),
                "before_begin": monotonic(),
            },
            **kw,
        )
    )
