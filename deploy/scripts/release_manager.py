#!/usr/bin/env python3
"""四镜像统一发布状态机。"""

from __future__ import annotations

import argparse
import json
import os as os
import signal
import subprocess as subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.modules.setdefault("release_manager", sys.modules[__name__])

import release_manager_bundle as _bundle  # noqa: E402
import release_manager_contracts as _contracts  # noqa: E402
import release_manager_recovery as _recovery  # noqa: E402
from release_manager_activation import _ReleaseActivationMixin  # noqa: E402
from release_manager_bundle import _ReleaseBundleValidationMixin  # noqa: E402
from release_manager_contracts import (  # noqa: E402
    _BASE_COMPOSE_FILE,
    _GIT_SAFE_CONFIG,
    _MAX_JSON_BYTES,
    _PRODUCTION_ENVIRONMENT_FILE,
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
from release_manager_core import (  # noqa: E402
    _validate_cli_release_root,
    _validate_production_environment_file,
    reconcile_release,
)
from release_manager_recovery import (  # noqa: E402
    _ReleaseRecoveryMixin,
    _serialize_recovery_cli_result,
)
from release_manifest import (  # noqa: E402
    ReleaseManifest,
    ReleaseManifestError,
    load_manifest,
)
from release_store import (  # noqa: E402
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
_BASE_COMPOSE_FILE = _BASE_COMPOSE_FILE
_GIT_SAFE_CONFIG = _GIT_SAFE_CONFIG
_MAX_JSON_BYTES = _MAX_JSON_BYTES
_PRODUCTION_ENVIRONMENT_GID = _contracts._PRODUCTION_ENVIRONMENT_GID
_PRODUCTION_ENVIRONMENT_UID = _contracts._PRODUCTION_ENVIRONMENT_UID
_PRODUCTION_OPERATOR_GID = _PRODUCTION_OPERATOR_GID
_PRODUCTION_OPERATOR_UID = _PRODUCTION_OPERATOR_UID
_PRODUCTION_REDIS_HA_MODES = _PRODUCTION_REDIS_HA_MODES
_PRODUCTION_RELEASE_ROOT = _PRODUCTION_RELEASE_ROOT
_PRODUCTION_RESTART_COMPOSE_FILE = _PRODUCTION_RESTART_COMPOSE_FILE
_PRODUCTION_STORAGE_COMPOSE_FILE = _PRODUCTION_STORAGE_COMPOSE_FILE
_REDIS_HA_MODE_KEY = _REDIS_HA_MODE_KEY
_REDIS_TLS_COMPOSE_FILE = _REDIS_TLS_COMPOSE_FILE
_SMOKE_PARENT_RE = _SMOKE_PARENT_RE
_ReleaseActivationMixin = _ReleaseActivationMixin
_ReleaseBundleValidationMixin = _ReleaseBundleValidationMixin
_ReleaseInterrupted = _ReleaseInterrupted
ReleaseManifest = ReleaseManifest
ReleaseManifestError = ReleaseManifestError
_copy_atomic = _bundle._copy_atomic
_expected_bundle_names = _bundle._expected_bundle_names
_public_recovery_topology = _recovery._public_recovery_topology
_read_offline_trust_bytes = _bundle._read_offline_trust_bytes
_read_safe_bytes = _read_safe_bytes
_release_root_error = _release_root_error
_validate_production_environment_file = _validate_production_environment_file
_validate_staging_bundle = _bundle._validate_staging_bundle

_CONTAINER_HEALTH_FORMAT = (
    '{{if (index .State "Health")}}'
    '{{(index .State "Health").Status}}'
    "{{else}}{{.State.Status}}{{end}}"
)


class ReleaseManager(_ReleaseRecoveryMixin):
    """在现有 lifecycle 控制面后持久化并验证单次发布。"""

    _CONTAINER_HEALTH_FORMAT = _CONTAINER_HEALTH_FORMAT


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
