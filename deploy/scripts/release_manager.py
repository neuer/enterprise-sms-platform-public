#!/usr/bin/env python3
"""四镜像统一发布状态机。"""

from __future__ import annotations

import argparse
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal

import release_manager_bundle as _bundle
import release_manager_contracts as _contracts
import release_manager_recovery as _recovery
from development_api_port import enabled as development_api_port_enabled
from release_manager_activation import _ReleaseActivationMixin
from release_manager_bundle import _ReleaseBundleValidationMixin
from release_manager_contracts import (
    _BASE_COMPOSE_FILE,
    _GIT_SAFE_CONFIG,
    _MAX_JSON_BYTES,
    _PRODUCTION_ENVIRONMENT_FILE,
    _PRODUCTION_ENVIRONMENT_GID,
    _PRODUCTION_ENVIRONMENT_UID,
    _PRODUCTION_OPERATOR_GID,
    _PRODUCTION_OPERATOR_UID,
    _PRODUCTION_REDIS_HA_MODES,
    _PRODUCTION_RELEASE_ROOT,
    _PRODUCTION_RESTART_COMPOSE_FILE,
    _PRODUCTION_STORAGE_COMPOSE_FILE,
    _REDIS_HA_MODE_KEY,
    _REDIS_TLS_COMPOSE_FILE,
    _SMOKE_PARENT_RE,
    ROOT,
    CommandRunner,
    ReconciliationDecision,
    ReleaseManagerError,
    ReleaseStep,
    ReleaseStepKind,
    RuntimeObservation,
    SubprocessRunner,
    _is_normalized_absolute_root,
    _read_safe_bytes,
    _release_root_error,
    _ReleaseInterrupted,
    activation_commands,
    build_activation_plan,
)
from release_manager_recovery import (
    _ReleaseRecoveryMixin,
    _serialize_recovery_cli_result,
)
from release_manifest import (
    ReleaseManifest,
    ReleaseManifestError,
    load_manifest,
)
from release_store import (
    ReleaseState,
    ReleaseStore,
    ReleaseStoreError,
)

__all__ = [
    "CommandRunner",
    "ROOT",
    "ReconciliationDecision",
    "ReleaseManager",
    "ReleaseManagerError",
    "ReleaseState",
    "ReleaseStep",
    "ReleaseStepKind",
    "ReleaseStore",
    "ReleaseStoreError",
    "RuntimeObservation",
    "SubprocessRunner",
    "activation_commands",
    "build_activation_plan",
    "load_manifest",
    "main",
    "reconcile_release",
]

# 保留既有模块级内部符号与信任根锚点，兼容外部脚本及测试 monkeypatch。
_ActivationStepError = _contracts._ActivationStepError
_FinalRuntimeError = _contracts._FinalRuntimeError
_OFFLINE_IMAGE_INSPECT_FORMAT = _contracts._OFFLINE_IMAGE_INSPECT_FORMAT
_OFFLINE_SIGNING_KEY_ID = _contracts._OFFLINE_SIGNING_KEY_ID
_OFFLINE_SIGNING_PUBLIC_KEY = _contracts._OFFLINE_SIGNING_PUBLIC_KEY
_OFFLINE_SIGNING_TRUST_GID = _contracts._OFFLINE_SIGNING_TRUST_GID
_OFFLINE_SIGNING_TRUST_MODE = _contracts._OFFLINE_SIGNING_TRUST_MODE
_OFFLINE_SIGNING_TRUST_UID = _contracts._OFFLINE_SIGNING_TRUST_UID
_OPENSSL = _contracts._OPENSSL
_PRODUCTION_STORAGE_BIND_PATHS = _contracts._PRODUCTION_STORAGE_BIND_PATHS
_copy_atomic = _bundle._copy_atomic
_expected_bundle_names = _bundle._expected_bundle_names
_public_recovery_topology = _recovery._public_recovery_topology
_read_offline_trust_bytes = _bundle._read_offline_trust_bytes
_validate_staging_bundle = _bundle._validate_staging_bundle

_CONTAINER_HEALTH_FORMAT = (
    '{{if (index .State "Health")}}'
    '{{(index .State "Health").Status}}'
    "{{else}}{{.State.Status}}{{end}}"
)


