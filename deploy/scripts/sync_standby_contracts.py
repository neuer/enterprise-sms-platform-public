"""冷备同步契约模型、环境校验与远端对账混入类。"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import stat
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

from failover_common import (
    BACKUP_PASSPHRASE_GENERATION_ID_FILE,
    RECOVERY_CRYPTO_GENERATION_ID_FILE,
    DeadlineExceeded,
    atomic_write_json,
    fsync_directory,
    sha256_file,
    validate_generation_id,
    validate_passphrase_file,
    validate_remote,
)

DATABASE_PATTERN = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
SECRET_KEY_PATTERN = re.compile(r"(?i)(password|secret|token|api_?key)")
PRODUCTION_FLAGS = {
    "ENVIRONMENT": "production",
    "DEBUG": "0",
    "AUTH_MOCK": "0",
    "VENDOR_MOCK": "0",
}
BACKUP_CAPACITY_PERCENT = 70
BACKUP_SIZE_NUMERATOR = 3
BACKUP_SIZE_DENOMINATOR = 2
REMOTE_INCOMING_TTL_MINUTES = 24 * 60
REMOTE_ENV_BLOCKLIST = frozenset(
    {"RSYNC_RSH", "GIT_SSH_COMMAND", "RSYNC_CONNECT_PROG", "RSYNC_PROXY"}
)
PRODUCTION_OPERATOR_UID = 1000
PRODUCTION_OPERATOR_GID = 1000
PRODUCTION_GIT_ENV = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/nonexistent",
    "XDG_CONFIG_HOME": "/nonexistent",
    "LANG": "C",
    "LC_ALL": "C",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ASKPASS": "/bin/false",
    "SSH_ASKPASS": "/bin/false",
    "GIT_PAGER": "cat",
    "PAGER": "cat",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_NO_REPLACE_OBJECTS": "1",
}
PRODUCTION_GIT_PREFIX = (
    "/usr/bin/git",
    "--no-pager",
    "--no-optional-locks",
    "--no-replace-objects",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.untrackedCache=false",
    "-c",
    "core.pager=cat",
    "-c",
    "pager.status=false",
    "-c",
    "credential.helper=",
    "-c",
    "protocol.ext.allow=never",
)
OPERATION_PHASES = (
    "intent_created",
    "staged",
    "verified",
    "snapshot_published",
    "current_committed",
)


class Runner(Protocol):
    def run(
        self,
        command: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        input_bytes: bytes | None = None,
        timeout: float | None = None,
        user: int | None = None,
        group: int | None = None,
        extra_groups: Sequence[int] | None = None,
    ) -> bytes: ...

    def pipeline_to_file(
        self,
        producer: list[str],
        consumer: list[str],
        output_path: Path,
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
        user: int | None = None,
        group: int | None = None,
        extra_groups: Sequence[int] | None = None,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class StandbyTarget:
    host: str
    user: str
    root: str
    port: int = 22

    def validated(self) -> StandbyTarget:
        host, user, root = validate_remote(self.host, self.user, self.root)
        if not 1 <= self.port <= 65535:
            raise ValueError("invalid standby SSH port")
        return StandbyTarget(host, user, root, self.port)


@dataclass(frozen=True, slots=True)
class SyncConfig:
    repository_root: Path
    compose_file: Path
    environment_file: Path
    output_dir: Path
    passphrase_file: Path
    database: str
    build_only: bool
    recovery_crypto_generation_id_file: Path = RECOVERY_CRYPTO_GENERATION_ID_FILE
    backup_passphrase_generation_id_file: Path = BACKUP_PASSPHRASE_GENERATION_ID_FILE
    max_backup_seconds: float = 14400
    target: StandbyTarget | None = None


@dataclass(frozen=True, slots=True)
class SyncResult:
    snapshot_id: str
    snapshot_dir: Path
    transferred: bool


class BackupCapacityExceeded(RuntimeError):
    """目标文件系统无法在 70% 水位内容纳保守估算快照。"""

    def __init__(self) -> None:
        super().__init__("backup capacity gate failed")


class BackupCleanupFailure(RuntimeError):
    """失败快照未能从本地 incoming 区确认清除。"""

    def __init__(self) -> None:
        super().__init__("backup staging cleanup failed")


class AmbiguousRemoteCommit(RuntimeError):
    """远端副作用可能已完成，但 SSH 成功确认丢失；必须按 Operation 对账。"""

    def __init__(self, message: str = "remote commit confirmation lost") -> None:
        super().__init__(message)


def utc_now() -> datetime:
    return datetime.now(UTC)


def _filesystem_capacity(path: Path) -> tuple[int, int]:
    """读取将承载 output root 的文件系统总量与当前已用字节。"""

    anchor = path
    while not anchor.exists():
        parent = anchor.parent
        if parent == anchor:
            raise ValueError("backup output filesystem unavailable")
        anchor = parent
    values = os.statvfs(anchor)
    block_size = values.f_frsize
    total = values.f_blocks * block_size
    free = values.f_bfree * block_size
    if block_size <= 0 or total <= 0 or free < 0 or free > total:
        raise ValueError("invalid backup filesystem capacity")
    return total, total - free


def _read_environment_file(path: Path) -> tuple[dict[str, str], bytes]:
    """以单次、禁止跟随符号链接的读取固定生产 env 代际。"""

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        raise ValueError("environment file must be a regular non-symlink file") from error
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("environment file must be a regular non-symlink file")
        if stat.S_IMODE(metadata.st_mode) != 0o600:
            raise ValueError("environment file permissions must be 0600")
        with os.fdopen(fd, "rb", closefd=False) as source:
            content = source.read()
    finally:
        os.close(fd)

    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("environment file must be valid UTF-8") from error
    values: dict[str, str] = {}
    for line_number, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"invalid environment line: {line_number}")
        key, value = (part.strip() for part in line.split("=", 1))
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise ValueError(f"invalid environment key: {key}")
        if SECRET_KEY_PATTERN.search(key) and (
            not key.endswith("_FILE") or not value.startswith("/run/secrets/")
        ):
            raise ValueError(f"secret-like environment value forbidden: {key}")
        values[key] = value
    for key, expected in PRODUCTION_FLAGS.items():
        if values.get(key) != expected:
            raise ValueError(f"production environment requires {key}={expected}")
    return values, content


def validate_environment_file(path: Path) -> dict[str, str]:
    """确认生产 env 只有非秘密值，凭据键只能是 /run/secrets 文件路径。"""

    values, _ = _read_environment_file(path)
    return values


def _write_text_0600(path: Path, value: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        output.write(value)
        output.flush()
        os.fsync(output.fileno())
    fsync_directory(path.parent)


def _write_bytes_0600(path: Path, value: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as output:
        output.write(value)
        output.flush()
        os.fsync(output.fileno())
    fsync_directory(path.parent)


class _SyncRemoteMixin:
    """冷备节点本地输入预检、命令执行、SSH/rsync 传输与远端对账。"""

    runner: Runner
    timer: Callable[[], float]
    generation_reader: Callable[[Path], str]
    secure_production_git: bool
    last_orphans: list[str]

    @staticmethod
    def _compose(config: SyncConfig) -> list[str]:
        return [
            "docker",
            "compose",
            "--env-file",
            str(config.environment_file),
            "-f",
            str(config.compose_file),
        ]

    def _remaining(self, deadline: float) -> float:
        remaining = deadline - self.timer()
        if not math.isfinite(remaining) or remaining <= 0:
            raise DeadlineExceeded
        return remaining

    def _run_command(
        self,
        command: Sequence[str],
        config: SyncConfig,
        deadline: float,
        *,
        env: dict[str, str] | None = None,
    ) -> bytes:
        try:
            output = self.runner.run(
                list(command),
                cwd=config.repository_root,
                env=env,
                timeout=self._remaining(deadline),
            )
        except BaseException:
            self._remaining(deadline)
            raise
        self._remaining(deadline)
        return output

    @staticmethod
    def _production_git_command(
        arguments: Sequence[str], config: SyncConfig
    ) -> list[str]:
        return [
            *PRODUCTION_GIT_PREFIX,
            "-c",
            f"safe.directory={config.repository_root}",
            *arguments,
        ]

    def _run_git_command(
        self,
        arguments: Sequence[str],
        config: SyncConfig,
        deadline: float,
    ) -> bytes:
        if not self.secure_production_git:
            return self._run_command(["git", *arguments], config, deadline)
        try:
            output = self.runner.run(
                self._production_git_command(arguments, config),
                cwd=config.repository_root,
                env=dict(PRODUCTION_GIT_ENV),
                timeout=self._remaining(deadline),
                user=PRODUCTION_OPERATOR_UID,
                group=PRODUCTION_OPERATOR_GID,
                extra_groups=(),
            )
        except BaseException:
            self._remaining(deadline)
            raise
        self._remaining(deadline)
        return output

    def _pipeline_to_file(
        self,
        producer: Sequence[str],
        consumer: Sequence[str],
        output_path: Path,
        config: SyncConfig,
        deadline: float,
        *,
        env: dict[str, str] | None = None,
        user: int | None = None,
        group: int | None = None,
        extra_groups: Sequence[int] | None = None,
    ) -> None:
        try:
            self.runner.pipeline_to_file(
                list(producer),
                list(consumer),
                output_path,
                cwd=config.repository_root,
                env=env,
                timeout=self._remaining(deadline),
                user=user,
                group=group,
                extra_groups=extra_groups,
            )
        except BaseException:
            self._remaining(deadline)
            raise
        self._remaining(deadline)

    def _sha256(self, path: Path, deadline: float) -> str:
        return sha256_file(path, deadline=deadline, timer=self.timer)

    def _assert_inputs(
        self, config: SyncConfig
    ) -> tuple[Path, StandbyTarget | None, bytes, str, str]:
        root = config.repository_root.resolve(strict=True)
        if not config.compose_file.is_file():
            raise ValueError("compose file unavailable")
        _, environment_bytes = _read_environment_file(config.environment_file)
        passphrase = validate_passphrase_file(config.passphrase_file, root)
        recovery_crypto_generation_id, backup_passphrase_generation_id = (
            self._read_generation_ids(config)
        )
        if DATABASE_PATTERN.fullmatch(config.database) is None:
            raise ValueError("invalid source database name")
        if config.build_only:
            if config.target is not None:
                raise ValueError("build-only mode must not define a standby target")
            return (
                passphrase,
                None,
                environment_bytes,
                recovery_crypto_generation_id,
                backup_passphrase_generation_id,
            )
        if config.target is None:
            raise ValueError("standby target is required")
        return (
            passphrase,
            config.target.validated(),
            environment_bytes,
            recovery_crypto_generation_id,
            backup_passphrase_generation_id,
        )

    def _read_generation_ids(self, config: SyncConfig) -> tuple[str, str]:
        if (
            config.recovery_crypto_generation_id_file
            != RECOVERY_CRYPTO_GENERATION_ID_FILE
            or config.backup_passphrase_generation_id_file
            != BACKUP_PASSPHRASE_GENERATION_ID_FILE
        ):
            raise ValueError("generation id file paths are fixed")
        recovery_crypto_generation_id = validate_generation_id(
            self.generation_reader(config.recovery_crypto_generation_id_file)
        )
        backup_passphrase_generation_id = validate_generation_id(
            self.generation_reader(config.backup_passphrase_generation_id_file)
        )
        return (
            recovery_crypto_generation_id,
            backup_passphrase_generation_id,
        )

    @staticmethod
    def _snapshot_id(moment: datetime, commit: str) -> str:
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError("snapshot clock must be timezone-aware")
        return f"{moment.astimezone(UTC):%Y%m%dT%H%M%SZ}_{commit[:12]}"

    def _same_snapshot_digest(self, left: Path, right: Path) -> bool:
        left_sum = left / "SHA256SUMS"
        right_sum = right / "SHA256SUMS"
        return (
            left_sum.is_file()
            and right_sum.is_file()
            and left_sum.read_bytes() == right_sum.read_bytes()
        )

    def _ssh(self, target: StandbyTarget) -> list[str]:
        return ["ssh", "-p", str(target.port), f"{target.user}@{target.host}"]

    def _remote_env(self) -> dict[str, str]:
        """去掉可覆盖 rsync/ssh 传输通道的环境变量，只使用已校验 Target。"""

        return {
            key: value
            for key, value in os.environ.items()
            if key not in REMOTE_ENV_BLOCKLIST
        }

    def _rsync_remote_shell(self, target: StandbyTarget) -> str:
        return f"ssh -p {target.port}"

    def _operation_dir(self, config: SyncConfig) -> Path:
        path = config.output_dir / "operations"
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        return path

    def _write_local_operation(
        self,
        config: SyncConfig,
        *,
        operation_id: str,
        snapshot_id: str,
        phase: str,
        ownership: str | None = None,
    ) -> None:
        if phase not in OPERATION_PHASES:
            raise ValueError("invalid remote operation phase")
        payload = {
            "schema_version": 1,
            "operation_id": operation_id,
            "snapshot_id": snapshot_id,
            "phase": phase,
        }
        if ownership is not None:
            payload["ownership"] = ownership
        path = self._operation_dir(config) / f"{operation_id}.json"
        atomic_write_json(path, payload)
        fsync_directory(self._operation_dir(config))

    def _parse_operation_file(self, path: Path) -> dict[str, str] | None:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return None
        if not isinstance(value, dict):
            return None
        return {
            "operation_id": str(value.get("operation_id", "")),
            "snapshot_id": str(value.get("snapshot_id", "")),
            "phase": str(value.get("phase", "")),
            "ownership": str(value.get("ownership", "")),
        }

    def _load_latest_operation(
        self, config: SyncConfig, *, include_committed: bool
    ) -> dict[str, str] | None:
        directory = self._operation_dir(config)
        newest: dict[str, str] | None = None
        newest_mtime = -1.0
        for path in directory.glob("*.json"):
            parsed = self._parse_operation_file(path)
            if parsed is None:
                continue
            if not include_committed and parsed["phase"] == "current_committed":
                continue
            mtime = path.stat().st_mtime
            if mtime >= newest_mtime:
                newest = parsed
                newest_mtime = mtime
        if newest is None or not newest["operation_id"] or not newest["snapshot_id"]:
            return None
        return newest

    def _load_incomplete_operation(self, config: SyncConfig) -> dict[str, str] | None:
        return self._load_latest_operation(config, include_committed=False)

    def _probe_remote_operation(
        self,
        snapshot_id: str,
        operation_id: str,
        target: StandbyTarget,
        config: SyncConfig,
        deadline: float,
    ) -> dict[str, str]:
        destination = f"{target.root}/snapshots/{snapshot_id}"
        remote = (
            "set -eu; "
            f"cd {shlex.quote(target.root)}; "
            "echo probe-operation; "
            f"if [ -d {shlex.quote(destination)} ]; then "
            f"if [ -f {shlex.quote(destination + '/operation.json')} ]; then "
            f"cat {shlex.quote(destination + '/operation.json')}; "
            "else echo '{\"phase\":\"snapshot_published\",\"ownership\":\"unknown\"}'; fi; "
            "else echo '{\"phase\":\"missing\"}'; fi; "
            "if [ -L current ]; then echo CURRENT=$(readlink -n current); fi"
        )
        output = self._run_remote(self._ssh(target) + [remote], config, deadline)
        text = output.decode("utf-8", errors="replace")
        phase = "missing"
        ownership = ""
        current = ""
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("CURRENT="):
                current = stripped.split("=", 1)[1]
                continue
            if stripped.startswith("{") and stripped.endswith("}"):
                try:
                    payload = json.loads(stripped)
                except ValueError:
                    continue
                if isinstance(payload, dict):
                    phase = str(payload.get("phase", phase))
                    ownership = str(payload.get("ownership", ownership))
                    if str(payload.get("operation_id", "")) not in {"", operation_id}:
                        ownership = "foreign"
        return {"phase": phase, "ownership": ownership, "current": current}

    def _reconcile_remote(
        self,
        target: StandbyTarget,
        config: SyncConfig,
        deadline: float,
    ) -> None:
        inventory = (
            "set -eu; "
            f"cd {shlex.quote(target.root)}; "
            "echo reconcile-inventory; "
            "if [ -d snapshots ]; then "
            "for d in snapshots/*; do "
            '[ -e "$d" ] || continue; '
            'name=$(basename "$d"); '
            'echo "$name"; '
            'if [ ! -f "$d/operation.json" ]; then echo ORPHAN=$name; fi; '
            "done; fi; "
            "if [ -L current ]; then echo CURRENT=$(readlink -n current); fi"
        )
        output = self._run_remote(self._ssh(target) + [inventory], config, deadline)
        names: list[str] = []
        orphans: list[str] = []
        current = ""
        for raw in output.decode("utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line == "reconcile-inventory":
                continue
            if line.startswith("CURRENT="):
                current = line.split("=", 1)[1]
                continue
            if line.startswith("ORPHAN="):
                orphans.append(line.split("=", 1)[1])
                continue
            names.append(line)
        self.last_orphans = orphans
        latest = self._load_latest_operation(config, include_committed=True)
        if latest is not None and latest["phase"] not in OPERATION_PHASES:
            raise RuntimeError("remote operation phase missing")
        if (
            latest is not None
            and latest["phase"] in {"verified", "snapshot_published", "current_committed"}
            and latest["snapshot_id"] not in names
        ):
            raise RuntimeError("remote operation has no snapshot")
        if (
            latest is not None
            and latest["phase"] == "current_committed"
            and current
            and current != f"snapshots/{latest['snapshot_id']}"
        ):
            raise RuntimeError("remote current drifted from committed operation")

    def _run_remote(
        self,
        command: Sequence[str],
        config: SyncConfig,
        deadline: float,
    ) -> bytes:
        return self._run_command(command, config, deadline, env=self._remote_env())

    def _precheck_remote_capacity(
        self,
        target: StandbyTarget,
        config: SyncConfig,
        deadline: float,
        estimated_bytes: int,
    ) -> None:
        output = self._run_remote(
            self._ssh(target)
            + [f"set -eu; df -Pk {shlex.quote(target.root)} | tail -n 1"],
            config,
            deadline,
        ).decode("utf-8", errors="replace").split()
        if len(output) < 4 or not output[3].isdecimal():
            raise ValueError("remote backup capacity unavailable")
        available = int(output[3]) * 1024
        if available < estimated_bytes:
            raise BackupCapacityExceeded

    def _stage_remote(
        self,
        snapshot_dir: Path,
        snapshot_id: str,
        target: StandbyTarget,
        config: SyncConfig,
        deadline: float,
        estimated_bytes: int,
    ) -> Literal["created", "reused_existing"]:
        endpoint = f"{target.user}@{target.host}"
        incoming_root = f"{target.root}/.incoming"
        incoming = f"{incoming_root}/{snapshot_id}"
        destination = f"{target.root}/snapshots/{snapshot_id}"
        self._run_remote(
            self._ssh(target)
            + [
                "set -eu; "
                f"mkdir -p {shlex.quote(incoming_root)} "
                f"{shlex.quote(target.root + '/snapshots')}; "
                f"find {shlex.quote(incoming_root)} -mindepth 1 -maxdepth 1 "
                f"-mmin +{REMOTE_INCOMING_TTL_MINUTES} -exec rm -rf {{}} +"
            ],
            config,
            deadline,
        )
        self._precheck_remote_capacity(target, config, deadline, estimated_bytes)
        self._run_remote(
            [
                "rsync",
                "-a",
                "-e",
                self._rsync_remote_shell(target),
                "--chmod=Du=rwx,Dgo=,Fu=rw,Fgo=",
                "--",
                f"{snapshot_dir}/",
                f"{endpoint}:{incoming}/",
            ],
            config,
            deadline,
        )
        remote = (
            "set -eu; "
            f"cd {shlex.quote(incoming)}; "
            "shasum -a 256 -c SHA256SUMS; "
            f"if [ -e {shlex.quote(destination)} ]; then "
            f"cmp -s SHA256SUMS {shlex.quote(destination + '/SHA256SUMS')} "
            "|| { echo snapshot-digest-mismatch >&2; exit 1; }; "
            f"rm -rf {shlex.quote(incoming)}; "
            "echo reused_existing; "
            "else "
            f"mv {shlex.quote(incoming)} {shlex.quote(destination)}; "
            "echo created; "
            "fi; "
            f"sync {shlex.quote(target.root + '/snapshots')}"
        )
        output = self._run_remote(self._ssh(target) + [remote], config, deadline)
        ownership = output.decode("utf-8", errors="replace").strip().splitlines()[-1]
        if ownership not in {"created", "reused_existing"}:
            raise RuntimeError("remote snapshot ownership unavailable")
        return ownership  # type: ignore[return-value]

    def _commit_remote_current(
        self,
        snapshot_id: str,
        target: StandbyTarget,
        config: SyncConfig,
        deadline: float,
    ) -> None:
        destination = f"{target.root}/snapshots/{snapshot_id}"
        remote = (
            "set -eu; "
            f"test -d {shlex.quote(destination)}; "
            f"cd {shlex.quote(target.root)}; "
            f"ln -sfn {shlex.quote('snapshots/' + snapshot_id)} current.next; "
            "mv -f current.next current; "
            "sync"
        )
        self._run_remote(self._ssh(target) + [remote], config, deadline)

    def _cleanup_remote_incoming(
        self,
        snapshot_id: str,
        target: StandbyTarget,
        config: SyncConfig,
        deadline: float,
    ) -> None:
        incoming = f"{target.root}/.incoming/{snapshot_id}"
        self._run_remote(
            self._ssh(target) + [f"set -eu; rm -rf {shlex.quote(incoming)}"],
            config,
            deadline,
        )

    def _rollback_uncommitted_remote_snapshot(
        self,
        snapshot_id: str,
        target: StandbyTarget,
        config: SyncConfig,
        deadline: float,
    ) -> None:
        destination = f"{target.root}/snapshots/{snapshot_id}"
        incoming = f"{target.root}/.incoming/{snapshot_id}"
        remote = (
            "set -eu; "
            f"cd {shlex.quote(target.root)}; "
            "cur=; "
            "if [ -L current ]; then cur=$(readlink current); fi; "
            f'if [ "$cur" != {shlex.quote("snapshots/" + snapshot_id)} ]; then '
            f"rm -rf {shlex.quote(destination)}; "
            "fi; "
            f"rm -rf {shlex.quote(incoming)}"
        )
        self._run_remote(self._ssh(target) + [remote], config, deadline)
