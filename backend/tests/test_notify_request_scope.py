"""滚动双头共享资源上限。验证文件新鲜度与 ASGI 流式边界。"""

from __future__ import annotations

import asyncio
from collections import Counter
from pathlib import Path
from uuid import uuid4

import pytest
from starlette.datastructures import Headers
from starlette.types import Message, Receive, Scope, Send

from app.core.correlation import CorrelationIdMiddleware, current_correlation_id
from app.request_credentials import connection_credentials, request_credentials
from app.settings import read_secret_file


@pytest.mark.asyncio
async def test_request_files_are_local_and_cleared(monkeypatch: pytest.MonkeyPatch) -> None:
    path = Path("/run/secrets/db_accept_password")
    counts: Counter[Path] = Counter()

    def read(p: Path, *, encoding: str) -> str:
        counts[p] += 1
        return str(counts[p]) + "\r\n"

    monkeypatch.setattr(Path, "read_text", read)

    async def child() -> str:
        return read_secret_file(path)

    assert read_secret_file(path) == "1"
    with pytest.raises(asyncio.CancelledError), request_credentials():
        values = connection_credentials(path)
        assert read_secret_file(path) == read_secret_file(path) == "2"
        assert await asyncio.create_task(child()) == "3"
        assert await asyncio.to_thread(read_secret_file, path) == "4"
        assert read_secret_file(path) == "2"
        assert read_secret_file("other") != read_secret_file("other")
        assert read_secret_file("/run/secrets/data_aes_key") != read_secret_file(
            "/run/secrets/data_aes_key"
        )
        raise asyncio.CancelledError()
    assert values == {} and connection_credentials(path) is None
    with request_credentials():
        assert read_secret_file(path) == "5"


@pytest.mark.asyncio
async def test_stream_context_and_headers_are_isolated() -> None:
    async def serve(scope: Scope, receive: Receive, send: Send) -> None:
        before = current_correlation_id()
        assert before == scope["state"]["correlation_id"]
        await asyncio.sleep(0)
        await send(
            {"type": "http.response.start", "status": 200, "headers": [(b"x-request-id", b"other")]}
        )
        for last in (False, True):
            assert current_correlation_id() == before
            await send({"type": "http.response.body", "body": b"part", "more_body": not last})

    async def request() -> None:
        messages: list[Message] = []
        rid = uuid4()

        async def send(message: Message) -> None:
            messages.append(message)

        async def receive() -> Message:
            raise AssertionError("unexpected body read")

        await CorrelationIdMiddleware(serve)(
            {"type": "http", "headers": [(b"x-request-id", str(rid).encode())]}, receive, send
        )
        assert len(messages) == 3
        assert Headers(scope=messages[0]).getlist("X-Request-ID") == [str(rid)]

    await asyncio.gather(*(request() for _ in range(32)))