def _validate_production_environment_file(
    path: Path,
    *,
    expected_uid: int,
    expected_gid: int,
) -> Path:
    """验证生产环境文件及其不可由 operator 替换的父目录。"""

    try:
        parent_info = path.parent.lstat()
        file_info = path.lstat()
    except OSError as exc:
        raise ReleaseManagerError("production environment file is invalid") from exc
    if (
        not _is_normalized_absolute_root(path)
        or stat.S_ISLNK(parent_info.st_mode)
        or not stat.S_ISDIR(parent_info.st_mode)
        or parent_info.st_uid != expected_uid
        or stat.S_IMODE(parent_info.st_mode) & 0o022
        or stat.S_ISLNK(file_info.st_mode)
        or not stat.S_ISREG(file_info.st_mode)
        or file_info.st_uid != expected_uid
        or file_info.st_gid != expected_gid
        or stat.S_IMODE(file_info.st_mode) != 0o600
    ):
        raise ReleaseManagerError("production environment file is invalid")
    return path


def _validate_cli_release_root(
    release_root: Path,
    *,
    mode: Literal["development", "production"],
    platform_root: Path,
) -> Path:
    """在 CLI 副作用前验证固定生产根或严格 development smoke 根。"""

    raw = str(release_root)
    if (
        not release_root.is_absolute()
        or ".." in release_root.parts
        or any(ord(character) < 32 or ord(character) == 127 for character in raw)
    ):
        raise _release_root_error()
    if mode == "production":
        if release_root != _PRODUCTION_RELEASE_ROOT:
            raise _release_root_error()
        return _PRODUCTION_RELEASE_ROOT
    if release_root == _PRODUCTION_RELEASE_ROOT:
        return _PRODUCTION_RELEASE_ROOT

    temporary_root = Path(tempfile.gettempdir())
    parent = release_root.parent
    if (
        release_root.name != "releases"
        or parent.parent != temporary_root
        or _SMOKE_PARENT_RE.fullmatch(parent.name) is None
    ):
        raise _release_root_error()
    try:
        parent_info = parent.lstat()
        temporary_resolved = temporary_root.resolve(strict=True)
        parent_resolved = parent.resolve(strict=True)
    except (FileNotFoundError, OSError) as exc:
        raise _release_root_error() from exc
    if (
        stat.S_ISLNK(parent_info.st_mode)
        or not stat.S_ISDIR(parent_info.st_mode)
        or parent_info.st_uid != os.geteuid()
        or stat.S_IMODE(parent_info.st_mode) != 0o700
        or parent_resolved.parent != temporary_resolved
    ):
        raise _release_root_error()

    for ancestor in (parent, *parent.parents):
        try:
            (ancestor / ".git").lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _release_root_error() from exc
        raise _release_root_error()
    try:
        platform_resolved = platform_root.resolve(strict=True)
    except (FileNotFoundError, OSError) as exc:
        raise _release_root_error() from exc
    if parent_resolved == platform_resolved or platform_resolved in parent_resolved.parents:
        raise _release_root_error()

    try:
        root_info = release_root.lstat()
    except FileNotFoundError:
        return release_root
    except OSError as exc:
        raise _release_root_error() from exc
    if (
        stat.S_ISLNK(root_info.st_mode)
        or not stat.S_ISDIR(root_info.st_mode)
        or root_info.st_uid != os.geteuid()
        or stat.S_IMODE(root_info.st_mode) != 0o700
    ):
        raise _release_root_error()
    try:
        if release_root.resolve(strict=True).parent != parent_resolved:
            raise _release_root_error()
    except OSError as exc:
        raise _release_root_error() from exc
    return release_root


