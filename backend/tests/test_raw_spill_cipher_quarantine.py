"""#439：缺 Key / 暂态 I/O 不得销毁密文；认证失败进入可恢复 cipherq。"""

from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any

import pytest

from app.services.crypto import CryptoService
from app.services.raw_spill import (
    CIPHERQ_MANIFEST_SUFFIX,
    CIPHERQ_STATE_PENDING,
    CIPHERQ_STATE_SEALED,
    HEADER_QUARANTINE_SUFFIX,
    RawSpillStore,
    is_activity_filename,
)
from app.services.reply_ingest import ReplyIngestService
from app.services.report_ingest import ReportIngestService
from tests.support.crypto_fixtures import make_crypto
from tests.support.raw_spill_fixtures import leftover_spill_names

FORBIDDEN = ("phone", "payload", "ciphertext", "secret", "key", "body")
PHONE = "13800138000"
SMS_BODY = "您的验证码是123456"


def b64_key(byte: bytes) -> str:
    return base64.b64encode(byte * 32).decode("ascii")


def crypto_v2_only() -> CryptoService:
    key = b64_key(b"s")
    ring = json.dumps({"active_version": 2, "keys": {"2": key}})
    return CryptoService.from_secret_values(ring, ring)


class FakeRepository:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def persist_raw(self, **values: Any) -> int:
        self.events.append(values)
        return len(self.events)

    async def mark_error(self, raw_id: int, error: str) -> None:
        return None


class FakeAlerts:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def emit(self, **values: Any) -> None:
        self.events.append(values)


def write_spill(
    store: RawSpillStore,
    *,
    source: str = "report",
    payload: bytes = b'{"code":0,"data":[]}',
    digest: str | None = None,
    service: CryptoService | None = None,
) -> Path:
    payload_sha256 = digest or hashlib.sha256(payload).hexdigest()
    return store.write(
        source=source,
        payload_sha256=payload_sha256,
        key_version=1,
        http_status=200,
        content_encoding="identity",
        payload_enc=payload,
        crypto=service or make_crypto(b"r"),
    )


def write_stream(
    store: RawSpillStore,
    *,
    source: str = "report",
    payload: bytes = b'{"code":0,"data":[{"ok":true}]}',
    service: CryptoService | None = None,
) -> Path:
    stream = store.open_stream(source, service or make_crypto(b"r"), capture_bytes=4096)
    stream.announce(http_status=200, content_encoding="identity")
    assert stream.feed(payload) is True
    stream.finish(complete=True, http_status=200, content_encoding="identity")
    return stream.path


def assert_clean_blob(blob: str, work: Path | None = None) -> None:
    assert PHONE not in blob
    assert SMS_BODY not in blob
    if work is not None:
        assert str(work) not in blob
    try:
        parsed = json.loads(blob)
    except json.JSONDecodeError:
        lowered = blob.lower()
        for word in ("phone", "payload", "ciphertext", "secret", "body"):
            assert word not in lowered
        return
    if isinstance(parsed, dict):
        assert set(_walk_keys(parsed)).isdisjoint(FORBIDDEN)


