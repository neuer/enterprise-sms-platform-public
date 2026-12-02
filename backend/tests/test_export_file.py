from __future__ import annotations

import csv
import io
import os
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID

import pytest
from cryptography.exceptions import InvalidTag

from app.services.export_file import ExportFileCodec, _csv_cell
from tests.support.crypto_fixtures import make_crypto

LEASE_ID = UUID("20000000-0000-4000-8000-000000000009")


async def rows() -> AsyncIterator[tuple[object, ...]]:
    yield ("13800138000", "=HYPERLINK(\"https://bad\")", "delivered")
    yield ("13900139000", "系统通知", "failed")


@pytest.mark.asyncio
async def test_chunked_export_is_always_ciphertext_and_streams_authenticated_csv(
    tmp_path: Path,
) -> None:
    codec = ExportFileCodec(make_crypto(b"e"), tmp_path, frame_size=32)

    path = await codec.write_csv(9, LEASE_ID, ("phone", "content", "status"), rows())

    payload = path.read_bytes()
    assert payload.startswith(b"SMSX2")
    assert b"13800138000" not in payload
    assert "系统通知".encode() not in payload
    assert path.stat().st_mode & 0o777 == 0o600
    plaintext = b"".join(codec.iter_decrypted(path)).decode("utf-8-sig")
    parsed = list(csv.reader(io.StringIO(plaintext)))
    assert parsed[0] == ["phone", "content", "status"]
    assert parsed[1] == ["13800138000", "'=HYPERLINK(\"https://bad\")", "delivered"]
    assert parsed[2] == ["13900139000", "系统通知", "failed"]
    assert payload.count(b"SMSX2") == 1


@pytest.mark.parametrize(
    "value",
    [
        "=1+1",
        "+1+1",
        "-1+1",
        "@SUM(1,1)",
        "\t=HYPERLINK(\"https://example.invalid\")",
        "\r=1+1",
        "\n=1+1",
        "  =1+1",
        "\t  @SUM(1,1)",
    ],
)
def test_csv_cell_escapes_formula_after_whitespace_normalization(value: str) -> None:
    assert _csv_cell(value).startswith("'")


def test_csv_cell_keeps_normal_text_and_safe_hyphens() -> None:
    assert _csv_cell("正常通知") == "正常通知"
    assert _csv_cell("订单-123") == "订单-123"


@pytest.mark.asyncio
async def test_failed_write_removes_ciphertext_part_and_final_file(tmp_path: Path) -> None:
    async def broken() -> AsyncIterator[tuple[str]]:
        yield ("13800138000",)
        raise RuntimeError("boom")

    codec = ExportFileCodec(make_crypto(b"e"), tmp_path)
    with pytest.raises(RuntimeError, match="boom"):
        await codec.write_csv(7, LEASE_ID, ("phone",), broken())
    assert os.listdir(tmp_path) == []


def test_smsx1_legacy_file_is_rejected_by_default(tmp_path: Path) -> None:
    codec = ExportFileCodec(make_crypto(b"e"), tmp_path)
    path = tmp_path / f"export-1-{LEASE_ID}.smsx"
    path.write_bytes(b"SMSX1" + b"\x00\x01")

    with pytest.raises(ValueError, match="legacy export format rejected"):
        list(codec.iter_decrypted(path))


@pytest.mark.asyncio
async def test_download_rejects_truncated_ciphertext_and_path_escape(tmp_path: Path) -> None:
    codec = ExportFileCodec(make_crypto(b"e"), tmp_path, frame_size=32)
    path = await codec.write_csv(9, LEASE_ID, ("phone", "content", "status"), rows())
    path.write_bytes(path.read_bytes()[:-3])

    with pytest.raises(ValueError, match="truncated"):
        b"".join(codec.iter_decrypted(path))
    outside = tmp_path.parent / "outside.smsx"
    outside.write_bytes(b"SMSX1")
    with pytest.raises(ValueError, match="outside"):
        list(codec.iter_decrypted(outside))


def test_storage_directory_is_private(tmp_path: Path) -> None:
    root = tmp_path / "exports"
    ExportFileCodec(make_crypto(b"e"), root)
    assert os.stat(root).st_mode & 0o777 == 0o700


@pytest.mark.asyncio
async def test_each_lease_has_isolated_part_and_final_paths(tmp_path: Path) -> None:
    codec = ExportFileCodec(make_crypto(b"e"), tmp_path)
    other = UUID("30000000-0000-4000-8000-000000000009")

    first = await codec.write_csv(9, LEASE_ID, ("phone",), rows())
    second = await codec.write_csv(9, other, ("phone",), rows())

    assert first != second
    assert str(LEASE_ID) in first.name and str(other) in second.name
    codec.remove(first)
    assert second.exists()


@pytest.mark.asyncio
async def test_download_path_must_belong_to_authorized_export_task(tmp_path: Path) -> None:
    codec = ExportFileCodec(make_crypto(b"e"), tmp_path)
    other_task_path = await codec.write_csv(10, LEASE_ID, ("phone",), rows())

    with pytest.raises(ValueError, match="authorized export task"):
        codec.validate(other_task_path, expected_task_id=9)

    assert codec.validate(other_task_path, expected_task_id=10) == other_task_path


