"""原始报文落盘测试共用的响应构造、流写入和遗留文件检查。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.services.raw_spill import RawSpillStore, is_activity_filename
from app.vendor.zhihui import RawPulledPayload


def leftover_spill_names(directory: Path, *suffixes: str) -> list[str]:
    """返回目录下文件名以任一指定后缀结尾的文件名列表。"""
    return [
        path.name
        for path in directory.iterdir()
        if any(path.name.endswith(suffix) for suffix in suffixes)
    ]


def feed_sink(body_sink: Any | None, result: RawPulledPayload) -> RawPulledPayload:
    """向可选的接收器交付完整捕获，保留头部、正文和完成事件。"""
    if body_sink is None:
        return result
    announce = getattr(body_sink, "announce", None)
    if callable(announce):
        announce(
            http_status=result.status_code,
            content_encoding=result.content_encoding,
            protocol_invalid=result.protocol_invalid,
        )
    if result.raw_payload:
        body_sink.feed(result.raw_payload)
    finish = getattr(body_sink, "finish", None)
    if callable(finish):
        finish(
            complete=True,
            http_status=result.status_code,
            content_encoding=result.content_encoding,
            protocol_invalid=result.protocol_invalid,
        )
    return result


def empty_payload() -> RawPulledPayload:
    return RawPulledPayload(json.dumps({"code": 0, "msg": None, "data": []}).encode(), 200)


def counted_names(directory: Path) -> list[str]:
    return sorted(
        path.name
        for path in directory.iterdir()
        if path.is_file() and is_activity_filename(path.name)
    )


def assert_quota(store: RawSpillStore, expected_pending: int) -> None:
    names = counted_names(store.directory)
    assert len(names) == expected_pending
    assert store.pending_count() == expected_pending
    assert store.can_accept() is (expected_pending < store.max_pending_files)


class FakeRepository:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    async def persist_raw(self, **values: Any) -> int:
        self.events.append(("persist_raw", values))
        return len(self.events)

    async def update_metadata(self, raw_id: int, *, custom_ids: list[str], item_count: int) -> None:
        self.events.append(("metadata", (raw_id, custom_ids, item_count)))

    async def filter_known_custom_ids(self, custom_ids: list[str]) -> list[str]:
        return custom_ids

    async def apply_report(self, raw_id: int, report: Any) -> None:
        self.events.append(("apply", report))

    async def failure_rate_candidate(self, batch_id: int) -> None:
        return None

    async def persist_unmatched(self, raw_id: int, report: Any) -> None:
        self.events.append(("unmatched", report))

    async def store_reply(self, raw_id: int, reply: Any) -> None:
        self.events.append(("store", reply))

    async def mark_processed(self, raw_id: int) -> None:
        self.events.append(("processed", raw_id))

    async def mark_error(self, raw_id: int, error: str) -> None:
        self.events.append(("error", error))


class FixedIdRepository(FakeRepository):
    """配额和仅收到响应头的场景使用固定持久化编号。"""

    async def persist_raw(self, **values: Any) -> int:
        await super().persist_raw(**values)
        return 12


class FakeAlerts:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def emit(self, **values: Any) -> None:
        self.events.append(values)


class RecordingGateway:
    def __init__(self, result: RawPulledPayload) -> None:
        self.result = result
        self.calls = 0

    async def get_report_raw(self, body_sink: Any | None = None) -> RawPulledPayload:
        self.calls += 1
        return feed_sink(body_sink, self.result)

    async def get_reply_raw(self, body_sink: Any | None = None) -> RawPulledPayload:
        self.calls += 1
        return feed_sink(body_sink, self.result)
