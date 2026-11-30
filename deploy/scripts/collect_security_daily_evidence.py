#!/usr/bin/env python3
"""从主机日志生成脱敏安全日报证据快照。

该采集器只输出聚合计数和覆盖状态，不把日志原文、IP、账号或请求路径写入
快照。它是主机侧的独立入口；平台 API 只消费已经落盘的 JSON，不读取主机日志。
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import json
import os as os
import re
import stat
import sys
from collections import Counter
from collections.abc import Iterator, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import collect_security_daily_evidence_report as _report  # noqa: E402
from collect_security_daily_evidence_report import (  # noqa: E402
    ACCEPTED_SSH,
    AGGREGATION_OVERFLOW_KEY,
    DEFAULT_DOCKER_ROOT,
    DEFAULT_OWNER_UID,
    DEFAULT_WEB_LOG,
    FAIL2BAN_BAN,
    FAIL2BAN_MESSAGE_RE,
    FAILED_SSH,
    HTTP_STATUS,
    IPV4_RE,
    IPV6_RE,
    ISO_PREFIX,
    MONTHS,
    NGINX_BRACKET_DATE,
    SENSITIVE_MARKERS,
    SENSITIVE_PATH,
    SHANGHAI_TZ,
    SPACE_ISO_PREFIX,
    SSHD_MESSAGE_RE,
    SYSLOG_PREFIX,
    WEB_BRACKET_URI_RE,
    WEB_LEAD_URI_RE,
    WEB_METHOD_URI_RE,
    CollectorError,
    LogCounts,
    OpenLogFile,
    WebCounts,
    _assemble_report_payload,
)
from render_security_daily_report import parse_report  # noqa: E402

MAX_LOG_BYTES = 256 * 1024 * 1024
MAX_DECOMPRESSED_LOG_BYTES = 256 * 1024 * 1024
MAX_LOG_LINE_BYTES = 64 * 1024
MAX_LOG_LINES = 2_000_000
MAX_DISTINCT_AGGREGATION_KEYS = 4_096
PRODUCTION_OUTPUT_DIR = Path(
    "/var/lib/sms-platform/security-report/control/incoming"
)
PRODUCTION_OUTPUT_UID = 0
PRODUCTION_OUTPUT_GID = 10001
PRODUCTION_READER_UID = 10001
PRODUCTION_SNAPSHOT_UID = 0
PRODUCTION_SNAPSHOT_GID = 10001

__all__ = [
    "ACCEPTED_SSH",
    "AGGREGATION_OVERFLOW_KEY",
    "DEFAULT_DOCKER_ROOT",
    "DEFAULT_OWNER_UID",
    "DEFAULT_WEB_LOG",
    "FAIL2BAN_BAN",
    "FAIL2BAN_MESSAGE_RE",
    "FAILED_SSH",
    "HTTP_STATUS",
    "IPV4_RE",
    "IPV6_RE",
    "ISO_PREFIX",
    "MAX_DECOMPRESSED_LOG_BYTES",
    "MAX_DISTINCT_AGGREGATION_KEYS",
    "MAX_LOG_BYTES",
    "MAX_LOG_LINES",
    "MAX_LOG_LINE_BYTES",
    "MONTHS",
    "NGINX_BRACKET_DATE",
    "PRODUCTION_OUTPUT_DIR",
    "PRODUCTION_OUTPUT_GID",
    "PRODUCTION_OUTPUT_UID",
    "PRODUCTION_READER_UID",
    "PRODUCTION_SNAPSHOT_GID",
    "PRODUCTION_SNAPSHOT_UID",
    "SENSITIVE_MARKERS",
    "SENSITIVE_PATH",
    "SHANGHAI_TZ",
    "SPACE_ISO_PREFIX",
    "SSHD_MESSAGE_RE",
    "SYSLOG_PREFIX",
    "WEB_BRACKET_URI_RE",
    "WEB_LEAD_URI_RE",
    "WEB_METHOD_URI_RE",
    "CollectorError",
    "LogCounts",
    "OpenLogFile",
    "WebCounts",
    "collect_report",
    "main",
    "parse_report",
    "write_snapshot",
]

_coverage = _report._coverage
_detail = _report._detail
_docker_log_content = _report._docker_log_content
_docker_log_line_date = _report._docker_log_line_date
_docker_log_line_date_obj = _report._docker_log_line_date_obj
_first_ip = _report._first_ip
_line_date = _report._line_date
_line_matches_date = _report._line_matches_date
_platform_containers = _report._platform_containers
_runtime_rows = _report._runtime_rows
_sanitize_uri = _report._sanitize_uri
_web_container_logs = _report._web_container_logs
_web_uri = _report._web_uri


def _increment_bounded(counter: Counter[str], key: str) -> None:
    """限制外部可控聚合键基数，超限后只增加固定 overflow 桶。"""

    if key in counter or len(counter) < MAX_DISTINCT_AGGREGATION_KEYS:
        counter[key] += 1
    else:
        counter[AGGREGATION_OVERFLOW_KEY] += 1


def _log_file_paths(path: Path) -> list[OpenLogFile]:
    """以父目录 FD 固定主日志及轮转文件，拒绝链接和多硬链接。"""

    candidates = (
        path,
        path.with_name(path.name + ".1"),
        path.with_name(path.name + ".1.gz"),
    )
    files: list[OpenLogFile] = []
    try:
        parent_descriptor = os.open(
            path.parent,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
        )
    except OSError as error:
        if isinstance(error, FileNotFoundError):
            return []
        raise CollectorError("security evidence log directory is unavailable") from error
    try:
        for candidate in candidates:
            try:
                descriptor = os.open(
                    candidate.name,
                    os.O_RDONLY
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0),
                    dir_fd=parent_descriptor,
                )
            except FileNotFoundError:
                continue
            except OSError:
                # Symlinks, special files and transient rotations are not evidence.
                continue
            try:
                metadata = os.fstat(descriptor)
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                    os.close(descriptor)
                    continue
                if metadata.st_size > MAX_LOG_BYTES:
                    raise CollectorError("security evidence log is too large")
                files.append(
                    OpenLogFile(
                        descriptor=descriptor,
                        compressed=candidate.suffix == ".gz",
                    )
                )
            except BaseException:
                if all(item.descriptor != descriptor for item in files):
                    os.close(descriptor)
                raise
    except BaseException:
        for item in files:
            with contextlib.suppress(OSError):
                os.close(item.descriptor)
        raise
    finally:
        os.close(parent_descriptor)
    return files


def _iter_lines(paths: Sequence[OpenLogFile]) -> Iterator[str]:
    """从已固定 inode 流式读取，约束解压字节、单行和总行数。"""

    total_bytes = 0
    total_lines = 0
    pending = list(paths)
    try:
        while pending:
            opened = pending.pop(0)
            try:
                try:
                    raw_file = os.fdopen(opened.descriptor, "rb", closefd=True)
                except OSError:
                    os.close(opened.descriptor)
                    raise
                with raw_file as raw_stream:
                    stream = (
                        gzip.GzipFile(fileobj=raw_stream, mode="rb")
                        if opened.compressed
                        else raw_stream
                    )
                    try:
                        while True:
                            raw_line = stream.readline(MAX_LOG_LINE_BYTES + 1)
                            if not raw_line:
                                break
                            if len(raw_line) > MAX_LOG_LINE_BYTES:
                                raise CollectorError("security evidence log line is too large")
                            total_bytes += len(raw_line)
                            total_lines += 1
                            if total_bytes > MAX_DECOMPRESSED_LOG_BYTES:
                                raise CollectorError(
                                    "security evidence decompressed log is too large"
                                )
                            if total_lines > MAX_LOG_LINES:
                                raise CollectorError("security evidence log has too many lines")
                            yield raw_line.decode("utf-8", errors="replace")
                    finally:
                        if opened.compressed:
                            stream.close()
            except (OSError, EOFError, UnicodeError) as error:
                raise CollectorError("security evidence log is unavailable") from error
    finally:
        for opened in pending:
            with contextlib.suppress(OSError):
                os.close(opened.descriptor)


def _scan_log(
    path: Path,
    report_date: date,
    patterns: Sequence[re.Pattern[str]],
    *,
    source_pattern: re.Pattern[str] | None = None,
    message_required: re.Pattern[str] | None = None,
    bracketed_empty_is_zero: bool = False,
) -> LogCounts:
    """只扫描固定日志文件并返回匹配计数，不保留任何原始行。

    message_required 用于限定真实程序日志（如 sshd/fail2ban），避免把
    sudo COMMAND 等命令文本里的关键词误判为安全事件。
    """

    files = _log_file_paths(path)
    if not files:
        return LogCounts(False)
    counters = [0] * len(patterns)
    total = 0
    sources: Counter[str] = Counter()
    earliest: date | None = None
    latest: date | None = None
    for line in _iter_lines(files):
        line_date = _line_date(line, report_date.year)
        if line_date is not None:
            if earliest is None or line_date < earliest:
                earliest = line_date
            if latest is None or line_date > latest:
                latest = line_date
        if not _line_matches_date(line, report_date):
            continue
        total += 1
        if message_required is not None and message_required.search(line) is None:
            continue
        for index, pattern in enumerate(patterns):
            if pattern.search(line):
                counters[index] += 1
        if source_pattern is not None and source_pattern.search(line):
            source = _first_ip(line)
            if source is not None:
                _increment_bounded(sources, source)
    top_sources = tuple(
        sorted(sources.items(), key=lambda item: (-item[1], item[0]))[:5]
    )
    if total == 0:
        if (
            bracketed_empty_is_zero
            and earliest is not None
            and latest is not None
            and earliest < report_date < latest
        ):
            return LogCounts(True)
        return LogCounts(False, unattributed=True)
    if len(counters) > 3:
        raise ValueError("unsupported log pattern count")
    return LogCounts(
        True,
        total,
        first=counters[0] if len(counters) > 0 else 0,
        second=counters[1] if len(counters) > 1 else 0,
        third=counters[2] if len(counters) > 2 else 0,
        top_sources=top_sources,
    )


def _scan_web(
    web_log: Path,
    docker_root: Path,
    report_date: date,
) -> WebCounts:
    """聚合 Nginx 访问日志：优先持久化文件，缺失时回退容器 stdout 日志。"""

    files = _log_file_paths(web_log)
    docker_logs = _web_container_logs(docker_root) if not files else []
    if not files and not docker_logs:
        return WebCounts(False)
    earliest: date | None = None

    def observe(line_date: date | None) -> None:
        nonlocal earliest
        if line_date is not None and (earliest is None or line_date < earliest):
            earliest = line_date

    total = 0
    status_count = 0
    count_4xx = 0
    count_5xx = 0
    sensitive = 0
    five_xx: Counter[str] = Counter()
    four_xx: Counter[str] = Counter()
    sensitive_paths: Counter[str] = Counter()
    for line in _iter_lines(files):
        observe(_line_date(line, report_date.year))
        if not _line_matches_date(line, report_date):
            continue
        status_match = HTTP_STATUS.search(line)
        if status_match is None:
            continue
        total += 1
        status_count += 1
        status = int(status_match.group("status"))
        uri = _web_uri(line)
        if 400 <= status < 500:
            count_4xx += 1
            if uri is not None:
                _increment_bounded(four_xx, uri)
        elif 500 <= status < 600:
            count_5xx += 1
            if uri is not None:
                _increment_bounded(five_xx, uri)
        if uri is not None and SENSITIVE_PATH.search(uri):
            sensitive += 1
            normalized_uri = uri.casefold()
            for marker in SENSITIVE_MARKERS:
                if marker in normalized_uri:
                    sensitive_paths[marker] += 1
    for candidate in docker_logs:
        for line in _iter_lines(_log_file_paths(candidate)):
            observe(_docker_log_line_date_obj(line))
            if not _docker_log_line_date(line, report_date):
                continue
            content = _docker_log_content(line)
            status_match = HTTP_STATUS.search(content)
            if status_match is None:
                continue
            total += 1
            status_count += 1
            status = int(status_match.group("status"))
            uri = _web_uri(content)
            if 400 <= status < 500:
                count_4xx += 1
                if uri is not None:
                    _increment_bounded(four_xx, uri)
            elif 500 <= status < 600:
                count_5xx += 1
                if uri is not None:
                    _increment_bounded(five_xx, uri)
            if uri is not None and SENSITIVE_PATH.search(uri):
                sensitive += 1
                normalized_uri = uri.casefold()
                for marker in SENSITIVE_MARKERS:
                    if marker in normalized_uri:
                        sensitive_paths[marker] += 1
    if earliest is None or earliest > report_date:
        return WebCounts(False, unattributed=True)
    return WebCounts(
        available=True,
        total=total,
        status_count=status_count,
        count_4xx=count_4xx,
        count_5xx=count_5xx,
        sensitive=sensitive,
        top_5xx=tuple(
            sorted(five_xx.items(), key=lambda item: (-item[1], item[0]))[:5]
        ),
        top_4xx=tuple(
            sorted(four_xx.items(), key=lambda item: (-item[1], item[0]))[:5]
        ),
        sensitive_paths=tuple(
            sorted(sensitive_paths.items(), key=lambda item: (-item[1], item[0]))
        ),
    )


def collect_report(
    report_date: date,
    *,
    generated_at: datetime,
    auth_log: Path,
    fail2ban_log: Path,
    web_log: Path,
    docker_root: Path,
) -> dict[str, Any]:
    """生成一份只含聚合事实的安全日报 payload。"""

    if generated_at.tzinfo is None or generated_at.utcoffset() != timedelta(hours=8):
        raise CollectorError("generated_at must use +08:00")
    period_end = datetime.combine(
        report_date,
        datetime.max.time().replace(microsecond=0),
        tzinfo=SHANGHAI_TZ,
    )
    if generated_at <= period_end:
        raise CollectorError("generated_at must be after the report period")

    ssh = _scan_log(
        auth_log,
        report_date,
        (FAILED_SSH, ACCEPTED_SSH),
        source_pattern=FAILED_SSH,
        message_required=SSHD_MESSAGE_RE,
    )
    bans = _scan_log(
        fail2ban_log,
        report_date,
        (FAIL2BAN_BAN,),
        message_required=FAIL2BAN_MESSAGE_RE,
        bracketed_empty_is_zero=True,
    )
    web = _scan_web(web_log, docker_root, report_date)
    return _assemble_report_payload(
        report_date,
        period_end=period_end,
        generated_at=generated_at,
        ssh=ssh,
        bans=bans,
        web=web,
        docker_root=docker_root,
    )


def _write_all(descriptor: int, payload: bytes) -> None:
    offset = 0
    while offset < len(payload):
        written = os.write(descriptor, payload[offset:])
        if written <= 0:
            raise CollectorError("security evidence snapshot could not be written")
        offset += written


def _safe_production_snapshot_metadata(
    metadata: os.stat_result,
    *,
    allow_legacy_reader_owner: bool,
) -> bool:
    """只接受 root 快照；原子覆盖时兼容一次旧 reader-owned inode。"""

    allowed_uids = {PRODUCTION_SNAPSHOT_UID}
    if allow_legacy_reader_owner:
        allowed_uids.add(PRODUCTION_READER_UID)
    return (
        stat.S_ISREG(metadata.st_mode)
        and metadata.st_uid in allowed_uids
        and metadata.st_gid == PRODUCTION_SNAPSHOT_GID
        and stat.S_IMODE(metadata.st_mode) == 0o640
        and metadata.st_nlink == 1
    )


def _write_fixed_production_snapshot(
    payload: dict[str, Any],
    output_dir: Path,
    *,
    owner_uid: int,
) -> Path:
    """在预建且不可由容器重命名的目录中原子写生产快照。"""

    if (
        os.geteuid() != 0
        or output_dir != PRODUCTION_OUTPUT_DIR
        or owner_uid != PRODUCTION_READER_UID
    ):
        raise CollectorError("production security evidence output contract is invalid")
    try:
        if output_dir.resolve(strict=True) != output_dir:
            raise CollectorError("production security evidence output directory is unsafe")
        directory_descriptor = os.open(
            output_dir,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
        )
    except (OSError, CollectorError) as error:
        if isinstance(error, CollectorError):
            raise
        raise CollectorError(
            "production security evidence output directory is unavailable"
        ) from error

    temporary_name: str | None = None
    try:
        metadata = os.fstat(directory_descriptor)
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != PRODUCTION_OUTPUT_UID
            or metadata.st_gid != PRODUCTION_OUTPUT_GID
            or stat.S_IMODE(metadata.st_mode) != 0o750
        ):
            raise CollectorError("production security evidence output directory is unsafe")

        report_date = str(payload["report_date"])
        try:
            if date.fromisoformat(report_date).isoformat() != report_date:
                raise ValueError
        except (TypeError, ValueError) as error:
            raise CollectorError("security evidence report date is invalid") from error
        destination_name = f"{report_date}.json"
        temporary_name = f".{report_date}.{os.getpid()}.{os.urandom(8).hex()}.tmp"
        descriptor = os.open(
            temporary_name,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
            0o600,
            dir_fd=directory_descriptor,
        )
        try:
            temporary_metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(temporary_metadata.st_mode)
                or temporary_metadata.st_nlink != 1
            ):
                raise CollectorError("security evidence snapshot file is unsafe")
            if (
                temporary_metadata.st_uid != PRODUCTION_SNAPSHOT_UID
                or temporary_metadata.st_gid != PRODUCTION_SNAPSHOT_GID
            ):
                os.fchown(
                    descriptor,
                    PRODUCTION_SNAPSHOT_UID,
                    PRODUCTION_SNAPSHOT_GID,
                )
            os.fchmod(descriptor, 0o640)
            if not _safe_production_snapshot_metadata(
                os.fstat(descriptor),
                allow_legacy_reader_owner=False,
            ):
                raise CollectorError("security evidence snapshot file is unsafe")
            encoded = json.dumps(
                payload,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            _write_all(descriptor, encoded)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

        try:
            destination_metadata = os.stat(
                destination_name,
                dir_fd=directory_descriptor,
                follow_symlinks=False,
            )
        except FileNotFoundError:
            pass
        else:
            if not _safe_production_snapshot_metadata(
                destination_metadata,
                allow_legacy_reader_owner=True,
            ):
                raise CollectorError("existing security evidence snapshot is unsafe")
        os.replace(
            temporary_name,
            destination_name,
            src_dir_fd=directory_descriptor,
            dst_dir_fd=directory_descriptor,
        )
        temporary_name = None
        os.fsync(directory_descriptor)
        return output_dir / destination_name
    except OSError as error:
        raise CollectorError("security evidence snapshot could not be written") from error
    finally:
        if temporary_name is not None:
            with contextlib.suppress(OSError):
                os.unlink(temporary_name, dir_fd=directory_descriptor)
        os.close(directory_descriptor)


def write_snapshot(
    payload: dict[str, Any],
    output_dir: Path,
    *,
    owner_uid: int,
    fixed_production: bool = False,
) -> Path:
    """以固定权限原子写入指定日期快照。"""

    if fixed_production:
        return _write_fixed_production_snapshot(
            payload,
            output_dir,
            owner_uid=owner_uid,
        )

    try:
        if output_dir.exists() and output_dir.is_symlink():
            raise CollectorError("security evidence output directory is unsafe")
        output_dir.mkdir(mode=0o750, parents=False, exist_ok=True)
        if os.geteuid() == 0:
            os.chown(output_dir, 0, -1)
            os.chmod(output_dir, 0o750)
        metadata = output_dir.lstat()
    except (OSError, CollectorError) as error:
        if isinstance(error, CollectorError):
            raise
        raise CollectorError("security evidence output directory is unavailable") from error
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        raise CollectorError("security evidence output directory is unavailable")
    report_date = str(payload["report_date"])
    destination = output_dir / f"{report_date}.json"
    temporary = output_dir / f".{report_date}.{os.getpid()}.tmp"
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
        )
        os.chmod(temporary, 0o640)
        if os.geteuid() == 0:
            os.chown(temporary, owner_uid, -1)
        os.replace(temporary, destination)
        if os.geteuid() == 0:
            os.chown(output_dir, owner_uid, -1)
            os.chmod(output_dir, 0o750)
    except OSError as error:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise CollectorError("security evidence snapshot could not be written") from error
    return destination


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Write a redacted security daily evidence snapshot"
    )
    parser.add_argument("--report-date", type=date.fromisoformat)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--auth-log", type=Path, default=Path("/var/log/auth.log"))
    parser.add_argument("--fail2ban-log", type=Path, default=Path("/var/log/fail2ban.log"))
    parser.add_argument("--web-log", type=Path, default=DEFAULT_WEB_LOG)
    parser.add_argument("--docker-root", type=Path, default=DEFAULT_DOCKER_ROOT)
    parser.add_argument("--owner-uid", type=int, default=DEFAULT_OWNER_UID)
    parser.add_argument("--fixed-production-output", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    now = datetime.now(SHANGHAI_TZ)
    report_date = args.report_date or (now.date() - timedelta(days=1))
    try:
        payload = collect_report(
            report_date,
            generated_at=now,
            auth_log=args.auth_log,
            fail2ban_log=args.fail2ban_log,
            web_log=args.web_log,
            docker_root=args.docker_root,
        )
        destination = write_snapshot(
            payload,
            args.output_dir,
            owner_uid=args.owner_uid,
            fixed_production=args.fixed_production_output,
        )
    except (CollectorError, ValueError):
        print("security evidence collection blocked", file=sys.stderr)
        return 1
    print(f"security evidence snapshot written: {destination.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