def reconcile_release(
    stored_state: Mapping[str, object],
    observed: RuntimeObservation,
) -> ReconciliationDecision:
    """对所有持久化/运行态组合给出唯一失败关闭决策。"""

    state = stored_state.get("state")
    if state in {ReleaseState.SUCCEEDED.value, ReleaseState.ROLLED_BACK.value}:
        return ReconciliationDecision.FINALIZE
    if state in {
        ReleaseState.FAILED.value,
        ReleaseState.RECOVERY_REQUIRED.value,
    }:
        return ReconciliationDecision.RECOVERY_REQUIRED
    if state not in {
        ReleaseState.STAGED.value,
        ReleaseState.PREPARED.value,
        ReleaseState.ACTIVATING.value,
        ReleaseState.ROLLING_BACK.value,
    }:
        return ReconciliationDecision.RECOVERY_REQUIRED
    if (
        observed.env_state not in {"original", "target"}
        or observed.service_state not in {"original", "target", "prefix"}
        or observed.migration_state not in {"original", "target"}
        or not observed.healthy
    ):
        return ReconciliationDecision.RECOVERY_REQUIRED
    if state == ReleaseState.ROLLING_BACK.value:
        return ReconciliationDecision.ROLLBACK
    migration_is_original = observed.migration_state == "original" or (
        not observed.migration_required and observed.migration_state == "target"
    )
    if (
        observed.migration_required
        and observed.migration_state == "original"
        and observed.service_state == "target"
    ):
        return ReconciliationDecision.RECOVERY_REQUIRED
    if state in {ReleaseState.STAGED.value, ReleaseState.PREPARED.value}:
        if observed.env_state == "target" and observed.service_state == "target":
            return ReconciliationDecision.FINALIZE
        if (
            observed.env_state == "original"
            and observed.service_state == "original"
            and migration_is_original
        ):
            return ReconciliationDecision.RESUME
        return ReconciliationDecision.RECOVERY_REQUIRED
    if (
        state == ReleaseState.ACTIVATING.value
        and observed.env_state == "original"
        and observed.service_state == "original"
        and migration_is_original
    ):
        return ReconciliationDecision.RESUME
    if observed.env_state == "original" and observed.service_state != "original":
        return ReconciliationDecision.ROLLBACK
    if observed.env_state == "target":
        if observed.service_state == "target":
            return ReconciliationDecision.FINALIZE
        if observed.service_state in {"original", "prefix"}:
            return ReconciliationDecision.RESUME
    return ReconciliationDecision.RECOVERY_REQUIRED


