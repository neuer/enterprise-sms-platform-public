"""统一发布状态机的共享异常、计划契约、常量与安全文件原语。"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, cast

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from release_manifest import (  # noqa: E402
    OFFLINE_IMAGE_SOURCE,
    MigrationCompatibility,
    ReleaseManifest,
)


def _runtime_attr(name: str, default: Any) -> Any:
    """读取主入口模块上的同名符号，兼容外部对 release_manager 的 monkeypatch。"""

    return getattr(sys.modules.get("release_manager"), name, default)


class ReleaseManagerError(RuntimeError):
    """发布动作不满足严格安全契约。"""


_PRODUCTION_RELEASE_ROOT = Path("/var/lib/sms-platform/releases")
_PRODUCTION_ENVIRONMENT_FILE = Path("/etc/sms-platform/platform.env")
_PRODUCTION_ENVIRONMENT_UID = 0
_PRODUCTION_ENVIRONMENT_GID = 0
_SMOKE_PARENT_RE = re.compile(r"sms-platform-release-control-[A-Za-z0-9]{8,32}\Z")


def _release_root_error() -> ReleaseManagerError:
    return ReleaseManagerError("release root is invalid")


def _is_normalized_absolute_root(path: Path) -> bool:
    raw = str(path)
    return (
        path.is_absolute()
        and ".." not in path.parts
        and not any(ord(character) < 32 or ord(character) == 127 for character in raw)
    )


class ReleaseStepKind(StrEnum):
    """统一发布中可审计的固定服务步骤。"""

    QUIESCE_BACKEND = "quiesce_backend"
    WAIT_BEAT_LEASE = "wait_beat_lease"
    RECREATE_POSTGRES = "recreate_postgres"
    RECREATE_REDIS = "recreate_redis"
    RUN_MIGRATE = "run_migrate"
    RECREATE_BACKEND = "recreate_backend"
    RECREATE_WEB = "recreate_web"
    VERIFY = "verify"


@dataclass(frozen=True)
class ReleaseStep:
    """纯计划中的步骤类型与精确 Compose 服务集合。"""

    kind: ReleaseStepKind
    services: tuple[str, ...]


class ReconciliationDecision(StrEnum):
    RESUME = "resume"
    ROLLBACK = "rollback"
    FINALIZE = "finalize"
    RECOVERY_REQUIRED = "recovery_required"


@dataclass(frozen=True)
class RuntimeObservation:
    """重启后从实际 env、容器与 migration 取得的规范化观察。"""

    env_state: str
    service_state: str
    migration_state: str
    healthy: bool
    migration_required: bool = False


class _ActivationStepError(RuntimeError):
    def __init__(self, kind: ReleaseStepKind, *, ambiguous: bool = False) -> None:
        super().__init__(kind.value)
        self.kind = kind
        self.ambiguous = ambiguous


class _FinalRuntimeError(ReleaseManagerError):
    def __init__(self, *, ambiguous: bool = False) -> None:
        super().__init__("final runtime verification failed")
        self.ambiguous = ambiguous


class _ReleaseInterrupted(ReleaseManagerError):
    pass


class CommandRunner(Protocol):
    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        user: int | None = None,
        group: int | None = None,
        extra_groups: Sequence[int] | None = None,
    ) -> subprocess.CompletedProcess[str]: ...


class SubprocessRunner:
    """仅通过固定 argv 运行受控检查和清单授权的镜像导入。"""

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        user: int | None = None,
        group: int | None = None,
        extra_groups: Sequence[int] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            list(argv),
            cwd=cwd,
            check=False,
            capture_output=True,
            env=None if env is None else dict(env),
            user=user,
            group=group,
            extra_groups=None if extra_groups is None else tuple(extra_groups),
            text=True,
        )


_IMAGE_NAMES = ("api", "web", "postgres", "redis")
_ENV_IMAGE_KEYS = {
    "api": "SMS_API_IMAGE",
    "web": "SMS_WEB_IMAGE",
    "postgres": "SMS_POSTGRES_IMAGE",
    "redis": "SMS_REDIS_IMAGE",
}
_REDIS_HA_MODE_KEY = "REDIS_HA_MODE"
_PRODUCTION_REDIS_HA_MODES = frozenset({"managed", "isolated-standalone"})
_BASE_COMPOSE_FILE = "docker-compose.yml"
_PRODUCTION_STORAGE_COMPOSE_FILE = "docker-compose.production-storage.yml"
_PRODUCTION_RESTART_COMPOSE_FILE = "docker-compose.production-restart.yml"
_REDIS_TLS_COMPOSE_FILE = "docker-compose.redis-tls.yml"
_PRODUCTION_OPERATOR_UID = 1000
_PRODUCTION_OPERATOR_GID = 1000
_DEFAULT_COMPOSE_PROJECT_NAME = "sms-platform"
_BEAT_SCHEDULE_VOLUME_LOGICAL_NAME = "beatdata"
_BEAT_SCHEDULE_DESTINATION = "/var/lib/sms/beat"
_GIT_SAFE_CONFIG = (
    ("core.fsmonitor", "false"),
    ("core.hooksPath", os.devnull),
    ("core.untrackedCache", "false"),
)
_PRODUCTION_STORAGE_BIND_PATHS = (
    Path("/var/lib/sms-platform/postgres/pgdata"),
    Path("/var/lib/sms-platform/redis/broker"),
    Path("/var/lib/sms-platform/redis/auth"),
    Path("/var/lib/sms-platform/redis/control"),
    Path("/var/lib/sms-platform/runtime/imports"),
    Path("/var/lib/sms-platform/runtime/exports"),
    Path("/var/lib/sms-platform/runtime/raw-spill"),
    Path("/var/lib/sms-platform/runtime/backups"),
)
_IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}")
_CONTAINER_ID_RE = re.compile(r"[0-9a-f]{64}")
_SAFE_ID_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,126}[A-Za-z0-9])?")
_MIGRATION_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,126}[A-Za-z0-9])?")
_REPORT_HASH_RE = re.compile(r"[0-9a-f]{64}")
_APP_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_WORKFLOW_REPOSITORY_RE = re.compile(r"(?:local|[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)")
_DRILL_DATABASE_RE = re.compile(r"sms_drill_[a-z0-9_]{1,48}")
_REPO_DIGEST_RE = re.compile(r"[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}")
_POSTGRES_NORMALIZED_VERSION_RE = re.compile(r"[1-9][0-9]*(?:\.[0-9]+){1,2}")
_REDIS_NORMALIZED_VERSION_RE = re.compile(r"[1-9][0-9]*\.[0-9]+\.[0-9]+")
_SAFE_DEVELOPMENT_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,510}[A-Za-z0-9]")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_MAX_JSON_BYTES = 1024 * 1024
_MAX_EVIDENCE_BYTES = 16 * 1024 * 1024
_MAX_SIGNATURE_BYTES = 1024
_OFFLINE_SIGNING_PUBLIC_KEY = Path("/etc/sms-platform/offline-release-signing-public.pem")
_OFFLINE_SIGNING_KEY_ID = Path("/etc/sms-platform/offline-release-signing-key-id")
_OFFLINE_SIGNING_TRUST_UID = 0
_OFFLINE_SIGNING_TRUST_GID = 0
_OFFLINE_SIGNING_TRUST_MODE = 0o644
_OPENSSL = "/usr/bin/openssl"
_OFFLINE_IMAGE_INSPECT_FORMAT = (
    "{{.Id}}|{{.Os}}/{{.Architecture}}|"
    '{{index .Config.Labels "org.opencontainers.image.version"}}|'
    '{{index .Config.Labels "org.opencontainers.image.revision"}}|'
    '{{index .Config.Labels "com.sms-platform.schema-revision"}}'
)
_CONTROL_SMOKE_PURPOSE = "release_control_failure_injection"
_RUNTIME_ROOT_NAME = "runtime-secrets"
_BOOTSTRAP_STATE_NAME = "bootstrap-state.json"
_RECOVERY_STATE_NAME = "recovery-state.json"
_BOOTSTRAP_STATE_FIELDS = frozenset(
    {
        "schema_version",
        "status",
        "release_id",
        "commit",
        "manifest_sha256",
        "production_topology",
        "phase",
        "started_at",
        "updated_at",
        "failure_type",
    }
)
_QUIESCE_SERVICES = (
    "beat",
    "outbox-dispatcher",
    "worker-realtime",
    "worker-report",
    "worker-bulk",
    "worker-callback",
    "api",
)
_BOOTSTRAP_CONTAINMENT_SERVICES = ("web", *_QUIESCE_SERVICES)
_BACKEND_SERVICES = (
    "api",
    "worker-realtime",
    "worker-report",
    "worker-bulk",
    "worker-callback",
    "outbox-dispatcher",
    "beat",
)
_RUNTIME_SERVICES = (
    "api",
    "web",
    "postgres",
    "redis",
    "redis-auth",
    "redis-control",
    "worker-realtime",
    "worker-report",
    "worker-bulk",
    "worker-callback",
    "outbox-dispatcher",
    "beat",
)
_RECOVERY_DATA_SERVICES = ("postgres", "redis", "redis-auth", "redis-control")
_RUNTIME_SECRETS_TARGET_RE = re.compile(r"generations/generation-[0-9a-f]{32}\Z")
_RECOVERY_RESUME_STAGES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("api", ("api",), "api_started"),
    ("callback", ("worker-callback",), "callback_started"),
    (
        "workers",
        ("worker-report", "worker-realtime", "worker-bulk"),
        "workers_started",
    ),
    ("outbox", ("outbox-dispatcher",), "outbox_started"),
    ("beat", ("beat",), "beat_started"),
    ("web", ("web",), "succeeded"),
)
_WORKER_QUEUES = {
    "worker-realtime": "realtime",
    "worker-report": "realtime-report",
    "worker-bulk": "bulk",
    "worker-callback": "callback",
}
_WORKER_SERVICES = tuple(_WORKER_QUEUES)
_HEALTHCHECK_SERVICES = frozenset(
    {"api", "web", "postgres", "redis", "redis-auth", "redis-control"}
)


def _service_image_name(service: str) -> str:
    """把运行服务映射到四类受签名发布镜像。"""

    if service in {"redis-auth", "redis-control"}:
        return "redis"
    return service if service in _IMAGE_NAMES else "api"


def build_activation_plan(manifest: ReleaseManifest) -> tuple[ReleaseStep, ...]:
    """仅由已验证清单生成确定性服务计划，不读取或修改外部状态。"""

    changed = {name for name, spec in manifest.images.items() if spec.changed}
    data_changed = bool({"postgres", "redis"} & changed)
    migration_needed = manifest.migration_target != manifest.migration_from
    backend_needed = data_changed or "api" in changed or migration_needed
    steps: list[ReleaseStep] = []
    if backend_needed:
        steps.append(ReleaseStep(ReleaseStepKind.QUIESCE_BACKEND, _QUIESCE_SERVICES))
        steps.append(ReleaseStep(ReleaseStepKind.WAIT_BEAT_LEASE, ()))
    if "postgres" in changed:
        steps.append(ReleaseStep(ReleaseStepKind.RECREATE_POSTGRES, ("postgres",)))
    if "redis" in changed:
        steps.append(
            ReleaseStep(
                ReleaseStepKind.RECREATE_REDIS,
                ("redis", "redis-auth", "redis-control"),
            )
        )
    if migration_needed:
        steps.append(ReleaseStep(ReleaseStepKind.RUN_MIGRATE, ("migrate",)))
    if backend_needed:
        steps.append(ReleaseStep(ReleaseStepKind.RECREATE_BACKEND, _BACKEND_SERVICES))
    if "web" in changed:
        steps.append(ReleaseStep(ReleaseStepKind.RECREATE_WEB, ("web",)))
    steps.append(ReleaseStep(ReleaseStepKind.VERIFY, ()))
    return tuple(steps)


def activation_commands(
    root: Path,
    plan: Sequence[ReleaseStep],
    *,
    compose: Sequence[str] | None = None,
    no_build: bool = False,
) -> list[list[str]]:
    """把纯计划映射为固定 argv；compose 缺省仅保留开发兼容。"""

    compose_argv = (
        list(compose)
        if compose is not None
        else [
            "docker",
            "compose",
            "--env-file",
            str(root / ".env"),
            "-f",
            str(root / "deploy" / _BASE_COMPOSE_FILE),
        ]
    )
    commands: list[list[str]] = []
    for step in plan:
        if step.kind is ReleaseStepKind.QUIESCE_BACKEND:
            command = compose_argv + ["stop", *step.services]
        elif step.kind is ReleaseStepKind.WAIT_BEAT_LEASE:
            command = ["sleep", "31"]
        elif step.kind in {
            ReleaseStepKind.RECREATE_POSTGRES,
            ReleaseStepKind.RECREATE_REDIS,
            ReleaseStepKind.RECREATE_BACKEND,
            ReleaseStepKind.RECREATE_WEB,
        }:
            command = compose_argv + [
                "up",
                *(["--no-build"] if no_build else []),
                "-d",
                "--no-deps",
                "--force-recreate",
                "--wait",
                "--wait-timeout",
                "120",
                *step.services,
            ]
        elif step.kind is ReleaseStepKind.RUN_MIGRATE:
            command = compose_argv + ["run", "--rm", *step.services]
        elif step.kind is ReleaseStepKind.VERIFY:
            command = compose_argv + ["config", "--quiet"]
        else:  # pragma: no cover - StrEnum exhaustiveness guard
            raise ReleaseManagerError("activation plan contains an unknown step")
        commands.append(command)
    return commands


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ReleaseManagerError("release JSON contains duplicate fields")
        result[key] = value
    return result


def _exact_object(
    value: object,
    fields: frozenset[str],
    context: str,
) -> dict[str, Any]:
    if type(value) is not dict:
        raise ReleaseManagerError(f"{context} must be an exact object")
    result = cast(dict[str, Any], value)
    if set(result) != fields:
        raise ReleaseManagerError(f"{context} has invalid fields")
    return result


def _safe_id(value: object, context: str) -> str:
    if type(value) is not str or _SAFE_ID_RE.fullmatch(value) is None or ".." in value:
        raise ReleaseManagerError(f"{context} is invalid")
    return value


def _read_safe_bytes(
    path: Path,
    *,
    expected_uid: int | None = None,
    expected_mode: int | None = None,
    maximum: int | None = None,
) -> bytes:
    try:
        before = path.lstat()
    except OSError as exc:
        raise ReleaseManagerError("required regular file is unavailable") from exc
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
        raise ReleaseManagerError("required path is not a regular file")
    if expected_uid is not None and before.st_uid != expected_uid:
        raise ReleaseManagerError("regular file owner is invalid")
    if expected_mode is not None and stat.S_IMODE(before.st_mode) != expected_mode:
        raise ReleaseManagerError("regular file mode is invalid")
    descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW)
    try:
        opened = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise ReleaseManagerError("regular file changed while opening")
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = os.read(descriptor, 64 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if maximum is not None and size > maximum:
                raise ReleaseManagerError("regular file exceeds the allowed size")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _parse_json_bytes(raw: bytes, context: str) -> dict[str, Any]:
    try:
        value = json.loads(raw, object_pairs_hook=_reject_duplicate_keys)
    except ReleaseManagerError:
        raise
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ReleaseManagerError(f"{context} is not strict JSON") from exc
    if type(value) is not dict:
        raise ReleaseManagerError(f"{context} must be an object")
    return cast(dict[str, Any], value)


def _read_json(path: Path, context: str) -> dict[str, Any]:
    raw = _read_safe_bytes(path, expected_mode=0o600, maximum=_MAX_JSON_BYTES)
    return _parse_json_bytes(raw, context)


def _read_bound_json(
    path: Path,
    expected_sha256: str,
    context: str,
    *,
    expected_size: int | None = None,
) -> dict[str, Any]:
    raw = _read_safe_bytes(
        path,
        expected_mode=0o600,
        maximum=_MAX_EVIDENCE_BYTES if expected_size is not None else _MAX_JSON_BYTES,
    )
    if expected_size is not None and len(raw) != expected_size:
        raise ReleaseManagerError(f"{context} size does not match manifest")
    actual_sha256 = hashlib.sha256(raw).hexdigest()
    if not hmac.compare_digest(actual_sha256, expected_sha256):
        raise ReleaseManagerError(f"{context} hash does not match manifest")
    return _parse_json_bytes(raw, context)


def _bound_evidence_metadata(
    value: object,
    context: str,
) -> tuple[str, str, int]:
    """读取 schema v2 已解析条件证据的文件、摘要和大小绑定。"""

    if not isinstance(value, Mapping) or set(value) != {"file", "sha256", "size"}:
        raise ReleaseManagerError(f"{context} binding is invalid")
    filename = value.get("file")
    sha256 = value.get("sha256")
    size = value.get("size")
    if (
        type(filename) is not str
        or _SAFE_ID_RE.fullmatch(filename) is None
        or ".." in filename
        or type(sha256) is not str
        or _REPORT_HASH_RE.fullmatch(sha256) is None
        or type(size) is not int
        or not 1 <= size <= _MAX_EVIDENCE_BYTES
    ):
        raise ReleaseManagerError(f"{context} binding is invalid")
    return filename, sha256, size


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW)
    try:
        for chunk in iter(lambda: os.read(descriptor, 1024 * 1024), b""):
            digest.update(chunk)
    finally:
        os.close(descriptor)
    return digest.hexdigest()


def _validate_staging_directory(path: Path, expected_uid: int) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise ReleaseManagerError("staging directory is unavailable") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ReleaseManagerError("staging directory is unsafe")
    if info.st_uid != expected_uid or stat.S_IMODE(info.st_mode) != 0o700:
        raise ReleaseManagerError("staging directory ownership or mode is unsafe")


def _offline_full_update(manifest: ReleaseManifest) -> bool:
    """离线普通更新只接受无迁移的四镜像整包。"""

    return (
        manifest.image_source == OFFLINE_IMAGE_SOURCE
        and all(image.changed for image in manifest.images.values())
        and manifest.migration_from == manifest.migration_target
        and manifest.migration_compatibility is MigrationCompatibility.NONE
    )


def _require_offline_full_update(manifest: ReleaseManifest) -> None:
    """生产离线普通更新只接受无迁移的四镜像整包。"""

    if manifest.image_source == OFFLINE_IMAGE_SOURCE and not _offline_full_update(manifest):
        raise ReleaseManagerError(
            "offline production update requires all four changed images and no migration"
        )


def _parse_utc(value: object, context: str) -> datetime:
    if type(value) is not str:
        raise ReleaseManagerError(f"{context} must be a timezone-aware UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ReleaseManagerError(f"{context} must be a timezone-aware UTC timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != UTC.utcoffset(parsed):
        raise ReleaseManagerError(f"{context} must be a timezone-aware UTC timestamp")
    return parsed
