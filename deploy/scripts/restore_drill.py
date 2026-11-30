#!/usr/bin/env python3
"""把冷备快照恢复到隔离数据库并生成无 PII 的工程预算报告。"""

from __future__ import annotations

import argparse
import json
import math
import os as os
import secrets
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import restore_drill_contracts as _contracts  # noqa: E402
from failover_common import (  # noqa: E402
    BACKUP_PASSPHRASE_GENERATION_ID_FILE,
    RECOVERY_CRYPTO_GENERATION_ID_FILE,
    CommandFailure,
    CommandRunner,
    DeadlineExceeded,
    atomic_write_json,
    read_root_generation_id_file,
    validate_drill_database,
    validate_generation_id,
    validate_passphrase_file,
    validate_snapshot_bundle,
)
from restore_drill_contracts import (  # noqa: E402
    CLEANUP_TIMEOUT_SECONDS,
    CRYPTO_PROBE_COUNT_FIELDS,
    CRYPTO_PROBE_COVERAGE_FIELDS,
    CRYPTO_PROBE_COVERAGE_VALUE_FIELDS,
    CRYPTO_PROBE_FIELDS,
    PREPRODUCTION_MARKER,
    PREPRODUCTION_MARKER_CONTENT,
    RestoreCleanupFailure,
    RestoreCommandFailure,
    RestoreConfig,
    RestoreResult,
    Runner,
    utc_now,
)

__all__ = [
    "BACKUP_PASSPHRASE_GENERATION_ID_FILE",
    "CLEANUP_TIMEOUT_SECONDS",
    "CRYPTO_PROBE_COUNT_FIELDS",
    "CRYPTO_PROBE_COVERAGE_FIELDS",
    "CRYPTO_PROBE_COVERAGE_VALUE_FIELDS",
    "CRYPTO_PROBE_FIELDS",
    "PREPRODUCTION_MARKER",
    "PREPRODUCTION_MARKER_CONTENT",
    "RECOVERY_CRYPTO_GENERATION_ID_FILE",
    "CommandFailure",
    "CommandRunner",
    "DeadlineExceeded",
    "RestoreCleanupFailure",
    "RestoreCommandFailure",
    "RestoreConfig",
    "RestoreResult",
    "RestoreService",
    "Runner",
    "atomic_write_json",
    "main",
    "read_root_generation_id_file",
    "utc_now",
    "validate_drill_database",
    "validate_generation_id",
    "validate_passphrase_file",
    "validate_snapshot_bundle",
]

_decode_single = _contracts._decode_single
_manifest = _contracts._manifest
_parse_counts = _contracts._parse_counts
_parse_crypto_probe = _contracts._parse_crypto_probe
_validate_preproduction_marker = _contracts._validate_preproduction_marker


