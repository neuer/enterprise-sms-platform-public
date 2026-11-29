"""分帧 AES-GCM 导出密文的数据契约、格式常量与已认证流式下载句柄。"""

from __future__ import annotations

import csv
import hashlib
import io
import os
import re
import stat
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, BinaryIO
from uuid import UUID

if TYPE_CHECKING:
    from app.services.export_file import ExportFileCodec

LEGACY_MAGIC = b"SMSX1"
MAGIC = b"SMSX2"
FORMAT_VERSION = 2
VERSION_SIZE = 2
LENGTH_SIZE = 4
FRAME_KIND_SIZE = 1
DEFAULT_FRAME_SIZE = 64 * 1024
MAX_TERMINAL_PLAINTEXT = 1024
MANIFEST_STATE_COMPLETE = "complete"
SHANGHAI = timezone(timedelta(hours=8))
DANGEROUS_CSV_RE = re.compile(r"^[\s\t\r\n]*(?:[=+\-@])")
EXPORT_FILENAME = re.compile(
    r"^export-(?P<task_id>[1-9][0-9]*)-"
    r"(?P<lease_id>[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-"
    r"[89ab][0-9a-f]{3}-[0-9a-f]{12})[.]smsx$"
)
EXPORT_ARTIFACT_NAME = re.compile(
    r"^export-(?P<task_id>[1-9][0-9]*)-"
    r"(?P<lease_id>[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-"
    r"[89ab][0-9a-f]{3}-[0-9a-f]{12})(?P<suffix>[.](?:part|smsx))$"
)
MANIFEST_KEYS = frozenset(
    {
        "created_at",
        "ciphertext_sha256",
        "ciphertext_size",
        "format_version",
        "lease_id",
        "row_count",
        "state",
        "task_id",
    }
)
QUARANTINE_DIR_NAME = "quarantine"


class ExportWriteInterrupted(BaseException):
    """模拟进程在写入边界被杀死；不走 Exception 清理。"""

    def __init__(self, stage: str) -> None:
        super().__init__(stage)
        self.stage = stage


@dataclass(frozen=True, slots=True)
class ExportReadyFile:
    path: Path
    task_id: int
    lease_id: UUID
    row_count: int | None
    format_version: int
    ciphertext_sha256: str | None
    ciphertext_size: int | None
    state: str
    created_at: datetime | None


@dataclass(frozen=True, slots=True)
class ExportArtifact:
    path: Path
    task_id: int
    lease_id: UUID
    suffix: str


class _CiphertextDigest:
    def __init__(self) -> None:
        self._digest = hashlib.sha256()
        self.size = 0

    def update(self, data: bytes) -> None:
        self._digest.update(data)
        self.size += len(data)

    def hexdigest(self) -> str:
        return self._digest.hexdigest()


def _file_identity(value: os.stat_result) -> tuple[int, int, int, int, int]:
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)


class PreparedExportDownload:
    """持有完整认证后的密文描述符；拒绝路径替换，不创建明文中间文件。"""

    def __init__(
        self,
        codec: ExportFileCodec,
        path: Path,
        source: BinaryIO,
        directory_fd: int,
        *,
        task_id: int,
        lease_id: UUID,
        version: int,
        legacy: bool,
        identity: tuple[int, int, int, int, int],
        row_count: int | None,
    ) -> None:
        self.codec = codec
        self.path = path
        self.source = source
        self.directory_fd = directory_fd
        self.task_id = task_id
        self.lease_id = lease_id
        self.version = version
        self.legacy = legacy
        self.identity = identity
        self.row_count = row_count
        self._started = False
        self._close_lock = Lock()

    @property
    def closed(self) -> bool:
        return self.source.closed

    def close(self) -> None:
        """拒绝、响应取消和流完成均可重复调用，不依赖垃圾回收。"""

        with self._close_lock:
            try:
                self.source.close()
            finally:
                if self.directory_fd >= 0:
                    descriptor, self.directory_fd = self.directory_fd, -1
                    os.close(descriptor)

    def _assert_descriptor(self) -> None:
        if self.closed or _file_identity(os.fstat(self.source.fileno())) != self.identity:
            raise ValueError("export ciphertext resource changed")

    def assert_current(self) -> None:
        """在最终授权事务内以固定目录描述符复核路径仍指向已验证资源。"""

        self._assert_descriptor()
        current = os.stat(self.path.name, dir_fd=self.directory_fd, follow_symlinks=False)
        if not stat.S_ISREG(current.st_mode) or _file_identity(current) != self.identity:
            raise ValueError("export ciphertext resource changed")

    def iter_decrypted(self) -> Iterator[bytes]:
        """只读取已验证的同一描述符，流式逐帧认证且始终关闭资源。"""

        if self._started:
            raise ValueError("export stream already started")
        self._started = True
        try:
            self._assert_descriptor()
            self.source.seek(len(MAGIC) + VERSION_SIZE)
            frames = (
                self.codec._iter_legacy(self.source, self.version)
                if self.legacy
                else self.codec._iter_v2(
                    self.source,
                    self.version,
                    self.task_id,
                    self.lease_id,
                    verify_terminal=False,
                )
            )
            for plaintext in frames:
                self._assert_descriptor()
                yield plaintext
            self._assert_descriptor()
        finally:
            self.close()


def _csv_cell(value: object) -> str:
    text = "" if value is None else str(value)
    return "'" + text if DANGEROUS_CSV_RE.match(text) else text


def _csv_line(values: Sequence[object]) -> bytes:
    output = io.StringIO(newline="")
    csv.writer(output, lineterminator="\r\n").writerow([_csv_cell(value) for value in values])
    return output.getvalue().encode("utf-8")