def _walk_keys(value: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(value, dict):
        keys.update(value)
        for item in value.values():
            keys.update(_walk_keys(item))
    elif isinstance(value, list):
        for item in value:
            keys.update(_walk_keys(item))
    return keys


def assert_manifests_clean(directory: Path) -> None:
    for path in directory.glob(f"*{CIPHERQ_MANIFEST_SUFFIX}"):
        if path.name.endswith(".tmp"):
            continue
        raw = json.loads(path.read_text(encoding="utf-8"))
        text = path.read_text(encoding="utf-8")
        assert_clean_blob(text)
        assert "/" not in str(raw.get("src_name", ""))
        assert "\\" not in str(raw.get("src_name", ""))
        assert set(raw).isdisjoint(set(FORBIDDEN))


def recover_report(
    store: RawSpillStore, service: CryptoService
) -> tuple[int, FakeRepository, FakeAlerts]:
    repository = FakeRepository()
    alerts = FakeAlerts()
    recovered = asyncio.run(
        ReportIngestService(
            None,  # type: ignore[arg-type]
            repository,
            service,
            alerts=alerts,
            spill=store,
        ).recover_spills()
    )
    return recovered, repository, alerts


def recover_reply(
    store: RawSpillStore, service: CryptoService
) -> tuple[int, FakeRepository, FakeAlerts]:
    repository = FakeRepository()
    alerts = FakeAlerts()
    recovered = asyncio.run(
        ReplyIngestService(
            None,
            repository,
            service,
            alerts=alerts,
            spill=store,
        ).recover_spills()
    )
    return recovered, repository, alerts


def test_v1_spill_survives_v2_only_reclaim_and_recovers(tmp_path: Path) -> None:
    store = RawSpillStore(tmp_path, header_only_min_age_s=0)
    payload = b'{"code":0,"data":[{"ok":true}]}'
    digest = hashlib.sha256(payload).hexdigest()
    write_spill(store, payload=payload, digest=digest)
    result = store.reclaim_idle("report", crypto_v2_only())
    assert result.key_unavailable >= 1
    assert leftover_spill_names(tmp_path, ".spill") == []
    assert leftover_spill_names(tmp_path, ".cq")
    assert_manifests_clean(tmp_path)
    recovered, repository, alerts = recover_report(store, make_crypto(b"r"))
    assert recovered == 1
    assert repository.events[0]["payload_sha256"] == digest
    assert leftover_spill_names(tmp_path, ".spill") == []
    for item in alerts.events:
        assert_clean_blob(json.dumps(item, ensure_ascii=False), tmp_path)


def test_v1_stream_survives_v2_only_reclaim_and_recovers(tmp_path: Path) -> None:
    store = RawSpillStore(tmp_path, header_only_min_age_s=0)
    payload = b'{"code":0,"data":[{"ok":true}]}'
    write_stream(store, payload=payload)
    result = store.reclaim_idle("report", crypto_v2_only())
    assert result.key_unavailable >= 1
    assert leftover_spill_names(tmp_path, ".stream", ".tmp") == []
    assert leftover_spill_names(tmp_path, ".cq")
    recovered, repository, _alerts = recover_report(store, make_crypto(b"r"))
    assert recovered == 1
    assert repository.events[0]["payload_sha256"] == hashlib.sha256(payload).hexdigest()


def test_eio_on_header_read_keeps_ciphertext(tmp_path: Path, monkeypatch: Any) -> None:
    store = RawSpillStore(tmp_path, header_only_min_age_s=0)
    payload = b"keep-after-eio"
    digest = hashlib.sha256(payload).hexdigest()
    path = write_spill(store, payload=payload, digest=digest)
    original = path.read_bytes()
    real_open = Path.open

    def eio(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.suffix == ".spill":
            raise OSError(errno.EIO, "injected eio")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", eio)
    result = store.reclaim_idle("report", make_crypto(b"r"))
    monkeypatch.setattr(Path, "open", real_open)
    assert result.transient_io >= 1
    assert path.exists()
    assert path.read_bytes() == original
    recovered, repository, _alerts = recover_report(store, make_crypto(b"r"))
    assert recovered == 1
    assert repository.events[0]["payload_sha256"] == digest


def test_eacces_on_header_read_keeps_ciphertext(tmp_path: Path, monkeypatch: Any) -> None:
    store = RawSpillStore(tmp_path, header_only_min_age_s=0)
    payload = b"keep-after-eacces"
    digest = hashlib.sha256(payload).hexdigest()
    path = write_spill(store, payload=payload, digest=digest)
    original = path.read_bytes()
    real_open = Path.open

    def eacces(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.suffix == ".spill":
            raise OSError(errno.EACCES, "injected eacces")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", eacces)
    result = store.reclaim_idle("report", make_crypto(b"r"))
    monkeypatch.setattr(Path, "open", real_open)
    assert result.transient_io >= 1
    assert path.exists()
    assert path.read_bytes() == original
    recovered, repository, _alerts = recover_report(store, make_crypto(b"r"))
    assert recovered == 1
    assert repository.events[0]["payload_sha256"] == digest


def test_bit_flip_enters_cipherq_with_original_bytes(tmp_path: Path) -> None:
    store = RawSpillStore(tmp_path, header_only_min_age_s=0)
    path = write_spill(store, payload=b"alpha-body", digest="a" * 64)
    flipped = bytearray(path.read_bytes())
    flipped[-1] ^= 0x01
    path.write_bytes(flipped)
    expected = hashlib.sha256(flipped).hexdigest()
    result = store.reclaim_idle("report", make_crypto(b"r"))
    assert result.auth_failed == 0
    assert leftover_spill_names(tmp_path, ".spill")
    recovered, _repository, _alerts = recover_report(store, make_crypto(b"r"))
    assert recovered == 0
    assert leftover_spill_names(tmp_path, ".spill") == []
    cq_names = leftover_spill_names(tmp_path, ".cq")
    assert len(cq_names) == 1
    cq = tmp_path / cq_names[0]
    assert hashlib.sha256(cq.read_bytes()).hexdigest() == expected
    assert_manifests_clean(tmp_path)


def test_isolate_kill_after_manifest_before_rename_is_reentrant(tmp_path: Path) -> None:
    store = RawSpillStore(tmp_path, header_only_min_age_s=0)
    path = write_spill(store, payload=b"reentrant", digest="b" * 64)
    raw = path.read_bytes()
    token = "b" * 64
    manifest = {
        "isolated_at": "2026-08-24T13:00:00+08:00",
        "kind": "spill",
        "reason": "auth_failed",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size_bytes": len(raw),
        "source": "report",
        "src_name": path.name,
        "state": CIPHERQ_STATE_PENDING,
        "token": token,
    }
    (tmp_path / f"report-{token}{CIPHERQ_MANIFEST_SUFFIX}").write_text(
        json.dumps(manifest, separators=(",", ":"), sort_keys=True),
        encoding="utf-8",
    )
    store.reclaim_idle("report", make_crypto(b"r"))
    assert not path.exists()
    dest = tmp_path / f"report-{token}.cq"
    assert dest.exists()
    assert dest.read_bytes() == raw
    sealed = json.loads((tmp_path / f"report-{token}{CIPHERQ_MANIFEST_SUFFIX}").read_text())
    assert sealed["state"] == CIPHERQ_STATE_SEALED


def test_enospc_on_manifest_write_leaves_source(tmp_path: Path, monkeypatch: Any) -> None:
    store = RawSpillStore(tmp_path, header_only_min_age_s=0)
    path = write_spill(store, payload=b"keep-on-enospc", digest="c" * 64)
    original = path.read_bytes()
    real_open = Path.open

    def enospc(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if self.name.endswith(".cq.man.tmp") and any(flag in mode for flag in "wax+"):
            raise OSError(errno.ENOSPC, "injected enospc")
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", enospc)
    path_after_flip = path
    flipped = bytearray(original)
    flipped[-1] ^= 0x01
    path.write_bytes(flipped)
    store.reclaim_idle("report", make_crypto(b"r"))
    monkeypatch.setattr(Path, "open", real_open)
    assert path_after_flip.exists()
    assert leftover_spill_names(tmp_path, ".cq") == []


def test_legal_header_only_still_deleted_after_age(tmp_path: Path) -> None:
    store = RawSpillStore(tmp_path, header_only_min_age_s=0)
    stream = store.open_stream("report", make_crypto(b"r"), capture_bytes=4096)
    result = store.reclaim_idle("report", make_crypto(b"r"))
    assert result.header_only == 1
    assert not stream.path.exists()
    assert leftover_spill_names(tmp_path, ".cq") == []
    assert leftover_spill_names(tmp_path, HEADER_QUARANTINE_SUFFIX) == []


def test_authenticated_prefix_still_not_deleted_as_empty(tmp_path: Path) -> None:
    store = RawSpillStore(tmp_path, header_only_min_age_s=0)
    stream = store.open_stream("report", make_crypto(b"r"), capture_bytes=4096)
    stream.announce(http_status=200, content_encoding="identity")
    assert stream.feed(b'{"code":0,"data":[{"ok":true}]}') is True
    assert stream.flush() is True
    with stream.path.open("ab") as handle:
        handle.write(b"\x00\x00\x00\x10partial-unauth")
        handle.flush()
        os.fsync(handle.fileno())
    result = store.reclaim_idle("report", make_crypto(b"r"))
    assert result.header_only == 0
    assert stream.path.exists()
    recovered = store.list_pending_streams(make_crypto(b"r"))
    assert recovered
    assert recovered[0].plaintext_bytes > 0


def test_cipherq_excluded_from_activity_quota(tmp_path: Path) -> None:
    store = RawSpillStore(tmp_path, max_pending_files=32)
    for index in range(40):
        token = f"{index:032x}"
        (tmp_path / f"report-{token}.cq").write_bytes(b"x" * 64)
        (tmp_path / f"report-{token}{CIPHERQ_MANIFEST_SUFFIX}").write_text(
            json.dumps(
                {
                    "isolated_at": "2026-08-24T13:00:00+08:00",
                    "kind": "spill",
                    "reason": "auth_failed",
                    "sha256": "a" * 64,
                    "size_bytes": 64,
                    "source": "report",
                    "src_name": f"report-{'a' * 64}.spill",
                    "state": CIPHERQ_STATE_SEALED,
                    "token": token,
                },
                separators=(",", ":"),
                sort_keys=True,
            ),
            encoding="utf-8",
        )
    assert store.pending_count() == 0
    assert not any(is_activity_filename(name) for name in leftover_spill_names(tmp_path, ".cq"))
    stream = store.open_stream("reply", make_crypto(b"r"), capture_bytes=4096)
    assert stream.path.exists()
    assert store.pending_count() == 1


def test_cipherq_capacity_does_not_evict_key_unavailable(tmp_path: Path) -> None:
    store = RawSpillStore(
        tmp_path,
        header_only_min_age_s=0,
        max_cipherq_files=2,
        max_cipherq_bytes=8 * 1024 * 1024,
    )
    first = write_spill(store, payload=b"v1-one", digest="1" * 64)
    second = write_spill(store, payload=b"v1-two", digest="2" * 64)
    store.reclaim_idle("report", crypto_v2_only())
    assert leftover_spill_names(tmp_path, ".cq")
    kept = {name for name in leftover_spill_names(tmp_path, ".cq")}
    assert len(kept) == 2
    flipped = write_spill(store, payload=b"bit-flip", digest="3" * 64)
    raw = bytearray(flipped.read_bytes())
    raw[-1] ^= 0x01
    flipped.write_bytes(raw)
    store.reclaim_idle("report", make_crypto(b"r"))
    assert kept <= set(leftover_spill_names(tmp_path, ".cq"))
    assert first.name not in leftover_spill_names(tmp_path, ".spill")
    assert second.name not in leftover_spill_names(tmp_path, ".spill")
    assert flipped.exists()


def test_alerts_logs_manifests_have_no_sensitive_material(
    tmp_path: Path, caplog: Any
) -> None:
    store = RawSpillStore(tmp_path, header_only_min_age_s=0)
    write_spill(store, payload=b"quiet-body", digest="d" * 64)
    with caplog.at_level(logging.WARNING, logger="app.services.raw_spill"):
        store.reclaim_idle("report", crypto_v2_only())
        _recovered, _repository, alerts = recover_report(store, make_crypto(b"r"))
    assert_manifests_clean(tmp_path)
    for record in caplog.records:
        assert_clean_blob(record.getMessage(), tmp_path)
        if record.__dict__.get("src_name"):
            assert "/" not in str(record.__dict__["src_name"])
    for item in alerts.events:
        blob = json.dumps(item, ensure_ascii=False)
        assert_clean_blob(blob, tmp_path)
        detail = item.get("detail") or {}
        assert "/" not in json.dumps(detail, ensure_ascii=False)


def test_report_and_reply_share_volume_across_key_rotation(tmp_path: Path) -> None:
    store = RawSpillStore(tmp_path, header_only_min_age_s=0)
    report_payload = b'{"code":0,"data":[{"report":true}]}'
    reply_payload = b'{"code":0,"data":[{"reply":true}]}'
    report_digest = hashlib.sha256(report_payload).hexdigest()
    reply_digest = hashlib.sha256(reply_payload).hexdigest()
    write_spill(store, source="report", payload=report_payload, digest=report_digest)
    write_spill(store, source="reply", payload=reply_payload, digest=reply_digest)
    store.reclaim_idle("report", crypto_v2_only())
    assert leftover_spill_names(tmp_path, ".spill") == []
    assert len(leftover_spill_names(tmp_path, ".cq")) == 2
    report_n, report_repo, _alerts = recover_report(store, make_crypto(b"r"))
    reply_n, reply_repo, _alerts = recover_reply(store, make_crypto(b"r"))
    assert report_n == 1
    assert reply_n == 1
    assert report_repo.events[0]["payload_sha256"] == report_digest
    assert reply_repo.events[0]["payload_sha256"] == reply_digest


def test_same_body_different_http_isolates_independently(tmp_path: Path) -> None:
    store = RawSpillStore(tmp_path, header_only_min_age_s=0)
    body = b'{"code":0,"data":[]}'
    first = store.write(
        source="report",
        payload_sha256=hashlib.sha256(body).hexdigest(),
        key_version=1,
        http_status=200,
        content_encoding="identity",
        payload_enc=body,
        crypto=make_crypto(b"r"),
    )
    second = store.write(
        source="report",
        payload_sha256=hashlib.sha256(body).hexdigest(),
        key_version=1,
        http_status=500,
        content_encoding="identity",
        payload_enc=body,
        crypto=make_crypto(b"r"),
    )
    assert first != second
    store.reclaim_idle("report", crypto_v2_only())
    assert len(leftover_spill_names(tmp_path, ".cq")) == 2
    recovered, repository, alerts = recover_report(store, make_crypto(b"r"))
    assert recovered == 2
    assert {item["http_status"] for item in repository.events} == {200, 500}
    for item in alerts.events:
        assert_clean_blob(json.dumps(item, ensure_ascii=False), tmp_path)


def test_same_body_different_key_version_does_not_overwrite(tmp_path: Path) -> None:
    store = RawSpillStore(tmp_path, header_only_min_age_s=0)
    body = b'{"code":0,"data":[]}'
    first = write_spill(store, payload=body, service=make_crypto(b"r"))
    second = write_spill(store, payload=body, service=crypto_v2_only())
    assert first != second
    key = b64_key(b"t")
    ring = json.dumps({"active_version": 3, "keys": {"3": key}})
    v3 = CryptoService.from_secret_values(ring, ring)
    store.reclaim_idle("report", v3)
    names = leftover_spill_names(tmp_path, ".cq")
    assert len(names) == 2
    first_cq = tmp_path / names[0]
    second_cq = tmp_path / names[1]
    assert first_cq.read_bytes() != second_cq.read_bytes() or first_cq.stat().st_mtime_ns != (
        second_cq.stat().st_mtime_ns
    )
    assert leftover_spill_names(tmp_path, ".spill") == []


def test_restore_does_not_drop_manifest_when_target_exists(tmp_path: Path) -> None:
    store = RawSpillStore(tmp_path, header_only_min_age_s=0)
    write_spill(store, payload=b"keep-old")
    store.reclaim_idle("report", crypto_v2_only())
    man = next(tmp_path.glob(f"*{CIPHERQ_MANIFEST_SUFFIX}"))
    entry = store._cipherq._parse_cipherq_manifest(man)
    assert entry is not None
    activity = tmp_path / entry.src_name
    activity.write_bytes(b"newer-same-name")
    restored = store._cipherq._restore_cipherq_locked(entry)
    assert man.exists()
    assert activity.exists()
    assert activity.read_bytes() == b"newer-same-name"
    assert leftover_spill_names(tmp_path, ".cq") or leftover_spill_names(tmp_path, ".wip")
    assert restored is None or restored.name.endswith(".cq.wip")


def test_orphan_cq_without_manifest_is_recoverable(tmp_path: Path) -> None:
    store = RawSpillStore(tmp_path, header_only_min_age_s=0)
    path = write_spill(store, payload=b'{"code":0,"data":[{"ok":true}]}')
    data = path.read_bytes()
    digest = hashlib.sha256(b'{"code":0,"data":[{"ok":true}]}').hexdigest()
    path.unlink()
    orphan = tmp_path / "report-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.cq"
    orphan.write_bytes(data)
    recovered, repository, _alerts = recover_report(store, make_crypto(b"r"))
    assert recovered == 1
    assert repository.events[0]["payload_sha256"] == digest
    assert leftover_spill_names(tmp_path, ".cq") == []


def test_manifest_without_cq_is_terminal_and_alerted(tmp_path: Path) -> None:
    store = RawSpillStore(tmp_path, header_only_min_age_s=0)
    write_spill(store, payload=b"gone-body")
    store.reclaim_idle("report", crypto_v2_only())
    for name in leftover_spill_names(tmp_path, ".cq"):
        (tmp_path / name).unlink()
    recovered, _repository, alerts = recover_report(store, make_crypto(b"r"))
    assert recovered == 0
    assert store.last_reclaim.cipherq_manifest_only >= 1
    assert any(
        item["alert_type"] == "vendor_raw_cipherq_manifest_only" for item in alerts.events
    )
    assert leftover_spill_names(tmp_path, ".man") == []


@pytest.mark.asyncio
async def test_concurrent_cipherq_claim_single_winner(tmp_path: Path) -> None:
    store = RawSpillStore(tmp_path, header_only_min_age_s=0)
    write_spill(store, payload=b'{"code":0,"data":[{"once":true}]}')
    store.reclaim_idle("report", crypto_v2_only())
    first_repo = FakeRepository()
    second_repo = FakeRepository()
    first = ReportIngestService(
        None,  # type: ignore[arg-type]
        first_repo,
        make_crypto(b"r"),
        alerts=FakeAlerts(),
        spill=store,
    )
    second = ReportIngestService(
        None,  # type: ignore[arg-type]
        second_repo,
        make_crypto(b"r"),
        alerts=FakeAlerts(),
        spill=store,
    )
    recovered = await asyncio.gather(first.recover_spills(), second.recover_spills())
    assert sum(recovered) == 1
    assert len(first_repo.events) + len(second_repo.events) == 1


def test_repeated_empty_envelopes_do_not_collide(tmp_path: Path) -> None:
    store = RawSpillStore(tmp_path)
    body = b'{"code":0,"data":[]}'
    first = write_spill(store, payload=body)
    second = write_spill(store, payload=body)
    assert first != second
    assert first.exists() and second.exists()
    assert store.pending_count() == 2


def test_cipherq_metrics_match_directory_bytes(tmp_path: Path) -> None:
    store = RawSpillStore(tmp_path, header_only_min_age_s=0)
    write_spill(store, payload=b"metric-one")
    write_spill(store, payload=b"metric-two")
    store.reclaim_idle("report", crypto_v2_only())
    payloads = [
        path
        for path in tmp_path.iterdir()
        if path.name.endswith(".cq") or path.name.endswith(".cq.wip")
    ]
    stats = store.artifact_stats()
    assert stats.cipherq_count == len(payloads)
    assert stats.cipherq_bytes == sum(path.stat().st_size for path in payloads)


def test_legacy_nine_key_manifest_still_parses(tmp_path: Path) -> None:
    store = RawSpillStore(tmp_path)
    token = "b" * 32
    dest = tmp_path / f"report-{token}.cq"
    dest.write_bytes(b"sealed")
    man = tmp_path / f"report-{token}{CIPHERQ_MANIFEST_SUFFIX}"
    document = {
        "isolated_at": "2026-08-24T13:00:00+08:00",
        "kind": "spill",
        "reason": "auth_failed",
        "sha256": "c" * 64,
        "size_bytes": 6,
        "source": "report",
        "src_name": "report-old.spill",
        "state": CIPHERQ_STATE_SEALED,
        "token": token,
        "artifact_id": token,
    }
    man.write_text(json.dumps(document, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    parsed = store._cipherq._parse_cipherq_manifest(man)
    assert parsed is not None
    assert parsed.token == token


@pytest.mark.parametrize("count", [2, 32])
@pytest.mark.parametrize("budget", ["within", "files", "bytes"])
def test_cipherq_equal_time_size_has_deterministic_quota(
    tmp_path: Path, count: int, budget: str
) -> None:
    """固定平局输入，回收不得比较清单对象或改变保留类策略。"""
    store = RawSpillStore(tmp_path, max_cipherq_files=100)
    fixed_ns = 1_700_000_000_000_000_000
    for index in range(count):
        source = "report" if index % 2 else "reply"
        token = f"{index // 2:064x}"
        path = tmp_path / f"{source}-{token}.spill"
        path.write_bytes(b"corrupt")
        os.utime(path, ns=(fixed_ns, fixed_ns))
        assert store._cipherq.isolate_ciphertext_locked(
            path, source=source, token=token, kind="spill", reason="corrupt"
        )
    entries = store._cipherq._iter_cipherq_entries_locked()
    assert len({entry.dest.stat().st_mtime_ns for entry in entries}) == 1
    assert len({entry.dest.stat().st_size for entry in entries}) == 1
    expected = sorted(entries, key=lambda entry: (entry.source, entry.token))
    if budget == "files":
        store.max_cipherq_files = count - 1
    elif budget == "bytes":
        store.max_cipherq_bytes = (count - 1) * len(b"corrupt")
    dropped = store._cipherq.enforce_cipherq_quota_locked()
    assert dropped == (0 if budget == "within" else 1)
    remaining = expected[dropped:]
    assert {p.name for p in tmp_path.glob("*.cq")} == {e.dest.name for e in remaining}
    assert store._cipherq.cipherq_usage_locked() == (
        len(remaining), len(remaining) * len(b"corrupt")
    )
    assert len(list(tmp_path.glob(f"*{CIPHERQ_MANIFEST_SUFFIX}"))) == len(remaining)


@pytest.mark.parametrize("reason", ["key_unavailable", "transient_io"])
def test_cipherq_ties_preserve_retained_and_pending(
    tmp_path: Path, reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """完全相同排序键也不比较对象；容量清理保留不可驱逐与 pending。"""
    store = RawSpillStore(tmp_path, max_cipherq_files=100)
    fixed_ns = 1_700_000_000_000_000_000
    for index, item_reason in enumerate(["corrupt", "auth_failed", reason, "corrupt"]):
        token = f"{index:064x}"
        path = tmp_path / f"report-{token}.spill"
        path.write_bytes(b"corrupt")
        os.utime(path, ns=(fixed_ns, fixed_ns))
        assert store._cipherq.isolate_ciphertext_locked(
            path, source="report", token=token, kind="spill", reason=item_reason
        )
    entries = store._cipherq._iter_cipherq_entries_locked()
    pending = entries[-1]
    document = json.loads(pending.manifest.read_text())
    document["state"] = CIPHERQ_STATE_PENDING
    pending.manifest.write_text(json.dumps(document))
    # 重复记录使所有排序键完全相同；稳定 key 排序不得比较 dataclass。
    original = store._cipherq._iter_cipherq_entries_locked
    monkeypatch.setattr(store._cipherq, "_iter_cipherq_entries_locked", lambda: original() * 2)
    assert store._cipherq.enforce_cipherq_quota_locked() == 0
    monkeypatch.setattr(store._cipherq, "_iter_cipherq_entries_locked", original)
    store.max_cipherq_files = 1
    assert store._cipherq.enforce_cipherq_quota_locked() == 2
    assert entries[2].dest.exists()
    assert pending.dest.exists()
    assert store._cipherq.cipherq_usage_locked() == (2, 14)