class RestoreService:
    """只恢复到 sms_drill_*，校验后默认立即销毁演练库。"""

    def __init__(
        self,
        runner: Runner,
        *,
        clock: Callable[[], datetime] = utc_now,
        timer: Callable[[], float] = time.monotonic,
        suffix: Callable[[], str] = lambda: secrets.token_hex(2),
        generation_reader: Callable[[Path], str] = read_root_generation_id_file,
    ) -> None:
        self.runner = runner
        self.clock = clock
        self.timer = timer
        self.suffix = suffix
        self.generation_reader = generation_reader

    @staticmethod
    def _compose(config: RestoreConfig) -> list[str]:
        return [
            "docker",
            "compose",
            "--env-file",
            str(config.environment_file),
            "-f",
            str(config.compose_file),
        ]

    @staticmethod
    def _query(compose: list[str], database: str, sql: str) -> list[str]:
        return compose + [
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
            database,
            "-Atc",
            sql,
        ]

    def _remaining(self, deadline: float) -> float:
        remaining = deadline - self.timer()
        if not math.isfinite(remaining) or remaining <= 0:
            raise DeadlineExceeded
        return remaining

    def _run_command(
        self,
        command: Sequence[str],
        config: RestoreConfig,
        deadline: float,
    ) -> bytes:
        try:
            output = self.runner.run(
                command,
                cwd=config.repository_root,
                timeout=self._remaining(deadline),
            )
        except CommandFailure:
            self._remaining(deadline)
            raise RestoreCommandFailure from None
        except BaseException:
            self._remaining(deadline)
            raise
        self._remaining(deadline)
        return output

    def _restore_pipeline(
        self,
        producer: Sequence[str],
        consumer: Sequence[str],
        config: RestoreConfig,
        deadline: float,
    ) -> bytes:
        try:
            output = self.runner.pipeline_from_file(
                producer,
                consumer,
                config.backup_file,
                cwd=config.repository_root,
                timeout=self._remaining(deadline),
            )
        except CommandFailure:
            self._remaining(deadline)
            raise RestoreCommandFailure from None
        except BaseException:
            self._remaining(deadline)
            raise
        self._remaining(deadline)
        return output

    def _validate_config(
        self,
        config: RestoreConfig,
        now: datetime,
        deadline: float,
    ) -> tuple[Path, dict[str, Any]]:
        self._remaining(deadline)
        try:
            root = config.repository_root.resolve(strict=True)
            compose_available = config.compose_file.is_file()
        except BaseException:
            self._remaining(deadline)
            raise
        self._remaining(deadline)
        if not compose_available:
            raise ValueError("compose file unavailable")
        if config.keep and not config.drill_environment:
            raise ValueError("--keep requires DRILL_ENV=1")
        try:
            passphrase = validate_passphrase_file(config.passphrase_file, root)
        except BaseException:
            self._remaining(deadline)
            raise
        self._remaining(deadline)
        manifest = _manifest(
            config,
            now=now,
            deadline=deadline,
            timer=self.timer,
        )
        if (
            config.recovery_crypto_generation_id_file
            != RECOVERY_CRYPTO_GENERATION_ID_FILE
            or config.backup_passphrase_generation_id_file
            != BACKUP_PASSPHRASE_GENERATION_ID_FILE
        ):
            raise ValueError("generation id file paths are fixed")
        try:
            recovery_crypto_generation_id = validate_generation_id(
                self.generation_reader(config.recovery_crypto_generation_id_file)
            )
            backup_passphrase_generation_id = validate_generation_id(
                self.generation_reader(config.backup_passphrase_generation_id_file)
            )
        except BaseException:
            self._remaining(deadline)
            raise
        if (
            not secrets.compare_digest(
                recovery_crypto_generation_id,
                str(manifest["recovery_crypto_generation_id"]),
            )
            or not secrets.compare_digest(
                backup_passphrase_generation_id,
                str(manifest["backup_passphrase_generation_id"]),
            )
        ):
            raise ValueError("restore host generation binding does not match snapshot")
        self._remaining(deadline)
        return passphrase, manifest

    def run(self, config: RestoreConfig) -> RestoreResult:
        started = self.timer()
        if not math.isfinite(started):
            raise ValueError("invalid monotonic clock")
        if not math.isfinite(config.max_restore_seconds) or config.max_restore_seconds <= 0:
            raise ValueError("max restore seconds must be a positive finite value")
        deadline = started + config.max_restore_seconds
        try:
            moment = self.clock()
        except BaseException:
            self._remaining(deadline)
            raise
        self._remaining(deadline)
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError("drill clock must be timezone-aware")
        passphrase, manifest = self._validate_config(config, moment, deadline)
        try:
            suffix = self.suffix()
        except BaseException:
            self._remaining(deadline)
            raise
        self._remaining(deadline)
        database = validate_drill_database(
            f"sms_drill_{moment.astimezone(UTC):%Y%m%d%H%M%S}_{suffix}"
        )
        self._remaining(deadline)
        compose = self._compose(config)
        stale_count = _decode_single(
            self._run_command(
                self._query(
                    compose,
                    "postgres",
                    "SELECT count(*) FROM pg_database "
                    "WHERE datname ~ '^sms_drill_'",
                ),
                config,
                deadline,
            ),
            "stale drill database count",
        )
        if not stale_count.isdecimal():
            raise ValueError("invalid stale drill database check result")
        if int(stale_count) != 0:
            raise ValueError("stale drill database exists; manual cleanup required")

        creation_attempted = False
        failure: BaseException | None = None
        started_at = moment.astimezone(UTC)
        try:
            creation_attempted = True
            self._run_command(
                compose
                + [
                    "exec",
                    "-T",
                    "postgres",
                    "createdb",
                    "-U",
                    "sms_owner",
                    "-T",
                    "template0",
                    database,
                ],
                config,
                deadline,
            )
            self._restore_pipeline(
                [
                    "openssl",
                    "enc",
                    "-d",
                    "-aes-256-cbc",
                    "-pbkdf2",
                    "-iter",
                    "600000",
                    "-pass",
                    f"file:{passphrase}",
                ],
                compose
                + [
                    "exec",
                    "-T",
                    "postgres",
                    "pg_restore",
                    "-U",
                    "sms_owner",
                    "-d",
                    database,
                    "--no-owner",
                    "--exit-on-error",
                ],
                config,
                deadline,
            )
            before_migration = _decode_single(
                self._run_command(
                    self._query(
                        compose,
                        database,
                        "SELECT version_num FROM alembic_version",
                    ),
                    config,
                    deadline,
                ),
                "restored Alembic version",
            )
            if before_migration != manifest["alembic_version"]:
                raise ValueError("restored Alembic version does not match manifest")
            pre_migration_crypto_receipt = _parse_crypto_probe(
                self._run_command(
                    compose
                    + [
                        "run",
                        "--rm",
                        "--no-deps",
                        "-e",
                        f"DB_NAME={database}",
                        "migrate",
                        "python",
                        "-m",
                        "scripts_support.recovery_crypto_probe",
                    ],
                    config,
                    deadline,
                )
            )
            self._run_command(
                compose + ["run", "--rm", "-e", f"DB_NAME={database}", "migrate"],
                config,
                deadline,
            )
            post_migration_crypto_receipt = _parse_crypto_probe(
                self._run_command(
                    compose
                    + [
                        "run",
                        "--rm",
                        "--no-deps",
                        "-e",
                        f"DB_NAME={database}",
                        "migrate",
                        "python",
                        "-m",
                        "scripts_support.recovery_crypto_probe",
                    ],
                    config,
                    deadline,
                )
            )
            alembic_version = _decode_single(
                self._run_command(
                    self._query(
                        compose,
                        database,
                        "SELECT version_num FROM alembic_version",
                    ),
                    config,
                    deadline,
                ),
                "migrated Alembic version",
            )
            counts = _parse_counts(
                self._run_command(
                    self._query(
                        compose,
                        database,
                        "SELECT 'sms_batch=' || count(*) FROM sms_batch UNION ALL "
                        "SELECT 'sms_message=' || count(*) FROM sms_message UNION ALL "
                        "SELECT 'audit_log=' || count(*) FROM audit_log UNION ALL "
                        "SELECT 'raw_vendor_log=' || count(*) FROM raw_vendor_log",
                    ),
                    config,
                    deadline,
                )
            )
            structure = _decode_single(
                self._run_command(
                    self._query(
                        compose,
                        database,
                        "SELECT "
                        "(to_regclass('public.sms_batch') IS NOT NULL)::text || '|' || "
                        "(to_regclass('public.sms_message') IS NOT NULL)::text || '|' || "
                        "(to_regclass('public.audit_log') IS NOT NULL)::text || '|' || "
                        "(SELECT count(*)::text FROM information_schema.columns "
                        "WHERE table_schema='public' AND "
                        "(table_name,column_name) IN "
                        "(('sms_batch','batch_no'),('sms_batch','status'),"
                        "('sms_message','phone_enc'),('sms_message','phone_hmac'),"
                        "('sms_message','phone_mask'),('sms_message','key_version')))",
                    ),
                    config,
                    deadline,
                ),
                "restored table structure",
            )
            if structure != "true|true|true|6":
                raise ValueError("restored business table structure is incomplete")
            privilege_lines = self._run_command(
                self._query(
                    compose,
                    database,
                    "SELECT count(*)::text || '|' || "
                    "bool_and(NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole "
                    "AND NOT rolreplication AND NOT rolinherit)::text "
                    "FROM pg_roles WHERE rolname IN "
                    "('sms_auth','sms_accept','sms_send','sms_callback',"
                    "'sms_export','sms_scheduler','sms_metrics'); "
                    "SELECT bool_and(has_table_privilege(rolname,'audit_log','INSERT') "
                    "AND NOT has_table_privilege(rolname,'audit_log','UPDATE') "
                    "AND NOT has_table_privilege(rolname,'audit_log','DELETE') "
                    "AND NOT has_table_privilege(rolname,'audit_log','TRUNCATE'))::text "
                    "FROM pg_roles WHERE rolname IN "
                    "('sms_auth','sms_accept','sms_send','sms_callback',"
                    "'sms_export','sms_scheduler'); "
                    "SELECT (NOT rolcanlogin)::text || '|' || "
                    "(NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants "
                    "WHERE grantee='sms_app'))::text "
                    "FROM pg_roles WHERE rolname='sms_app'",
                ),
                config,
                deadline,
            ).decode("utf-8", errors="strict").splitlines()
            if privilege_lines != ["7|true", "true", "true|true"]:
                raise ValueError("runtime role or audit_log privileges are unsafe")
            runtime_read = _decode_single(
                self._run_command(
                    self._query(
                        compose,
                        database,
                        "SET ROLE sms_accept; "
                        "SELECT CASE WHEN current_user='sms_accept' AND count(*) >= 0 "
                        "THEN 'ok' ELSE 'failed' END FROM sms_batch; "
                        "RESET ROLE",
                    ),
                    config,
                    deadline,
                ),
                "runtime business read",
            )
            if runtime_read != "ok":
                raise ValueError("runtime role cannot perform a basic business read")
            if (
                pre_migration_crypto_receipt["counts"]["sms_message_rows"]
                != counts["sms_message"]
                or post_migration_crypto_receipt["counts"]["sms_message_rows"]
                != counts["sms_message"]
            ):
                raise ValueError("recovery crypto probe count does not match restore")
        except BaseException as error:
            failure = error
            raise
        finally:
            if creation_attempted and not config.keep:
                try:
                    self.runner.run(
                        compose
                        + [
                            "exec",
                            "-T",
                            "postgres",
                            "dropdb",
                            "-U",
                            "sms_owner",
                            "--if-exists",
                            "--force",
                            database,
                        ],
                        cwd=config.repository_root,
                        timeout=CLEANUP_TIMEOUT_SECONDS,
                    )
                except BaseException as cleanup_error:
                    cleanup_failure = RestoreCleanupFailure()
                    if failure is not None:
                        cleanup_failure.add_note(
                            "restore failed before bounded cleanup also failed"
                        )
                    raise cleanup_failure from cleanup_error

        remaining = self._remaining(deadline)
        elapsed = round(config.max_restore_seconds - remaining, 3)
        try:
            finished_at = self.clock()
        except BaseException:
            self._remaining(deadline)
            raise
        self._remaining(deadline)
        if finished_at.tzinfo is None or finished_at.utcoffset() is None:
            raise ValueError("drill clock must be timezone-aware")
        report: dict[str, Any] = {
            "schema_version": 2,
            "status": "success",
            "metric_scope": "database_restore",
            "business_rto_evidence": False,
            "snapshot_id": manifest["snapshot_id"],
            "git_commit": manifest["git_commit"],
            "database": database,
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.astimezone(UTC).isoformat(),
            "restore_seconds": elapsed,
            "restore_budget_seconds": config.max_restore_seconds,
            "within_restore_budget": True,
            "recovery_crypto_generation_id": manifest[
                "recovery_crypto_generation_id"
            ],
            "backup_passphrase_generation_id": manifest[
                "backup_passphrase_generation_id"
            ],
            "checks": {
                "alembic_version": alembic_version,
                "role_flags": privilege_lines[0],
                "audit_privileges": privilege_lines[1],
                "crypto_generation_binding": "matched_host_generation_ids",
                "historical_ciphertext_validation": pre_migration_crypto_receipt[
                    "status"
                ],
                "pre_migration_crypto_validation": pre_migration_crypto_receipt[
                    "status"
                ],
                "post_migration_crypto_validation": post_migration_crypto_receipt[
                    "status"
                ],
            },
            "crypto_probe_receipts": {
                "pre_migration": pre_migration_crypto_receipt,
                "post_migration": post_migration_crypto_receipt,
            },
            "table_counts": counts,
        }
        self._remaining(deadline)
        try:
            atomic_write_json(config.report_file, report)
        except BaseException:
            try:
                self._remaining(deadline)
            except DeadlineExceeded:
                config.report_file.unlink(missing_ok=True)
                raise
            raise
        try:
            self._remaining(deadline)
        except DeadlineExceeded:
            config.report_file.unlink(missing_ok=True)
            raise
        return RestoreResult(database, elapsed, True)


