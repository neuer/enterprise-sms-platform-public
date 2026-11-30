"""API UAT 运行器的协议契约、等待辅助、HTTP 客户端与 Compose 探针。"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

CASE_IDS = tuple(
    [f"{value:02d}" for value in range(5, 21)] + ["24", "25", "26", "27", "29"]
)
REQUIRED_APPS = frozenset({"app-iam", "app-oa", "app-mkt"})
SAFE_VARIABLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SAFE_DATABASE_VALUE = re.compile(r"^[A-Za-z0-9_.:@+\-]+$")
SHANGHAI = ZoneInfo("Asia/Shanghai")
TAB_ID = "00000000000000000000000000000001"


def _e2e() -> Any:
    return sys.modules["e2e_api"]


class UatFailure(RuntimeError):
    """仅包含用例编号和安全摘要，不携带响应或业务载荷。"""


class CommandFailure(UatFailure):
    def __init__(self, executable: str, returncode: int) -> None:
        super().__init__(f"command failed: {Path(executable).name} rc={returncode}")


class Runner(Protocol):
    def run(self, command: Sequence[str], *, cwd: Path | None = None) -> bytes: ...


class CommandRunner:
    def run(self, command: Sequence[str], *, cwd: Path | None = None) -> bytes:
        if isinstance(command, (str, bytes)) or not command:
            raise ValueError("command must be a non-empty argv sequence")
        argv = [str(item) for item in command]
        result = subprocess.run(argv, cwd=cwd, capture_output=True, check=False)
        if result.returncode != 0:
            raise CommandFailure(argv[0], result.returncode)
        return result.stdout


class RollbackStack:
    """保存同步恢复动作；无论单项失败与否均按 LIFO 尽力执行。"""

    def __init__(self) -> None:
        self._callbacks: list[Callable[[], object]] = []

    def defer(self, callback: Callable[[], object]) -> None:
        self._callbacks.append(callback)

    def restore(self) -> tuple[str, ...]:
        errors: list[str] = []
        while self._callbacks:
            callback = self._callbacks.pop()
            try:
                callback()
            except Exception as error:  # 恢复必须继续执行其余动作
                # 只保留固定 HTTP 状态，既能定位受保护清理失败，也不输出响应/凭据。
                status = (
                    re.search(
                        r"(?:returned|failed|cleanup) HTTP ([1-5][0-9]{2})(?:$|\s)",
                        str(error),
                    )
                    if isinstance(error, UatFailure)
                    else None
                )
                errors.append(
                    f"UatFailure:HTTP_{status.group(1)}"
                    if status
                    else type(error).__name__
                )
        return tuple(errors)


def wait_until[T](
    case_id: str,
    predicate: Callable[[], T | None],
    *,
    timeout_s: float,
    interval_s: float = 0.2,
    clock: Callable[[], float] | None = None,
    sleeper: Callable[[float], None] | None = None,
) -> T:
    if timeout_s <= 0 or interval_s <= 0:
        raise ValueError("wait bounds must be positive")
    active_clock = time.monotonic if clock is None else clock
    active_sleeper = time.sleep if sleeper is None else sleeper
    deadline = active_clock() + timeout_s
    while active_clock() <= deadline:
        value = predicate()
        if value is not None:
            return value
        active_sleeper(interval_s)
    raise UatFailure(f"UAT-{case_id} timeout")


def wait_for_freq_minute_slack(
    *,
    min_remaining_s: float = 8,
    clock: Callable[[], datetime] | None = None,
    sleeper: Callable[[float], None] | None = None,
) -> None:
    """避开验证码分钟窗翻越，避免 UAT-07 两次发送跨自然分钟。"""

    if min_remaining_s <= 0 or min_remaining_s >= 60:
        raise ValueError("freq minute slack must be within (0, 60)")
    now = (clock or (lambda: datetime.now(UTC)))()
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("freq minute clock must be timezone-aware")
    remaining = 60 - now.second - now.microsecond / 1_000_000
    if remaining < min_remaining_s:
        (time.sleep if sleeper is None else sleeper)(remaining + 0.05)


def closed_market_window(now: datetime) -> tuple[str, datetime]:
    """构造当前时刻之外的短窗口，并返回下一次窗口起点。"""

    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("market window clock must be timezone-aware")
    local = now.astimezone(SHANGHAI)
    minute_of_day = local.hour * 60 + local.minute
    if minute_of_day <= 1436:
        start_minute = minute_of_day + 2
        expected_date = local.date()
    else:
        start_minute = 0
        expected_date = (local + timedelta(days=1)).date()
    end_minute = start_minute + 1
    window = (
        f"{start_minute // 60:02d}:{start_minute % 60:02d}-"
        f"{end_minute // 60:02d}:{end_minute % 60:02d}"
    )
    expected = datetime(
        expected_date.year,
        expected_date.month,
        expected_date.day,
        start_minute // 60,
        start_minute % 60,
        tzinfo=SHANGHAI,
    )
    return window, expected


def parse_stat_snapshot(raw: str) -> tuple[tuple[str, int, int, int, int, int], ...]:
    """解析只含日期与聚合整数的 stat_daily 安全快照。"""

    if not raw:
        return ()
    rows: list[tuple[str, int, int, int, int, int]] = []
    for encoded in raw.split(";"):
        fields = encoded.split("|")
        if len(fields) != 6 or re.fullmatch(r"\d{4}-\d{2}-\d{2}", fields[0]) is None:
            raise UatFailure("invalid stat snapshot")
        values = [int(value) for value in fields[1:]]
        if any(value < 0 for value in values):
            raise UatFailure("invalid stat snapshot")
        rows.append((fields[0], values[0], values[1], values[2], values[3], values[4]))
    return tuple(rows)


def load_keys(path: Path) -> dict[str, str]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("API key file is unavailable") from error
    if not isinstance(document, dict):
        raise ValueError("API key file must be an object")
    keys = {str(name): value for name, value in document.items() if isinstance(value, str)}
    if not REQUIRED_APPS.issubset(keys) or any(not keys[name] for name in REQUIRED_APPS):
        raise ValueError("API keys are incomplete")
    return keys


def verify_callback_signature(
    secret: str,
    *,
    raw_body: str,
    timestamp: str,
    signature: str,
    now_s: int,
) -> bool:
    try:
        sent_at = int(timestamp)
    except ValueError:
        return False
    if abs(now_s - sent_at) > 300:
        return False
    expected = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.{raw_body}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    data: object


class HttpTransport(Protocol):
    def request(
        self,
        method: str,
        path: str,
        *,
        payload: object = None,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResponse: ...


class HttpClient:
    def __init__(self, base_url: str, *, timeout_s: float = 15) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s

    def request(
        self,
        method: str,
        path: str,
        *,
        payload: object = None,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResponse:
        body = None
        request_headers = {"Accept": "application/json"}
        if headers:
            request_headers.update(headers)
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=body,
            headers=request_headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                raw = response.read()
                return HttpResponse(response.status, json.loads(raw) if raw else None)
        except urllib.error.HTTPError as error:
            raw = error.read()
            try:
                data = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                data = None
            return HttpResponse(error.code, data)
        except (OSError, TimeoutError) as error:
            raise UatFailure("HTTP transport failed") from error


class ComposeProbe:
    """只运行 Compose argv，并向用例返回安全的标量事实。"""

    def __init__(
        self,
        runner: Runner,
        *,
        compose_file: Path,
        repository_root: Path,
    ) -> None:
        self.runner = runner
        self.compose_file = compose_file
        self.repository_root = repository_root

    def _compose(self, *arguments: str) -> list[str]:
        return [
            "docker",
            "compose",
            "-f",
            str(self.compose_file),
            "--profile",
            "dev",
            *arguments,
        ]

    def psql_value(self, sql: str, **variables: str) -> str:
        rendered = sql
        for name, value in variables.items():
            token = f":'{name}'"
            if (
                SAFE_VARIABLE.fullmatch(name) is None
                or SAFE_DATABASE_VALUE.fullmatch(value) is None
                or len(value) > 128
                or token not in rendered
            ):
                raise ValueError("invalid database probe variable")
            rendered = rendered.replace(token, f"'{value}'")
        if re.search(r":'[A-Za-z_][A-Za-z0-9_]*'", rendered):
            raise ValueError("unbound database probe variable")
        output = self.runner.run(
            self._compose(
                "exec",
                "-T",
                "postgres",
                "psql",
                "-X",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "sms_owner",
                "-d",
                "sms",
                "-Atc",
                rendered,
            ),
            cwd=self.repository_root,
        )
        return output.decode("utf-8", errors="strict").strip()

    def psql_execute(self, sql: str, **variables: str) -> None:
        self.psql_value(sql, **variables)

    def psql_count(self, sql: str, **variables: str) -> int:
        if re.match(r"^\s*SELECT\s+count\(\*\)\s+FROM\b", sql, re.IGNORECASE) is None:
            raise ValueError("database probe must be count-only")
        value = self.psql_value(sql, **variables)
        if not value.isdecimal():
            raise UatFailure("UAT database probe returned invalid count")
        return int(value)

    def start_beat(self) -> None:
        self.runner.run(self._compose("start", "beat"), cwd=self.repository_root)

    def stop_beat(self, rollback: RollbackStack) -> None:
        rollback.defer(self.start_beat)
        self.runner.run(self._compose("stop", "beat"), cwd=self.repository_root)

    def redis_int(self, key: str) -> int:
        if not key or any(character.isspace() for character in key):
            raise ValueError("invalid Redis probe key")
        output = self.runner.run(
            self._compose(
                "exec",
                "-T",
                "redis-control",
                "sh",
                "-ec",
                (
                    'exec redis-cli --user sms_control --askpass --raw GET "$1" '
                    "< /run/secrets/redis_control_password"
                ),
                "sh",
                key,
            ),
            cwd=self.repository_root,
        )
        value = output.decode("ascii", errors="strict").strip()
        if value in {"", "(nil)"}:
            return 0
        if not value.isdecimal():
            raise UatFailure("UAT Redis probe returned invalid count")
        return int(value)
