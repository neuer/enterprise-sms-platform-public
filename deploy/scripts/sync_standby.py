#!/usr/bin/env python3
"""生成并原子发布每日冷备快照；永不复制 secrets 或启动备机。"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os as os
import re
import secrets
import shutil as shutil
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import sync_standby_contracts as _contracts  # noqa: E402
from failover_common import (  # noqa: E402
    BACKUP_PASSPHRASE_GENERATION_ID_FILE,
    RECOVERY_CRYPTO_GENERATION_ID_FILE,
    CommandRunner,
    DeadlineExceeded,
    atomic_write_json,
    durability_barrier,
    fsync_directory,
    fsync_file,
    read_root_generation_id_file,
    sha256_file,
    validate_generation_id,
    validate_passphrase_file,
    validate_remote,
)
from sync_standby_contracts import (  # noqa: E402
    BACKUP_CAPACITY_PERCENT,
    BACKUP_SIZE_DENOMINATOR,
    BACKUP_SIZE_NUMERATOR,
    DATABASE_PATTERN,
    OPERATION_PHASES,
    PRODUCTION_FLAGS,
    PRODUCTION_GIT_ENV,
    PRODUCTION_GIT_PREFIX,
    PRODUCTION_OPERATOR_GID,
    PRODUCTION_OPERATOR_UID,
    REMOTE_ENV_BLOCKLIST,
    REMOTE_INCOMING_TTL_MINUTES,
    SECRET_KEY_PATTERN,
    AmbiguousRemoteCommit,
    BackupCapacityExceeded,
    BackupCleanupFailure,
    Runner,
    StandbyTarget,
    SyncConfig,
    SyncResult,
    _SyncRemoteMixin,
    utc_now,
    validate_environment_file,
)

__all__ = [
    "BACKUP_CAPACITY_PERCENT",
    "BACKUP_PASSPHRASE_GENERATION_ID_FILE",
    "BACKUP_SIZE_DENOMINATOR",
    "BACKUP_SIZE_NUMERATOR",
    "DATABASE_PATTERN",
    "OPERATION_PHASES",
    "PRODUCTION_FLAGS",
    "PRODUCTION_GIT_ENV",
    "PRODUCTION_GIT_PREFIX",
    "PRODUCTION_OPERATOR_GID",
    "PRODUCTION_OPERATOR_UID",
    "RECOVERY_CRYPTO_GENERATION_ID_FILE",
    "REMOTE_ENV_BLOCKLIST",
    "REMOTE_INCOMING_TTL_MINUTES",
    "SECRET_KEY_PATTERN",
    "AmbiguousRemoteCommit",
    "BackupCapacityExceeded",
    "BackupCleanupFailure",
    "CommandRunner",
    "DeadlineExceeded",
    "Runner",
    "StandbyTarget",
    "SyncConfig",
    "SyncResult",
    "SyncService",
    "atomic_write_json",
    "durability_barrier",
    "fsync_directory",
    "fsync_file",
    "main",
    "read_root_generation_id_file",
    "sha256_file",
    "utc_now",
    "validate_environment_file",
    "validate_generation_id",
    "validate_passphrase_file",
    "validate_remote",
]

_filesystem_capacity = _contracts._filesystem_capacity
_read_environment_file = _contracts._read_environment_file
_write_bytes_0600 = _contracts._write_bytes_0600
_write_text_0600 = _contracts._write_text_0600


class SyncService(_SyncRemoteMixin):
    """创建本地原子快照，并可在校验后发布到冷备节点。"""

    def __init__(
        self,
        runner: Runner,
        *,
        clock: Callable[[], datetime] = utc_now,
        timer: Callable[[], float] = time.monotonic,
        capacity_reader: Callable[[Path], tuple[int, int]] = _filesystem_capacity,
        generation_reader: Callable[[Path], str] = read_root_generation_id_file,
        secure_production_git: bool = False,
    ) -> None:
        self.runner = runner
        self.clock = clock
        self.timer = timer
        self.capacity_reader = capacity_reader
        self.generation_reader = generation_reader
        self.secure_production_git = secure_production_git
        self.last_orphans: list[str] = []

    def _publish_local(
        self,
        config: SyncConfig,
        staging: Path,
        snapshot_id: str,
        deadline: float,
    ) -> Path:
        snapshots = config.output_dir / "snapshots"
        snapshots.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination = snapshots / snapshot_id
        current = config.output_dir / "current"
        if current.exists() and not current.is_symlink():
            raise ValueError("backup current pointer must be a symlink")
        previous_target = current.readlink() if current.is_symlink() else None
        next_link = config.output_dir / ".current.next"
        next_link.unlink(missing_ok=True)
        destination_created = False
        current_replaced = False
        reused = False
        try:
            self._remaining(deadline)
            if destination.exists() or destination.is_symlink():
                if not self._same_snapshot_digest(staging, destination):
                    raise ValueError(f"snapshot digest mismatch: {snapshot_id}")
                shutil.rmtree(staging, ignore_errors=True)
                reused = True
            else:
                os.replace(staging, destination)
                destination_created = True
            incoming = config.output_dir / ".incoming"
            fsync_directory(snapshots)
            if incoming.is_dir():
                fsync_directory(incoming)
            durability_barrier("snapshot_rename", destination)
            self._remaining(deadline)
            next_link.symlink_to(Path("snapshots") / snapshot_id)
            self._remaining(deadline)
            os.replace(next_link, current)
            current_replaced = True
            fsync_directory(config.output_dir)
            durability_barrier("current_switch", current)
            self._remaining(deadline)
            return destination
        except BaseException:
            next_link.unlink(missing_ok=True)
            if current_replaced:
                if previous_target is None:
                    current.unlink(missing_ok=True)
                else:
                    rollback = config.output_dir / ".current.rollback"
                    rollback.unlink(missing_ok=True)
                    rollback.symlink_to(previous_target)
                    os.replace(rollback, current)
            if destination_created and not reused:
                shutil.rmtree(destination, ignore_errors=True)
            raise

    def run(self, config: SyncConfig) -> SyncResult:
        started = self.timer()
        if not math.isfinite(started):
            raise ValueError("invalid monotonic clock")
        if (
            not math.isfinite(config.max_backup_seconds)
            or not 60 <= config.max_backup_seconds <= 14400
        ):
            raise ValueError("max backup seconds must be between 60 and 14400")
        deadline = started + config.max_backup_seconds
        try:
            (
                passphrase,
                target,
                environment_bytes,
                recovery_crypto_generation_id,
                backup_passphrase_generation_id,
            ) = self._assert_inputs(config)
        except BaseException:
            self._remaining(deadline)
            raise
        self._remaining(deadline)

        compose = self._compose(config)
        database_size_text = self._run_command(
            compose
            + [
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
                config.database,
                "-Atc",
                "SELECT pg_database_size(current_database())",
            ],
            config,
            deadline,
        ).decode("utf-8", errors="strict").strip()
        if not database_size_text.isdecimal() or int(database_size_text) <= 0:
            raise ValueError("invalid source database size")
        database_size = int(database_size_text)
        try:
            total_bytes, current_used_bytes = self.capacity_reader(config.output_dir)
        except BaseException:
            self._remaining(deadline)
            raise
        self._remaining(deadline)
        if (
            total_bytes <= 0
            or current_used_bytes < 0
            or current_used_bytes > total_bytes
        ):
            raise ValueError("invalid backup filesystem capacity")
        estimated_bytes = (
            database_size * BACKUP_SIZE_NUMERATOR + BACKUP_SIZE_DENOMINATOR - 1
        ) // BACKUP_SIZE_DENOMINATOR
        capacity_limit = total_bytes * BACKUP_CAPACITY_PERCENT // 100
        if current_used_bytes + estimated_bytes > capacity_limit:
            raise BackupCapacityExceeded

        lock_fd: int | None = None
        staging: Path | None = None
        failure: BaseException | None = None
        snapshot_id: str | None = None
        operation_id: str | None = None
        remote_staged = False
        remote_ownership: Literal["created", "reused_existing"] | None = None
        try:
            config.output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._remaining(deadline)
            lock_path = config.output_dir / ".sync.lock"
            lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._remaining(deadline)
            if target is not None:
                self._reconcile_remote(target, config, deadline)
                incomplete = self._load_incomplete_operation(config)
                if incomplete is not None:
                    snapshot_id = incomplete["snapshot_id"]
                    operation_id = incomplete["operation_id"]
                    probed = self._probe_remote_operation(
                        snapshot_id, operation_id, target, config, deadline
                    )
                    published = incomplete["phase"] in {
                        "verified",
                        "snapshot_published",
                        "current_committed",
                    }
                    if published and probed["phase"] == "missing":
                        raise RuntimeError("remote operation has no snapshot")
                    if probed["phase"] != "missing":
                        self._reconcile_remote(target, config, deadline)
                        if probed["current"] != f"snapshots/{snapshot_id}":
                            try:
                                self._commit_remote_current(
                                    snapshot_id, target, config, deadline
                                )
                            except BaseException:
                                again = self._probe_remote_operation(
                                    snapshot_id,
                                    operation_id,
                                    target,
                                    config,
                                    deadline,
                                )
                                if again["current"] != f"snapshots/{snapshot_id}":
                                    raise
                        self._write_local_operation(
                            config,
                            operation_id=operation_id,
                            snapshot_id=snapshot_id,
                            phase="current_committed",
                            ownership=incomplete.get("ownership") or "created",
                        )
                        snapshot_dir = (
                            config.output_dir / "snapshots" / snapshot_id
                        )
                        if not snapshot_dir.is_dir():
                            snapshot_dir = self._operation_dir(config)
                        return SyncResult(snapshot_id, snapshot_dir, True)
            status = self._run_git_command(
                ["status", "--porcelain", "--untracked-files=no"],
                config,
                deadline,
            )
            if status.strip():
                raise ValueError("每日同步要求 tracked 工作树干净")
            commit = self._run_git_command(
                ["rev-parse", "HEAD"],
                config,
                deadline,
            ).decode().strip()
            if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
                raise ValueError("invalid Git commit")
            # RPO 以 pg_dump 开始前固化的一致性点计时；不能用耗时导出完成后的
            # 时刻掩盖真实数据缺口。
            try:
                snapshot_moment = self.clock()
            except BaseException:
                self._remaining(deadline)
                raise
            self._remaining(deadline)
            snapshot_id = self._snapshot_id(snapshot_moment, commit)
            staging = config.output_dir / ".incoming" / snapshot_id
            staging.mkdir(parents=True, mode=0o700)
            self._remaining(deadline)
            environment_sha256 = hashlib.sha256(environment_bytes).hexdigest()
            self._remaining(deadline)

            alembic = self._run_command(
                compose
                + [
                    "exec",
                    "-T",
                    "postgres",
                    "psql",
                    "-U",
                    "sms_owner",
                    "-d",
                    config.database,
                    "-Atc",
                    "SELECT version_num FROM alembic_version",
                ],
                config,
                deadline,
            ).decode().strip()
            backup = staging / f"sms_{snapshot_id}.dump.enc"
            self._pipeline_to_file(
                compose
                + [
                    "exec",
                    "-T",
                    "postgres",
                    "pg_dump",
                    "-U",
                    "sms_owner",
                    "-d",
                    config.database,
                    "--format=custom",
                    "--compress=6",
                    "--no-owner",
                ],
                [
                    "openssl",
                    "enc",
                    "-aes-256-cbc",
                    "-pbkdf2",
                    "-iter",
                    "600000",
                    "-salt",
                    "-pass",
                    f"file:{passphrase}",
                ],
                backup,
                config,
                deadline,
            )
            fsync_file(backup)
            fsync_directory(staging)
            durability_barrier("dump_fsync", backup)

            archive = staging / f"repository_{snapshot_id}.tar.gz"
            if self.secure_production_git:
                # tar.gz 的 format helper 可由仓库 config 改写为任意命令；生产仅
                # 让降权后的 Git 输出原始 tar，再交给固定 gzip。
                self._pipeline_to_file(
                    self._production_git_command(
                        ["archive", "--format=tar", commit], config
                    ),
                    ["/usr/bin/gzip", "-n", "-c"],
                    archive,
                    config,
                    deadline,
                    env=dict(PRODUCTION_GIT_ENV),
                    user=PRODUCTION_OPERATOR_UID,
                    group=PRODUCTION_OPERATOR_GID,
                    extra_groups=(),
                )
            else:
                self._run_command(
                    [
                        "git",
                        "archive",
                        "--format=tar.gz",
                        f"--output={archive}",
                        commit,
                    ],
                    config,
                    deadline,
                )
            if not archive.is_file():
                raise RuntimeError("git archive was not created")
            archive.chmod(0o600)
            fsync_file(archive)
            fsync_directory(staging)
            durability_barrier("archive_fsync", archive)
            self._remaining(deadline)
            environment = staging / "production.env"
            _write_bytes_0600(environment, environment_bytes)
            self._remaining(deadline)

            final_status = self._run_git_command(
                ["status", "--porcelain", "--untracked-files=no"],
                config,
                deadline,
            )
            final_commit = self._run_git_command(
                ["rev-parse", "HEAD"],
                config,
                deadline,
            ).decode().strip()
            final_alembic = self._run_command(
                compose
                + [
                    "exec",
                    "-T",
                    "postgres",
                    "psql",
                    "-U",
                    "sms_owner",
                    "-d",
                    config.database,
                    "-Atc",
                    "SELECT version_num FROM alembic_version",
                ],
                config,
                deadline,
            ).decode().strip()
            try:
                (
                    final_recovery_crypto_generation_id,
                    final_backup_passphrase_generation_id,
                ) = self._read_generation_ids(config)
            except BaseException:
                self._remaining(deadline)
                raise
            self._remaining(deadline)
            if (
                final_status.strip()
                or final_commit != commit
                or final_alembic != alembic
                or not secrets.compare_digest(
                    final_recovery_crypto_generation_id,
                    recovery_crypto_generation_id,
                )
                or not secrets.compare_digest(
                    final_backup_passphrase_generation_id,
                    backup_passphrase_generation_id,
                )
                or self._sha256(config.environment_file, deadline)
                != environment_sha256
                or self._sha256(environment, deadline) != environment_sha256
            ):
                raise RuntimeError("backup source generation changed during snapshot")

            files = {
                "database": {
                    "name": backup.name,
                    "sha256": self._sha256(backup, deadline),
                    "size": backup.stat().st_size,
                },
                "repository_archive": {
                    "name": archive.name,
                    "sha256": self._sha256(archive, deadline),
                    "size": archive.stat().st_size,
                },
                "environment": {
                    "name": environment.name,
                    "sha256": environment_sha256,
                    "size": environment.stat().st_size,
                },
            }
            self._remaining(deadline)
            manifest = staging / "manifest.json"
            atomic_write_json(
                manifest,
                {
                    "schema_version": 1,
                    "snapshot_id": snapshot_id,
                    "created_at": snapshot_moment.astimezone(UTC).isoformat(),
                    "git_commit": commit,
                    "alembic_version": alembic,
                    "database": config.database,
                    "secrets_included": False,
                    "recovery_crypto_generation_id": recovery_crypto_generation_id,
                    "backup_passphrase_generation_id": backup_passphrase_generation_id,
                    "files": files,
                },
            )
            self._remaining(deadline)
            checksum_lines = [
                f"{self._sha256(staging / str(item['name']), deadline)}  {item['name']}"
                for item in files.values()
            ]
            checksum_lines.append(f"{self._sha256(manifest, deadline)}  {manifest.name}")
            _write_text_0600(staging / "SHA256SUMS", "\n".join(checksum_lines) + "\n")
            fsync_directory(staging)
            durability_barrier("payload_durable", staging)
            self._remaining(deadline)
            operation_id = snapshot_id
            if target is not None:
                atomic_write_json(
                    staging / "operation.json",
                    {
                        "schema_version": 1,
                        "operation_id": operation_id,
                        "snapshot_id": snapshot_id,
                        "phase": "verified",
                    },
                )
                self._write_local_operation(
                    config,
                    operation_id=operation_id,
                    snapshot_id=snapshot_id,
                    phase="intent_created",
                )

            if target is not None:
                try:
                    remote_ownership = self._stage_remote(
                        staging,
                        snapshot_id,
                        target,
                        config,
                        deadline,
                        estimated_bytes,
                    )
                    remote_staged = True
                    self._write_local_operation(
                        config,
                        operation_id=operation_id,
                        snapshot_id=snapshot_id,
                        phase="snapshot_published",
                        ownership=remote_ownership,
                    )
                except BaseException:
                    probed = self._probe_remote_operation(
                        snapshot_id, operation_id, target, config, deadline
                    )
                    if probed["phase"] != "missing":
                        remote_ownership = (
                            "reused_existing"
                            if probed["ownership"] == "reused_existing"
                            else "created"
                        )
                        remote_staged = True
                        self._write_local_operation(
                            config,
                            operation_id=operation_id,
                            snapshot_id=snapshot_id,
                            phase="snapshot_published",
                            ownership=remote_ownership,
                        )
                        raise AmbiguousRemoteCommit from None
                    raise
            snapshot_dir = self._publish_local(config, staging, snapshot_id, deadline)
            staging = None
            if target is not None:
                try:
                    self._commit_remote_current(
                        snapshot_id, target, config, deadline
                    )
                except BaseException:
                    probed = self._probe_remote_operation(
                        snapshot_id, operation_id, target, config, deadline
                    )
                    if probed["current"] != f"snapshots/{snapshot_id}":
                        raise
                self._write_local_operation(
                    config,
                    operation_id=operation_id,
                    snapshot_id=snapshot_id,
                    phase="current_committed",
                    ownership=remote_ownership,
                )
            return SyncResult(snapshot_id, snapshot_dir, target is not None)
        except BaseException as error:
            failure = error
            raise
        finally:
            cleanup_failure: BackupCleanupFailure | None = None
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)
                if staging.exists():
                    cleanup_failure = BackupCleanupFailure()
                    if failure is not None:
                        cleanup_failure.add_note(
                            "backup failed before staging cleanup also failed"
                        )
            if target is not None and snapshot_id is not None:
                try:
                    if (
                        failure is not None
                        and remote_staged
                        and remote_ownership == "created"
                        and not isinstance(failure, AmbiguousRemoteCommit)
                    ):
                        self._rollback_uncommitted_remote_snapshot(
                            snapshot_id, target, config, deadline
                        )
                    else:
                        self._cleanup_remote_incoming(
                            snapshot_id, target, config, deadline
                        )
                except BaseException:
                    if cleanup_failure is None:
                        cleanup_failure = BackupCleanupFailure()
            if lock_fd is not None:
                os.close(lock_fd)
            if cleanup_failure is not None:
                raise cleanup_failure


def _config_from_args(args: argparse.Namespace) -> SyncConfig:
    root = Path(__file__).resolve().parents[2]
    passphrase_value = os.environ.get("BACKUP_PASSPHRASE_FILE", "")
    if not passphrase_value:
        raise ValueError("BACKUP_PASSPHRASE_FILE path is required")
    target = None
    if not args.build_only:
        target = StandbyTarget(
            os.environ.get("STANDBY_HOST", ""),
            os.environ.get("STANDBY_USER", ""),
            os.environ.get("STANDBY_ROOT", ""),
            int(os.environ.get("STANDBY_SSH_PORT", "22")),
        )
    return SyncConfig(
        repository_root=root,
        compose_file=root / "deploy/docker-compose.yml",
        environment_file=Path(args.environment_file),
        output_dir=Path(args.output_dir),
        passphrase_file=Path(passphrase_value),
        database=args.database,
        build_only=args.build_only,
        max_backup_seconds=args.max_backup_seconds,
        target=target,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-only", action="store_true")
    parser.add_argument("--environment-file", default=".env")
    parser.add_argument("--output-dir", default="var/backups/standby-sync")
    parser.add_argument("--database", default="sms")
    parser.add_argument("--max-backup-seconds", type=float, default=14400)
    args = parser.parse_args()
    try:
        result = SyncService(
            CommandRunner(),
            secure_production_git=True,
        ).run(_config_from_args(args))
    except (OSError, RuntimeError, ValueError) as error:
        print(json.dumps({"status": "failed", "error": type(error).__name__}))
        return 1
    print(
        json.dumps(
            {
                "status": "success",
                "snapshot_id": result.snapshot_id,
                "snapshot_dir": str(result.snapshot_dir),
                "transferred": result.transferred,
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