class ReleaseManager(
    _ReleaseBundleValidationMixin,
    _ReleaseRecoveryMixin,
    _ReleaseActivationMixin,
):
    """在现有 lifecycle 控制面后持久化并验证单次发布。"""

    _CONTAINER_HEALTH_FORMAT = _CONTAINER_HEALTH_FORMAT

    def __init__(
        self,
        *,
        platform_root: Path | None = None,
        control_root: Path | None = None,
        root: Path | None = None,
        environment_file: Path | None = None,
        release_root: Path,
        mode: Literal["development", "production"],
        runner: CommandRunner | None = None,
        expected_staging_uid: int | None = None,
    ) -> None:
        if root is not None:
            if mode != "development" or platform_root is not None or control_root is not None:
                raise ReleaseManagerError("legacy root is only valid for development")
            platform_root = root
            control_root = root
        elif platform_root is None or control_root is None:
            raise ReleaseManagerError("platform and control roots are required")
        if mode == "production":
            if not _is_normalized_absolute_root(platform_root) or not _is_normalized_absolute_root(
                control_root
            ):
                raise ReleaseManagerError("production roots are invalid")
            if platform_root == control_root:
                raise ReleaseManagerError("production platform and control roots must be distinct")
        self.platform_root = platform_root.absolute()
        self.control_root = control_root.absolute()
        self.root = self.platform_root
        if mode == "production":
            if environment_file is None:
                raise ReleaseManagerError("production environment file is required")
            if environment_file != _PRODUCTION_ENVIRONMENT_FILE:
                raise ReleaseManagerError("production environment file is invalid")
            self.environment_file = _validate_production_environment_file(
                environment_file,
                expected_uid=_PRODUCTION_ENVIRONMENT_UID,
                expected_gid=_PRODUCTION_ENVIRONMENT_GID,
            ).absolute()
        else:
            expected_development_file = self.platform_root / ".env"
            if (
                environment_file is not None
                and environment_file.absolute() != expected_development_file
            ):
                raise ReleaseManagerError("development environment file is invalid")
            self.environment_file = expected_development_file
        self.release_root = release_root.absolute()
        self.mode = mode
        self.runner = runner or SubprocessRunner()
        self.expected_staging_uid = expected_staging_uid
        self._active_store: ReleaseStore | None = None
        self._stop_signal: int | None = None
        self._compose_argv: tuple[str, ...] | None = None
        self._production_redis_mode: str | None = None
        self._bootstrap_execution_release_id: str | None = None

    def _environment_path(self) -> Path:
        """返回当前环境权威路径，并在生产每次使用前重验元数据。"""

        if self.mode == "production":
            return _validate_production_environment_file(
                self.environment_file,
                expected_uid=_PRODUCTION_ENVIRONMENT_UID,
                expected_gid=_PRODUCTION_ENVIRONMENT_GID,
            )
        return self.environment_file

    def _read_environment_bytes(self) -> bytes:
        """有界、no-follow 读取当前环境权威文件。"""

        path = self._environment_path()
        try:
            return _read_safe_bytes(
                path,
                expected_uid=(
                    _PRODUCTION_ENVIRONMENT_UID if self.mode == "production" else os.geteuid()
                ),
                expected_mode=0o600 if self.mode == "production" else None,
                maximum=_MAX_JSON_BYTES,
            )
        except ReleaseManagerError as exc:
            raise ReleaseManagerError("root env is unavailable") from exc

    def _snapshot_environment(self, store: ReleaseStore) -> None:
        """验证后保存环境原件；生产父目录边界消除 operator rename 竞态。"""

        path = self._environment_path()
        self._read_environment_bytes()
        store.snapshot_env(path)
        self._environment_path()

    def _replace_environment(self, content: bytes) -> None:
        """原子替换环境权威文件，并在生产强制恢复 root:root 0600 合同。"""

        path = self._environment_path()
        if self.mode == "production":
            mode = 0o600
        else:
            try:
                mode = stat.S_IMODE(path.stat(follow_symlinks=False).st_mode)
            except OSError as exc:
                raise ReleaseManagerError("root env is unavailable") from exc
        ReleaseStore._atomic_write(
            path,
            content,
            mode=mode,
            private_parent=False,
        )
        self._environment_path()

    def _restore_environment(self, store: ReleaseStore) -> None:
        """恢复保存的环境原件，并重验生产权威元数据。"""

        path = self._environment_path()
        store.restore_env(path)
        self._environment_path()

    def request_stop(self, signum: int, _frame: object | None) -> None:
        """信号处理器只记录停止请求；持久化发生在安全步骤边界。"""

        if signum not in {signal.SIGTERM, signal.SIGINT, signal.SIGHUP}:
            raise ReleaseManagerError("unsupported release stop signal")
        self._stop_signal = signum

    def _ensure_not_stopped(
        self,
        store: ReleaseStore,
        state: ReleaseState,
        *,
        next_step: str,
    ) -> None:
        if self._stop_signal is None:
            return
        store.checkpoint(
            state,
            interrupted_signal=signal.Signals(self._stop_signal).name,
            next_step=next_step,
        )
        raise _ReleaseInterrupted("release execution interrupted")

    def _staging_uid(self) -> int:
        if self.expected_staging_uid is not None:
            return self.expected_staging_uid
        sudo_uid = os.environ.get("SUDO_UID")
        if sudo_uid is not None:
            if not sudo_uid.isdecimal():
                raise ReleaseManagerError("staging SUDO_UID is invalid")
            return int(sudo_uid)
        if self.mode == "production" and os.geteuid() == 0:
            raise ReleaseManagerError("production staging owner is unavailable")
        return os.geteuid()

    def _compose(self) -> list[str]:
        environment_file = self._environment_path()
        if self._compose_argv is not None and self.mode != "development":
            return list(self._compose_argv)
        command = [
            "docker",
            "compose",
            "--env-file",
            str(environment_file),
            "-f",
            str(self.control_root / "deploy" / _BASE_COMPOSE_FILE),
        ]
        if self.mode == "development":
            try:
                publish_api = development_api_port_enabled(
                    environment_file, mode=self.mode, environ=os.environ
                )
            except (OSError, UnicodeError, ValueError) as error:
                raise ReleaseManagerError("development API port configuration rejected") from error
            if publish_api:
                command.extend([
                    "-f", str(self.control_root / "deploy/docker-compose.development-api.yml")
                ])
            self._compose_argv = tuple(command)
            return list(self._compose_argv)
        command.extend(
            [
                "-f",
                str(self.control_root / "deploy" / _PRODUCTION_STORAGE_COMPOSE_FILE),
                "-f",
                str(self.control_root / "deploy" / _PRODUCTION_RESTART_COMPOSE_FILE),
            ]
        )
        self._production_redis_mode = self._production_redis_ha_mode()
        if self._production_redis_mode == "isolated-standalone":
            command.extend(
                [
                    "-f",
                    str(self.control_root / "deploy" / _REDIS_TLS_COMPOSE_FILE),
                ]
            )
        self._compose_argv = tuple(command)
        return list(self._compose_argv)

    def _production_redis_ha_mode(self) -> str:
        try:
            lines = self._read_environment_bytes().decode("utf-8").splitlines()
        except (ReleaseManagerError, UnicodeError) as exc:
            raise ReleaseManagerError("root env is unavailable") from exc
        values: list[str] = []
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() != _REDIS_HA_MODE_KEY:
                continue
            if key != _REDIS_HA_MODE_KEY or value != value.strip() or not value:
                raise ReleaseManagerError("root env REDIS_HA_MODE is invalid")
            values.append(value)
        if len(values) != 1 or values[0] not in _PRODUCTION_REDIS_HA_MODES:
            raise ReleaseManagerError("root env REDIS_HA_MODE is invalid")
        return values[0]

    def _git_argv(self, *arguments: str) -> list[str]:
        """构造不触发 checkout 本地 fsmonitor 或 hooks 的固定 Git argv。"""

        command = ["git", "--no-optional-locks", "--no-replace-objects"]
        for key, value in _GIT_SAFE_CONFIG:
            command.extend(("-c", f"{key}={value}"))
        command.extend(
            (
                "-c",
                f"safe.directory={self.root}",
                "-C",
                str(self.root),
                *arguments,
            )
        )
        return command

    @staticmethod
    def _git_environment() -> dict[str, str]:
        """隔离 root/operator 的 Git 用户与系统配置。"""

        return {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
            "HOME": "/nonexistent",
            "LC_ALL": "C",
            "PATH": "/usr/bin:/bin",
        }

    def _run(
        self,
        argv: Sequence[str],
        context: str,
        *,
        git: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        if self._active_store is not None:
            self._active_store.record_intent(
                "external_command",
                {"check": context},
            )
        if git:
            if self.mode == "production" and os.geteuid() == 0:
                result = self.runner.run(
                    argv,
                    cwd=self.root,
                    env=self._git_environment(),
                    user=_PRODUCTION_OPERATOR_UID,
                    group=_PRODUCTION_OPERATOR_GID,
                    extra_groups=(),
                )
            else:
                result = self.runner.run(
                    argv,
                    cwd=self.root,
                    env=self._git_environment(),
                )
        else:
            result = self.runner.run(argv, cwd=self.root)
        if result.returncode != 0:
            raise ReleaseManagerError(f"{context} failed")
        if self._active_store is not None:
            self._active_store.record_observation(
                "external_command",
                {"check": context, "passed": True},
            )
        return result

    @staticmethod
    def _line(result: subprocess.CompletedProcess[str], context: str) -> str:
        value = result.stdout
        if value.endswith("\n"):
            value = value[:-1]
        if not value or "\n" in value or "\r" in value:
            raise ReleaseManagerError(f"{context} returned invalid output")
        return value

    def _stored_manifest(self, store: ReleaseStore) -> ReleaseManifest:
        try:
            return load_manifest(store.release_dir / "manifest.json")
        except ReleaseManifestError as exc:
            raise ReleaseManagerError("stored release manifest is invalid") from exc

    def _validate_smoke_release_root(self) -> Path:
        return _validate_cli_release_root(
            self.release_root,
            mode="development",
            platform_root=self.root,
        )

    @staticmethod
    def _reconcile_runtime(
        stored_state: Mapping[str, object],
        observed: RuntimeObservation,
    ) -> ReconciliationDecision:
        return reconcile_release(stored_state, observed)


def _resolve_cli_roots(
    *,
    root: Path | None,
    platform_root: Path | None,
    control_root: Path | None,
    mode: Literal["development", "production"],
) -> tuple[Path, Path]:
    """开发保留单根兼容；生产必须显式绑定两个不同的绝对根。"""

    if root is not None:
        if mode != "development" or platform_root is not None or control_root is not None:
            raise ReleaseManagerError("release roots are invalid")
        return root, root
    if platform_root is None or control_root is None:
        raise ReleaseManagerError("release roots are invalid")
    if mode == "production" and (
        not _is_normalized_absolute_root(platform_root)
        or not _is_normalized_absolute_root(control_root)
        or platform_root.absolute() == control_root.absolute()
    ):
        raise ReleaseManagerError("release roots are invalid")
    return platform_root, control_root


def _resolve_cli_environment_file(
    *,
    environment_file: Path | None,
    platform_root: Path,
    mode: Literal["development", "production"],
) -> Path:
    """生产固定 root-owned 权威文件；开发固定 checkout 内 .env。"""

    if mode == "production":
        if environment_file != _PRODUCTION_ENVIRONMENT_FILE:
            raise ReleaseManagerError("production environment file is invalid")
        return _PRODUCTION_ENVIRONMENT_FILE
    expected = platform_root.absolute() / ".env"
    if environment_file is not None and environment_file.absolute() != expected:
        raise ReleaseManagerError("development environment file is invalid")
    return expected


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="四镜像统一发布状态机")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--platform-root", type=Path)
    parser.add_argument("--control-root", type=Path)
    parser.add_argument("--environment-file", type=Path)
    parser.add_argument("--release-root", required=True, type=Path)
    parser.add_argument("--mode", choices=("development", "production"), required=True)
    subparsers = parser.add_subparsers(dest="action", required=True)
    prepare = subparsers.add_parser("prepare")
    prepare.add_argument("--manifest", required=True, type=Path)
    bootstrap = subparsers.add_parser("bootstrap")
    bootstrap.add_argument("--manifest", required=True, type=Path)
    bootstrap.add_argument(
        "--confirm-empty-host",
        action="store_true",
        help="confirm that the fixed production Compose project and volumes are empty",
    )
    recovery_start = subparsers.add_parser("start-recovery")
    recovery_start.add_argument("--manifest", required=True, type=Path)
    recovery_start.add_argument("--snapshot-manifest", required=True, type=Path)
    recovery_start.add_argument("--snapshot-manifest-sha256", required=True)
    recovery_start.add_argument("--runtime-secrets-target", required=True)
    recovery_start.add_argument(
        "--confirm-recovered-host",
        action="store_true",
        help="confirm that this non-empty host is the fenced recovery target",
    )
    recovery_observe = subparsers.add_parser("observe-recovery")
    recovery_observe.add_argument("--manifest", required=True, type=Path)
    recovery_observe.add_argument("--snapshot-manifest", required=True, type=Path)
    recovery_observe.add_argument("--snapshot-manifest-sha256", required=True)
    recovery_observe.add_argument("--output", required=True, type=Path)
    recovery_observe.add_argument("--runtime-secrets-target", required=True)
    recovery_observe.add_argument("--confirm-recovered-host", action="store_true")
    recovery_adopt = subparsers.add_parser("adopt-recovery")
    recovery_adopt.add_argument("--manifest", required=True, type=Path)
    recovery_adopt.add_argument("--snapshot-manifest", required=True, type=Path)
    recovery_adopt.add_argument("--snapshot-manifest-sha256", required=True)
    recovery_adopt.add_argument("--restore-receipt", required=True, type=Path)
    recovery_adopt.add_argument("--restore-receipt-sha256", required=True)
    recovery_adopt.add_argument("--gap-fence-evidence", required=True, type=Path)
    recovery_adopt.add_argument("--gap-fence-sha256", required=True)
    recovery_adopt.add_argument("--runtime-secrets-target", required=True)
    recovery_adopt.add_argument(
        "--confirm-recovered-host",
        action="store_true",
        help="confirm that this non-empty host was restored and fenced under an approved change",
    )
    recovery_resume = subparsers.add_parser("resume-recovery")
    recovery_resume.add_argument(
        "--stage",
        choices=("api", "callback", "workers", "outbox", "beat", "web"),
        required=True,
    )
    recovery_resume.add_argument("--runtime-secrets-target", required=True)
    recovery_resume.add_argument(
        "--confirm-recovered-host",
        action="store_true",
    )
    forward = subparsers.add_parser("prepare-forward-rollback")
    forward.add_argument("--source-release-id", required=True)
    forward.add_argument("--manifest", required=True, type=Path)
    subparsers.add_parser("start-gate")
    for action in ("activate", "status", "resume", "rollback"):
        command = subparsers.add_parser(action)
        command.add_argument("--release-id", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    arguments = parser.parse_args(argv)
    try:
        platform_root, control_root = _resolve_cli_roots(
            root=arguments.root,
            platform_root=arguments.platform_root,
            control_root=arguments.control_root,
            mode=arguments.mode,
        )
        environment_file = _resolve_cli_environment_file(
            environment_file=arguments.environment_file,
            platform_root=platform_root,
            mode=arguments.mode,
        )
        release_root = _validate_cli_release_root(
            arguments.release_root,
            mode=arguments.mode,
            platform_root=platform_root,
        )
    except ReleaseManagerError as exc:
        print(f"sms-compose: {exc}", file=sys.stderr)
        return 1
    manager = ReleaseManager(
        platform_root=platform_root,
        control_root=control_root,
        environment_file=environment_file,
        release_root=release_root,
        mode=arguments.mode,
    )
    managed_signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    previous_handlers = {signum: signal.getsignal(signum) for signum in managed_signals}
    try:
        for signum in managed_signals:
            signal.signal(signum, manager.request_stop)
        if arguments.action == "start-gate":
            manager.assert_production_start_allowed()
        elif arguments.action == "prepare":
            manager.prepare(arguments.manifest)
        elif arguments.action == "bootstrap":
            print(
                json.dumps(
                    manager.bootstrap(
                        arguments.manifest,
                        confirmed_empty_host=arguments.confirm_empty_host,
                    ),
                    sort_keys=True,
                )
            )
        elif arguments.action == "start-recovery":
            result = manager.start_recovery(
                arguments.manifest,
                snapshot_manifest_path=arguments.snapshot_manifest,
                snapshot_manifest_sha256=arguments.snapshot_manifest_sha256,
                runtime_secrets_target=arguments.runtime_secrets_target,
                confirmed_recovered_host=arguments.confirm_recovered_host,
            )
            print(_serialize_recovery_cli_result(arguments.action, result))
        elif arguments.action == "observe-recovery":
            result = manager.observe_recovery(
                arguments.manifest,
                snapshot_manifest_path=arguments.snapshot_manifest,
                snapshot_manifest_sha256=arguments.snapshot_manifest_sha256,
                output_path=arguments.output,
                runtime_secrets_target=arguments.runtime_secrets_target,
                confirmed_recovered_host=arguments.confirm_recovered_host,
            )
            print(_serialize_recovery_cli_result(arguments.action, result))
        elif arguments.action == "adopt-recovery":
            result = manager.adopt_recovery(
                arguments.manifest,
                snapshot_manifest_path=arguments.snapshot_manifest,
                snapshot_manifest_sha256=arguments.snapshot_manifest_sha256,
                restore_receipt_path=arguments.restore_receipt,
                restore_receipt_sha256=arguments.restore_receipt_sha256,
                gap_fence_path=arguments.gap_fence_evidence,
                gap_fence_sha256=arguments.gap_fence_sha256,
                runtime_secrets_target=arguments.runtime_secrets_target,
                confirmed_recovered_host=arguments.confirm_recovered_host,
            )
            print(_serialize_recovery_cli_result(arguments.action, result))
        elif arguments.action == "resume-recovery":
            result = manager.resume_recovery(
                stage=arguments.stage,
                runtime_secrets_target=arguments.runtime_secrets_target,
                confirmed_recovered_host=arguments.confirm_recovered_host,
            )
            print(
                _serialize_recovery_cli_result(
                    arguments.action,
                    result,
                )
            )
        elif arguments.action == "prepare-forward-rollback":
            manager.prepare_forward_rollback(
                arguments.source_release_id,
                arguments.manifest,
            )
        elif arguments.action == "status":
            print(json.dumps(manager.status(arguments.release_id), sort_keys=True))
        else:
            getattr(manager, arguments.action)(arguments.release_id)
    except ReleaseManagerError as exc:
        print(f"sms-compose: {exc}", file=sys.stderr)
        return 1
    finally:
        for signum in managed_signals:
            signal.signal(signum, previous_handlers[signum])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