def _config_from_args(args: argparse.Namespace) -> RestoreConfig:
    root = Path(__file__).resolve().parents[2]
    passphrase_value = os.environ.get("BACKUP_PASSPHRASE_FILE", "")
    if not passphrase_value:
        raise ValueError("BACKUP_PASSPHRASE_FILE path is required")
    drill_environment = os.environ.get("DRILL_ENV") == "1"
    if not drill_environment:
        raise ValueError("direct restore requires DRILL_ENV=1")
    _validate_preproduction_marker()
    return RestoreConfig(
        repository_root=root,
        compose_file=root / "deploy/docker-compose.yml",
        environment_file=root / ".env",
        backup_file=Path(args.backup),
        manifest_file=Path(args.manifest),
        passphrase_file=Path(passphrase_value),
        report_file=Path(args.report),
        keep=args.keep,
        drill_environment=drill_environment,
        max_restore_seconds=args.max_restore_seconds,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--report", type=Path, default=Path("drill-report.json"))
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--max-restore-seconds", type=float, default=43200)
    args = parser.parse_args()
    try:
        result = RestoreService(CommandRunner()).run(_config_from_args(args))
    except BaseException as error:
        if isinstance(error, DeadlineExceeded):
            error_type = "deadline_exceeded"
        elif isinstance(error, RestoreCleanupFailure):
            error_type = "cleanup_failed"
        else:
            error_type = "restore_failed"
        print(
            json.dumps(
                {"status": "failed", "error_type": error_type},
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )
        return 1
    print(
        json.dumps(
            {
                "database": result.database,
                "restore_seconds": result.restore_seconds,
                "within_restore_budget": result.within_restore_budget,
            },
            ensure_ascii=False,
        )
    )
    return 0 if result.within_restore_budget else 2


if __name__ == "__main__":
    raise SystemExit(main())
