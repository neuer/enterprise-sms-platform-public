#!/usr/bin/env python3
"""隔离恢复演练执行器：验证加密快照完整性、密码学材料、迁移、审计只增权限与临时库清理。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from run_with_lifecycle_lock import (  # noqa: E402
    LifecycleLockError,
    _ensure_private_directory,
    _normalize_runtime_root,
    _open_lock,
    _verify_held_lock,
)

GENERATION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,63}$")
DRILL_DB_RE = re.compile(r"^sms_restore_drill_[a-z0-9_]{6,45}$")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
RECOVERY_CRYPTO_GENERATION_ID_FILE = Path("/etc/sms-platform/recovery-crypto-generation-id")
BACKUP_PASSPHRASE_GENERATION_ID_FILE = Path("/etc/sms-platform/backup-secrets/generation-id")
DEFAULT_PASSPHRASE_FILE = Path("/etc/sms-platform/backup-secrets/sms-backup-passphrase")
PREPRODUCTION_MARKER = Path("/etc/sms-platform/preproduction-restore-host")
PREPRODUCTION_MARKER_CONTENT = "preproduction-restore-host-v1\n"
CLEANUP_TIMEOUT_SECONDS = 30.0
CRYPTO_PROBE_AUDIT_KEYS = 4
CRYPTO_PROBE_COLUMNS = 15
NOTIFY_PROBE_COLUMNS = 19
NOTIFY_HEAD = "0004_qingluan_v2_foundation"


class CommandFailure(RuntimeError):
    """外部子进程返回非零退出码。"""


class CommandTimeout(CommandFailure):
    """外部子进程超出超时预算。"""


class DeadlineExceeded(RuntimeError):
    """恢复演练总耗时超出上限。"""


class RestoreCleanupFailure(RuntimeError):
    """演练临时数据库清理失败。"""


class RestoreCommandFailure(RuntimeError):
    """恢复演练步骤失败并已完成临时库清理。"""


def validate_generation_id(value: str, label: str = "generation_id") -> str:
    cleaned = value.strip()
    if not GENERATION_ID_RE.fullmatch(cleaned):
        raise ValueError(f"{label} format is invalid")
    return cleaned


def _check_regular_0600(
    path: Path, label: str, *, expected_uid: int | None = None, expected_gid: int | None = None
) -> os.stat_result:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise ValueError(f"{label} is missing or unreadable") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{label} must be a regular non-symlink file")
    if stat.S_IMODE(st.st_mode) != 0o600:
        raise ValueError(f"{label} permissions must be 0600")
    if (expected_uid is not None and st.st_uid != expected_uid) or (
        expected_gid is not None and st.st_gid != expected_gid
    ):
        raise ValueError(f"{label} owner mismatch")
    return st


def read_root_generation_id_file(
    path: Path, *, expected_uid: int | None = 0, expected_gid: int | None = 0
) -> str:
    _check_regular_0600(
        path, "generation id file", expected_uid=expected_uid, expected_gid=expected_gid
    )
    raw = path.read_bytes()
    if not raw or len(raw) > 128:
        raise ValueError("generation id file size is invalid")
    text = raw.decode("ascii")
    if "\r" in text or len(text.splitlines()) != 1:
        raise ValueError("generation id must be single-line")
    return validate_generation_id(text, "generation_id")


def validate_passphrase_file(
    path: Path, *, expected_uid: int | None = None, expected_gid: int | None = None
) -> None:
    st = _check_regular_0600(
        path, "passphrase file", expected_uid=expected_uid, expected_gid=expected_gid
    )
    if st.st_size < 16:
        raise ValueError("passphrase file must be non-empty and at least 16 bytes")


def validate_drill_database(name: str) -> str:
    if name == "sms" or not DRILL_DB_RE.fullmatch(name):
        raise ValueError("drill database must match sms_restore_drill_* and never target sms")
    return name


def sha256_file(path: Path) -> tuple[str, int]:
    digest, total = hashlib.sha256(), 0
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def fsync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_json(path: Path, payload: Mapping[str, object], *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp = path.parent / f".tmp-{path.name}-{secrets.token_hex(8)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    try:
        os.write(fd, raw)
        os.fchmod(fd, mode)
        os.fsync(fd)
    except Exception:
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
    os.close(fd)
    os.replace(tmp, path)
    fsync_directory(path.parent)


def _parse_sums(text: str) -> dict[str, str]:
    entries: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("  ", 1)
        if len(parts) != 2 or not HEX64_RE.fullmatch(parts[0]) or "/" in parts[1]:
            raise ValueError("SHA256SUMS contains malformed entry")
        if parts[1] in entries:
            raise ValueError("SHA256SUMS contains duplicate filename")
        entries[parts[1]] = parts[0]
    return entries


def validate_snapshot_bundle(
    snapshot: Path,
    manifest_path: Path,
    *,
    expected_uid: int | None = None,
    expected_gid: int | None = None,
) -> tuple[dict[str, object], str, str]:
    snap_dir = manifest_path.parent
    if snapshot.parent != snap_dir:
        raise ValueError("snapshot and manifest must reside in the same bundle directory")
    dir_st = os.lstat(snap_dir)
    if (
        stat.S_ISLNK(dir_st.st_mode)
        or not stat.S_ISDIR(dir_st.st_mode)
        or stat.S_IMODE(dir_st.st_mode) != 0o700
    ):
        raise ValueError("snapshot bundle directory must be a real 0700 directory")
    if (expected_uid is not None and dir_st.st_uid != expected_uid) or (
        expected_gid is not None and dir_st.st_gid != expected_gid
    ):
        raise ValueError("snapshot bundle directory owner mismatch")

    _check_regular_0600(
        manifest_path, "manifest.json", expected_uid=expected_uid, expected_gid=expected_gid
    )
    sums_path = snap_dir / "SHA256SUMS"
    _check_regular_0600(
        sums_path, "SHA256SUMS", expected_uid=expected_uid, expected_gid=expected_gid
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("snapshot_id") != snap_dir.name:
        raise ValueError("manifest snapshot_id must match bundle directory name")
    if manifest.get("database") != "sms" or manifest.get("secrets_included") is not False:
        raise ValueError("manifest database or secrets_included contract violated")
    if not HEX40_RE.fullmatch(str(manifest.get("git_commit", ""))):
        raise ValueError("manifest git_commit must be 40 lowercase hex chars")
    created_at = datetime.fromisoformat(str(manifest.get("created_at", "")).replace("Z", "+00:00"))
    if created_at.tzinfo is None or created_at > datetime.now(UTC) + timedelta(minutes=5):
        raise ValueError("manifest created_at must be timezone-aware and not in the future")
    validate_generation_id(str(manifest.get("recovery_crypto_generation_id", "")), "rcg")
    validate_generation_id(str(manifest.get("backup_passphrase_generation_id", "")), "bkg")

    if manifest.get("schema_version") == 2 or "release" in manifest:
        from harbor_registry import verify_pair
        from release_contract import PROJECT

        identity = manifest.get("release")
        if (manifest.get("schema_version") != 2 or not isinstance(identity, dict)
                or not PROJECT.fullmatch(str(identity.get("project", "")))):
            raise ValueError("invalid release snapshot identity")
        doc = verify_pair(
            identity["project"], identity["digest"],
            identity["descriptor"].encode(), identity["manifest"].encode(),
        )
        if any(identity.get(k) != doc[k] for k in ("git_sha", "schema_revision")):
            raise ValueError("snapshot release identity mismatch")
    files_obj = manifest.get("files")
    if not isinstance(files_obj, dict) or set(files_obj) != {
        "database",
        "repository_archive",
        "environment",
    }:
        raise ValueError("manifest files must contain database, repository_archive, environment")

    sums = _parse_sums(sums_path.read_text(encoding="utf-8"))
    manifest_sha, _ = sha256_file(manifest_path)
    if sums.get("manifest.json") != manifest_sha:
        raise ValueError("SHA256SUMS manifest.json digest mismatch")

    expected_names, db_sha = {"manifest.json", "SHA256SUMS"}, ""
    for role, spec in files_obj.items():
        if not isinstance(spec, dict):
            raise ValueError(f"manifest file entry {role} is invalid")
        fname, fsha, fsize = spec.get("name"), spec.get("sha256"), spec.get("size_bytes")
        if (
            not isinstance(fname, str)
            or "/" in fname
            or not isinstance(fsha, str)
            or not isinstance(fsize, int)
        ):
            raise ValueError(f"manifest file metadata for {role} is invalid")
        expected_names.add(fname)
        fpath = snap_dir / fname
        _check_regular_0600(fpath, fname, expected_uid=expected_uid, expected_gid=expected_gid)
        actual_sha, actual_size = sha256_file(fpath)
        if actual_sha != fsha or actual_size != fsize or sums.get(fname) != fsha:
            raise ValueError(f"payload {fname} failed size or SHA-256 verification")
        if role == "database":
            if fpath.resolve() != snapshot.resolve():
                raise ValueError("snapshot argument must point to manifest database payload")
            db_sha = actual_sha

    if {p.name for p in snap_dir.iterdir()} != expected_names or set(sums) != (
        expected_names - {"SHA256SUMS"}
    ):
        raise ValueError("snapshot bundle contains unexpected or missing files")
    return manifest, manifest_sha, db_sha


_WRAPPER_PRIVATE_ENV_VARS: tuple[str, ...] = (
    "SMS_INTERNAL_PLATFORM_ENV_FILE",
    "SMS_AUTH_POLICY_DIR",
    "SMS_SECURITY_REPORT_CONTROL_DIR",
    "SMS_SECURITY_REPORT_CONFIG_DIR",
    "SMS_SECURITY_REPORT_NGINX_DIR",
)


def _sanitized_child_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    cleaned = {k: v for k, v in os.environ.items() if k not in _WRAPPER_PRIVATE_ENV_VARS}
    if extra is not None:
        cleaned.update(extra)
    return cleaned


def _lifecycle_pass_fds() -> tuple[int, ...]:
    lock_fd = os.environ.get("SMS_LIFECYCLE_LOCK_FD", "")
    return (int(lock_fd),) if lock_fd.isdigit() else ()


def _run_pipe(
    p1_args: Sequence[str],
    p2_args: Sequence[str],
    *,
    stdin_file: IO[bytes] | int | None = None,
    stdout_file: IO[bytes] | int | None = None,
    timeout_seconds: float,
    label: str,
) -> None:
    child_env = _sanitized_child_env()
    pass_fds = _lifecycle_pass_fds()
    with (
        subprocess.Popen(
            list(p1_args),
            stdin=stdin_file,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
            pass_fds=pass_fds,
        ) as p1,
        subprocess.Popen(
            list(p2_args),
            stdin=p1.stdout,
            stdout=stdout_file,
            stderr=subprocess.PIPE,
            env=child_env,
            pass_fds=pass_fds,
        ) as p2,
    ):
        assert p1.stdout is not None
        p1.stdout.close()
        try:
            p2.communicate(timeout=timeout_seconds)
            p1.communicate(timeout=timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            p1.kill()
            p2.kill()
            p2.communicate()
            p1.communicate()
            raise CommandTimeout(f"{label} pipeline timed out") from exc
        if p1.returncode != 0 or p2.returncode != 0:
            raise CommandFailure(f"{label} pipeline failed ({p1.returncode}/{p2.returncode})")


class CommandRunner:
    """无 shell 子进程与流式管道执行器。"""

    def run(
        self, args: Sequence[str], *,
        env: Mapping[str, str] | None = None, timeout_seconds: float = 300.0,
    ) -> str:
        merged = _sanitized_child_env(env)
        pass_fds = _lifecycle_pass_fds()
        try:
            proc = subprocess.run(
                list(args), check=False, capture_output=True, text=True,
                env=merged, pass_fds=pass_fds, timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            cmd_name = Path(args[0]).name if args else "command"
            raise CommandTimeout(f"command timed out: {cmd_name}") from exc
        if proc.returncode != 0:
            cmd_name = Path(args[0]).name if args else "command"
            raise CommandFailure(f"command failed ({proc.returncode}): {cmd_name}")
        return proc.stdout

    def pipeline_to_file(
        self, producer: Sequence[str], consumer: Sequence[str], output_path: Path, *,
        timeout_seconds: float = 3600.0,
    ) -> None:
        fd = os.open(
            output_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600
        )
        try:
            with os.fdopen(fd, "wb") as out_file:
                _run_pipe(
                    producer, consumer, stdout_file=out_file,
                    timeout_seconds=timeout_seconds, label="backup",
                )
                out_file.flush()
                os.fsync(out_file.fileno())
        except Exception:
            output_path.unlink(missing_ok=True)
            raise

    def pipeline_from_file(
        self, input_path: Path, producer: Sequence[str], consumer: Sequence[str], *,
        timeout_seconds: float = 3600.0,
    ) -> None:
        with input_path.open("rb") as in_file:
            _run_pipe(
                producer, consumer, stdin_file=in_file, stdout_file=subprocess.PIPE,
                timeout_seconds=timeout_seconds, label="restore",
            )


@dataclass(frozen=True)
class RestoreConfig:
    platform_root: Path
    environment_file: Path
    snapshot_path: Path
    manifest_path: Path
    passphrase_file: Path
    recovery_crypto_generation_id_file: Path = RECOVERY_CRYPTO_GENERATION_ID_FILE
    backup_passphrase_generation_id_file: Path = BACKUP_PASSPHRASE_GENERATION_ID_FILE
    preproduction_marker_file: Path = PREPRODUCTION_MARKER
    report_path: Path | None = None
    drill_database: str | None = None
    max_restore_seconds: int = 43200
    expected_owner_uid: int | None = None
    expected_owner_gid: int | None = None


@dataclass(frozen=True)
class RestoreResult:
    schema_version: int
    status: str
    snapshot_id: str
    manifest_sha256: str
    database_sha256: str
    drill_database: str
    alembic_version: str
    duration_seconds: float
    table_counts: dict[str, int]
    checks: dict[str, object]
    crypto_probe_receipts: dict[str, object]


def notification_receipt(raw: str, db: str, digest: str) -> dict[str, object]:
    """仅接纳与恢复库及快照对应的合成探针结果，不能把缺清单当作零行。"""
    def parse_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
        items = dict(pairs)
        if len(items) != len(pairs):
            raise ValueError("duplicate verification field")
        return items

    result = json.loads(raw, object_pairs_hook=parse_fields)
    if (
        not isinstance(result, dict)
        or set(result) != {
            "database", "snapshot_sha256", "inventory", "erased", "absent",
            "roles", "owners", "private_open", "public_denied",
        }
        or result["database"] != validate_drill_database(db)
        or not re.fullmatch(r"[a-f0-9]{64}", digest)
        or result["snapshot_sha256"] != digest
        or any(
            type(result[k]) is not int or result[k] < 0
            for k in ("inventory", "erased", "absent", "roles", "owners")
        )
        or result["inventory"] < result["erased"] + result["absent"]
        or (result["roles"], result["owners"]) != (8, 3)
        or result["private_open"] is not True or result["public_denied"] is not True
    ):
        raise RestoreCommandFailure("isolated notification recovery not verified")
    return result


class RestoreService:
    """单机隔离恢复演练服务。"""

    def __init__(self, config: RestoreConfig, runner: CommandRunner | None = None) -> None:
        self.config, self.runner = config, runner or CommandRunner()

    def _compose_cmd(self, *args: str) -> list[str]:
        return [str(self.config.platform_root / "deploy" / "sms-compose"), *args]

    def _parse_probe_receipt(self, raw: str, *, notify: bool = False) -> dict[str, object]:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("crypto probe receipt must be a JSON object")
        counts, status = data.get("counts"), data.get("status")
        expected = NOTIFY_PROBE_COLUMNS if notify else CRYPTO_PROBE_COLUMNS
        if not isinstance(counts, dict) or counts.get("encrypted_columns") != expected:
            raise ValueError(f"crypto probe encrypted_columns must equal {expected}")
        if counts.get("audit_context_keys") != CRYPTO_PROBE_AUDIT_KEYS:
            raise ValueError("crypto probe audit_context_keys must equal 4")
        if status not in {"performed", "not_applicable_empty"}:
            raise ValueError("crypto probe status is invalid")
        return data

    def execute(self) -> RestoreResult:
        started, cfg = time.monotonic(), self.config
        uid, gid = cfg.expected_owner_uid, cfg.expected_owner_gid
        if os.environ.get("DRILL_ENV") != "1":
            raise ValueError("DRILL_ENV=1 is required for isolated restore drill")
        _check_regular_0600(
            cfg.preproduction_marker_file,
            "preproduction marker",
            expected_uid=uid,
            expected_gid=gid,
        )
        if cfg.preproduction_marker_file.read_text("utf-8") != PREPRODUCTION_MARKER_CONTENT:
            raise ValueError("preproduction marker content mismatch")
        validate_passphrase_file(cfg.passphrase_file, expected_uid=uid, expected_gid=gid)
        host_rcg = read_root_generation_id_file(
            cfg.recovery_crypto_generation_id_file, expected_uid=uid, expected_gid=gid
        )
        host_bkg = read_root_generation_id_file(
            cfg.backup_passphrase_generation_id_file, expected_uid=uid, expected_gid=gid
        )
        manifest, manifest_sha, db_sha = validate_snapshot_bundle(
            cfg.snapshot_path, cfg.manifest_path, expected_uid=uid, expected_gid=gid
        )
        if manifest["recovery_crypto_generation_id"] != host_rcg:
            raise ValueError("recovery_crypto_generation_id does not match host file")
        if manifest["backup_passphrase_generation_id"] != host_bkg:
            raise ValueError("backup_passphrase_generation_id does not match host file")

        drill_db = validate_drill_database(
            cfg.drill_database or f"sms_restore_drill_{uuid.uuid4().hex[:12]}"
        )
        deadline = started + cfg.max_restore_seconds

        def remaining() -> float:
            if (left := deadline - time.monotonic()) <= 0:
                raise DeadlineExceeded("restore drill exceeded max_restore_seconds")
            return left

        created, primary_error = False, None
        roles_array = (
            "ARRAY['sms_auth','sms_accept','sms_send','sms_callback',"
            "'sms_export','sms_scheduler','sms_metrics']"
        )
        audit_sql = (
            "SELECT version_num FROM alembic_version;"
            "SELECT COUNT(*) FROM sms_batch;SELECT COUNT(*) FROM sms_message;"
            "SELECT COUNT(*) FROM audit_log;"
            f"SELECT (BOOL_OR(has_table_privilege(r, 'audit_log', p))"
            " OR has_table_privilege('sms_metrics', 'audit_log', 'INSERT')"
            f" OR EXISTS (SELECT 1 FROM pg_roles WHERE rolname = ANY({roles_array})"
            " AND (rolsuper OR rolcreatedb OR rolcreaterole)))"
            f" FROM unnest({roles_array}) r"
            " CROSS JOIN unnest(ARRAY['UPDATE','DELETE','TRUNCATE']) p;"
        )
        psql_pg = ("db-lifecycle", "psql-admin", "postgres")
        try:
            self.runner.run(
                self._compose_cmd(*psql_pg, f"CREATE DATABASE {drill_db} TEMPLATE template0;"),
                timeout_seconds=remaining(),
            )
            created = True
            ssl_bin = shutil.which("openssl") or "openssl"
            dec_args = [
                ssl_bin,
                *["enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "600000", "-pass"],
                f"file:{cfg.passphrase_file}",
            ]
            pg_restore_args = self._compose_cmd("db-lifecycle", "pg-restore-drill", drill_db)
            self.runner.pipeline_from_file(
                cfg.snapshot_path, dec_args, pg_restore_args, timeout_seconds=remaining()
            )
            identity = manifest.get("release")
            revision = self.runner.run(
                self._compose_cmd(
                    "db-lifecycle", "psql-admin", drill_db,
                    "SELECT version_num FROM public.alembic_version;",
                ), timeout_seconds=remaining(),
            ).strip()
            if not re.fullmatch(r"[a-zA-Z0-9_]{1,64}",revision):
                raise RestoreCommandFailure("restored revision missing or ambiguous")
            if isinstance(identity,dict) and revision != identity["schema_revision"]:
                raise RestoreCommandFailure("restored revision differs from release")
            probe_cmd = self._compose_cmd("db-lifecycle", "drill-crypto-probe", drill_db)
            pre_raw = self.runner.run(probe_cmd, timeout_seconds=remaining())
            pre_receipt = self._parse_probe_receipt(pre_raw, notify=revision==NOTIFY_HEAD)
            self.runner.run(
                self._compose_cmd("db-lifecycle", "drill-migrate", drill_db),
                timeout_seconds=remaining(),
            )
            sql_out = self.runner.run(
                self._compose_cmd("db-lifecycle", "psql-admin", drill_db, audit_sql),
                timeout_seconds=remaining(),
            )
            lines = [ln.strip() for ln in sql_out.splitlines() if ln.strip()]
            if len(lines) != 5 or lines[4] != "f":
                raise RestoreCommandFailure("post-restore schema or audit_log privilege failed")
            extra_checks: dict[str, object] = {}
            if lines[0] == "0004_qingluan_v2_foundation":
                raw = self.runner.run(
                    self._compose_cmd("db-lifecycle", "drill-notify", drill_db, db_sha),
                    timeout_seconds=remaining(),
                )
                extra_checks["notification"] = notification_receipt(raw, drill_db, db_sha)
            elif revision == NOTIFY_HEAD:
                raise RestoreCommandFailure("notification revision changed during restore")
            post_raw = self.runner.run(probe_cmd, timeout_seconds=remaining())
            post_receipt = self._parse_probe_receipt(post_raw, notify=lines[0]==NOTIFY_HEAD)
            if (elapsed := round(time.monotonic() - started, 3)) > cfg.max_restore_seconds:
                raise DeadlineExceeded("restore drill exceeded max_restore_seconds")
            counts = {
                "sms_batch": int(lines[1]),
                "sms_message": int(lines[2]),
                "audit_log": int(lines[3]),
            }
            result = RestoreResult(
                2,
                "verified",
                str(manifest["snapshot_id"]),
                manifest_sha,
                db_sha,
                drill_db,
                lines[0],
                elapsed,
                counts,
                {
                    **extra_checks,
                    "audit_append_only": True,
                    "historical_ciphertext_validation": pre_receipt["status"],
                    "runtime_roles_least_privilege": True,
                },
                {"pre_migration": pre_receipt, "post_migration": post_receipt},
            )
        except BaseException as exc:
            primary_error = exc
            raise
        finally:
            if created:
                try:
                    self.runner.run(
                        self._compose_cmd(
                            *psql_pg, f"DROP DATABASE IF EXISTS {drill_db} WITH (FORCE);"
                        ),
                        timeout_seconds=CLEANUP_TIMEOUT_SECONDS,
                    )
                except Exception as cleanup_exc:
                    msg = (
                        "failed to drop drill db"
                        if primary_error is None
                        else (
                            f"restore failed ({safe_lifecycle_error_message(primary_error)}) "
                            "and cleanup failed"
                        )
                    )
                    raise RestoreCleanupFailure(msg) from cleanup_exc

        if cfg.report_path is not None:
            atomic_write_json(cfg.report_path, asdict(result))
        return result


def safe_lifecycle_error_message(
    exc: BaseException,
    *,
    extra_safe_types: tuple[type[BaseException], ...] = (),
) -> str:
    """将生命周期异常转换为不含路径、凭据、命令原始输出或 PII 的安全消息。"""
    if isinstance(exc, (json.JSONDecodeError, UnicodeError)):
        return "invalid_encoding_or_json"
    if isinstance(exc, OSError):
        return "os_operation_failed"
    safe_types: tuple[type[BaseException], ...] = (
        ValueError,
        LifecycleLockError,
        CommandFailure,
        DeadlineExceeded,
        RestoreCleanupFailure,
        RestoreCommandFailure,
        *extra_safe_types,
    )
    if isinstance(exc, safe_types):
        return str(exc)
    return "unexpected_internal_error"


@contextmanager
def _cli_lifecycle_lock(*, allow_current_owner: bool = False) -> Iterator[None]:
    """独立 CLI 执行时获取或验证与 sms-compose 同一路径/协议的 lifecycle lock。"""
    raw_root = os.environ.get("SMS_RUNTIME_ROOT", "").strip()
    if raw_root:
        runtime_root = _normalize_runtime_root(raw_root)
    elif os.geteuid() != 0 and (
        allow_current_owner or os.environ.get("SMS_SECRETS_MODE") == "development"
    ):
        runtime_root = (
            Path(tempfile.gettempdir()).resolve()
            / f"sms-platform-{os.geteuid()}"
            / "secrets"
        )
    else:
        runtime_root = Path("/run/sms-platform/secrets")

    if os.environ.get("SMS_LIFECYCLE_LOCKED") == "1":
        lock_fd_raw = os.environ.get("SMS_LIFECYCLE_LOCK_FD", "")
        if not lock_fd_raw.isdigit():
            raise LifecycleLockError("inherited lifecycle lock fd is invalid")
        _verify_held_lock(runtime_root, int(lock_fd_raw))
        yield
        return

    lock_path = Path(f"{runtime_root}.lifecycle.lock")
    _ensure_private_directory(lock_path.parent)
    descriptor = _open_lock(lock_path)
    saved_env = {
        key: os.environ.get(key)
        for key in ("SMS_RUNTIME_ROOT", "SMS_LIFECYCLE_LOCKED", "SMS_LIFECYCLE_LOCK_FD")
    }
    os.environ["SMS_RUNTIME_ROOT"] = str(runtime_root)
    os.environ["SMS_LIFECYCLE_LOCKED"] = "1"
    os.environ["SMS_LIFECYCLE_LOCK_FD"] = str(descriptor)
    try:
        yield
    finally:
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        os.close(descriptor)


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("snapshot", type=Path)
    p.add_argument("manifest", type=Path)
    root_def = Path(__file__).resolve().parents[2]
    p.add_argument("--root", "--platform-root", dest="platform_root", type=Path, default=root_def)
    p.add_argument("--environment-file", type=Path, default=None)
    pw_def = Path(os.environ.get("BACKUP_PASSPHRASE_FILE", str(DEFAULT_PASSPHRASE_FILE)))
    p.add_argument("--passphrase-file", type=Path, default=pw_def)
    p.add_argument(
        "--recovery-crypto-generation-id-file",
        type=Path,
        default=RECOVERY_CRYPTO_GENERATION_ID_FILE,
    )
    p.add_argument(
        "--backup-passphrase-generation-id-file",
        type=Path,
        default=BACKUP_PASSPHRASE_GENERATION_ID_FILE,
    )
    p.add_argument("--preproduction-marker-file", type=Path, default=PREPRODUCTION_MARKER)
    p.add_argument("--report", type=Path, default=None)
    p.add_argument("--drill-database", default=None)
    p.add_argument("--max-restore-seconds", type=int, default=43200)
    p.add_argument("--allow-current-owner", action="store_true")
    args = p.parse_args(argv)

    uid = None if args.allow_current_owner else (0 if os.geteuid() == 0 else os.geteuid())
    gid = None if args.allow_current_owner else (0 if os.geteuid() == 0 else os.getegid())
    cfg = RestoreConfig(
        args.platform_root,
        args.environment_file or (args.platform_root / ".env"),
        args.snapshot,
        args.manifest,
        args.passphrase_file,
        args.recovery_crypto_generation_id_file,
        args.backup_passphrase_generation_id_file,
        args.preproduction_marker_file,
        args.report,
        args.drill_database,
        args.max_restore_seconds,
        uid,
        gid,
    )
    try:
        if os.environ.get("DRILL_ENV") != "1":
            raise ValueError("DRILL_ENV=1 is required for isolated restore drill")
        with _cli_lifecycle_lock(allow_current_owner=args.allow_current_owner):
            result = RestoreService(cfg).execute()
    except Exception as exc:
        alert = {
            "error": safe_lifecycle_error_message(exc),
            "error_type": type(exc).__name__,
            "event": "lifecycle_alert",
            "operation": "restore-drill",
            "status": "failed",
        }
        print(json.dumps(alert, ensure_ascii=False, sort_keys=True))
        return 1
    print(json.dumps(asdict(result), ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