@pytest.mark.asyncio
async def test_export_detects_reordered_deleted_and_cross_file_frames(tmp_path: Path) -> None:
    codec = ExportFileCodec(make_crypto(b"e"), tmp_path, frame_size=32)
    first = await codec.write_csv(9, LEASE_ID, ("phone", "content", "status"), rows())
    other_lease = UUID("30000000-0000-4000-8000-000000000009")
    second = await codec.write_csv(9, other_lease, ("phone", "content", "status"), rows())

    header_size = 7

    def frames(payload: bytes) -> list[bytes]:
        result: list[bytes] = []
        offset = header_size
        while offset < len(payload):
            length = int.from_bytes(payload[offset + 1 : offset + 5], "big")
            end = offset + 5 + length
            result.append(payload[offset:end])
            offset = end
        return result

    original = first.read_bytes()
    chunks = frames(original)
    assert len(chunks) >= 3 and chunks[-1].startswith(b"t")

    first.write_bytes(original[:header_size] + chunks[1] + chunks[0] + b"".join(chunks[2:]))
    with pytest.raises((InvalidTag, ValueError)):
        b"".join(codec.iter_decrypted(first))

    first.write_bytes(original[:header_size] + b"".join(chunks[:-2] + chunks[-1:]))
    with pytest.raises((InvalidTag, ValueError)):
        b"".join(codec.iter_decrypted(first))

    second_chunks = frames(second.read_bytes())
    first.write_bytes(
        original[:header_size]
        + second_chunks[0]
        + b"".join(chunks[1:])
    )
    with pytest.raises((InvalidTag, ValueError)):
        b"".join(codec.iter_decrypted(first))


@pytest.mark.asyncio
async def test_export_manifest_binds_task_lease_and_ciphertext_digest(
    tmp_path: Path,
) -> None:
    codec = ExportFileCodec(make_crypto(b"e"), tmp_path, frame_size=32)
    path = await codec.write_csv(9, LEASE_ID, ("phone", "content", "status"), rows())
    proof = codec.verify_ready(path, expected_task_id=9, expected_lease_id=LEASE_ID)
    assert proof.task_id == 9
    assert proof.lease_id == LEASE_ID
    assert proof.format_version == 2
    assert proof.state == "complete"
    assert proof.row_count == 2
    assert proof.ciphertext_sha256 is not None and len(proof.ciphertext_sha256) == 64
    assert proof.ciphertext_size is not None and proof.ciphertext_size > 0
    raw = path.read_bytes()
    assert b"13800138000" not in raw
    assert "系统通知".encode() not in raw
    os.chmod(path, 0o644)
    with pytest.raises(ValueError, match="permissions"):
        codec.verify_ready(path, expected_task_id=9, expected_lease_id=LEASE_ID)
    os.chmod(path, 0o600)
    with pytest.raises(ValueError, match="authorized export task"):
        codec.verify_ready(path, expected_task_id=8, expected_lease_id=LEASE_ID)
    other = UUID("30000000-0000-4000-8000-000000000009")
    with pytest.raises(ValueError, match="current export lease"):
        codec.verify_ready(path, expected_task_id=9, expected_lease_id=other)


@pytest.mark.asyncio
async def test_legacy_empty_terminal_still_decrypts_but_is_not_reusable(
    tmp_path: Path,
) -> None:
    codec = ExportFileCodec(make_crypto(b"e"), tmp_path)
    path = tmp_path / f"export-9-{LEASE_ID}.smsx"
    version = codec.crypto.active_version
    with path.open("xb") as output:
        os.chmod(path, 0o600)
        output.write(b"SMSX2" + version.to_bytes(2, "big"))
        codec._write_frame(
            output,
            b"phone\r\n13800138000\r\n",
            version,
            task_id=9,
            lease_id=LEASE_ID,
            frame_index=0,
            kind="data",
        )
        codec._write_frame(
            output,
            b"",
            version,
            task_id=9,
            lease_id=LEASE_ID,
            frame_index=1,
            kind="terminal",
        )
    plaintext = b"".join(codec.iter_decrypted(path))
    assert b"13800138000" in plaintext
    legacy = codec.inspect_final(path, expected_task_id=9, require_manifest=False)
    assert legacy.state == "legacy" and legacy.row_count is None
    with pytest.raises(ValueError, match="manifest is missing"):
        codec.verify_ready(path, expected_task_id=9, require_manifest=True)
    assert codec.find_reusable_final(9) is None


@pytest.mark.asyncio
async def test_manifest_digest_mismatch_is_rejected(tmp_path: Path) -> None:
    codec = ExportFileCodec(make_crypto(b"e"), tmp_path, frame_size=32)
    path = await codec.write_csv(9, LEASE_ID, ("phone", "content", "status"), rows())
    tampered = bytearray(path.read_bytes())
    tampered[-2] ^= 0x01
    path.write_bytes(tampered)
    with pytest.raises((InvalidTag, ValueError)):
        codec.verify_ready(path, expected_task_id=9, expected_lease_id=LEASE_ID)


@pytest.mark.asyncio
async def test_find_reusable_final_skips_tampered_ciphertext_raising_invalid_tag(
    tmp_path: Path,
) -> None:
    codec = ExportFileCodec(make_crypto(b"e"), tmp_path, frame_size=32)
    path = await codec.write_csv(9, LEASE_ID, ("phone", "content", "status"), rows())
    tampered = bytearray(path.read_bytes())
    tampered[-2] ^= 0x01
    path.write_bytes(tampered)

    with pytest.raises(InvalidTag):
        codec.verify_ready(path, expected_task_id=9, expected_lease_id=LEASE_ID)
    assert codec.find_reusable_final(9) is None
