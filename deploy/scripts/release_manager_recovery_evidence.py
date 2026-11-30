"""灾难恢复快照闭包、缺口围栏、生产库指纹、密钥探针、恢复回执与消费围堵核验 Mixin。"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from release_manager_activation import _ReleaseActivationMixin
from release_manager_contracts import (
    _BOOTSTRAP_CONTAINMENT_SERVICES,
    _MAX_JSON_BYTES,
    _MIGRATION_RE,
    _REPORT_HASH_RE,
    _RUNTIME_SECRETS_TARGET_RE,
    ReleaseManagerError,
    _exact_object,
    _hash_file,
    _parse_json_bytes,
    _parse_utc,
    _read_safe_bytes,
    _reject_duplicate_keys,
    _runtime_attr,
    _safe_id,
    _validate_staging_directory,
)
from release_manager_recovery_cli import (
    _RECOVERY_GAP_FENCE_FIELDS,
    _RECOVERY_RESTORE_RECEIPT_FIELDS,
    _RECOVERY_SNAPSHOT_FIELDS,
    _RECOVERY_SNAPSHOT_FILE_FIELDS,
)
from release_manifest import ReleaseManifest
from release_store import (
    ReleaseState,
    ReleaseStore,
)


class _ReleaseRecoveryEvidenceMixin(_ReleaseActivationMixin):
    """封装灾难恢复证据校验、生产库实时指纹/水位采样与消费面围堵失败记录。"""

    @staticmethod
    def _validate_runtime_secrets_target(value: str) -> str:
        if _RUNTIME_SECRETS_TARGET_RE.fullmatch(value) is None:
            raise ReleaseManagerError("recovery runtime secrets target is invalid")
        return value

    @staticmethod
    def _validate_recovery_evidence_path(path: Path, context: str) -> None:
        os_mod = _runtime_attr("os", os)
        if not path.is_absolute() or path.name in {"", ".", ".."}:
            raise ReleaseManagerError(f"{context} path is invalid")
        _safe_id(path.name, f"{context} filename")
        _validate_staging_directory(path.parent, int(os_mod.geteuid()))

    def _validate_recovery_snapshot(
        self,
        path: Path,
        expected_sha256: str,
        manifest: ReleaseManifest,
    ) -> dict[str, object]:
        """重新校验完整快照闭包，并绑定恢复 commit、schema 与当前 env。"""

        os_mod = _runtime_attr("os", os)
        max_json_bytes = int(_runtime_attr("_MAX_JSON_BYTES", _MAX_JSON_BYTES))
        self._validate_recovery_evidence_path(path, "recovery snapshot manifest")
        if path.name != "manifest.json":
            raise ReleaseManagerError("recovery snapshot manifest filename is invalid")
        expected_sha256 = self._validate_evidence_digest(
            expected_sha256,
            "recovery snapshot manifest",
        )
        raw = _read_safe_bytes(
            path,
            expected_uid=int(os_mod.geteuid()),
            expected_mode=0o600,
            maximum=max_json_bytes,
        )
        if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha256):
            raise ReleaseManagerError("recovery snapshot manifest digest does not match")
        snapshot = _exact_object(
            _parse_json_bytes(raw, "recovery snapshot manifest"),
            _RECOVERY_SNAPSHOT_FIELDS,
            "recovery snapshot manifest",
        )
        if (
            snapshot["schema_version"] != 1
            or snapshot["secrets_included"] is not False
            or snapshot["git_commit"] != manifest.commit
            or snapshot["alembic_version"] != manifest.migration_target
            or snapshot["database"] != "sms"
        ):
            raise ReleaseManagerError("recovery snapshot manifest is not bound")
        snapshot_id = _safe_id(snapshot["snapshot_id"], "recovery snapshot id")
        recovery_crypto_generation_id = _safe_id(
            snapshot["recovery_crypto_generation_id"],
            "recovery crypto generation id",
        )
        backup_passphrase_generation_id = _safe_id(
            snapshot["backup_passphrase_generation_id"],
            "backup passphrase generation id",
        )
        created_at = _parse_utc(snapshot["created_at"], "recovery snapshot created_at")
        now = datetime.now(UTC)
        if created_at > now or (now - created_at).total_seconds() > 35 * 24 * 60 * 60:
            raise ReleaseManagerError("recovery snapshot is future-dated or beyond retention")
        files = _exact_object(
            snapshot["files"],
            frozenset({"database", "repository_archive", "environment"}),
            "recovery snapshot files",
        )
        expected_entries = {"manifest.json", "SHA256SUMS"}
        checksum_lines = {f"{expected_sha256}  manifest.json"}
        verified: dict[str, dict[str, object]] = {}
        try:
            for label in ("database", "repository_archive", "environment"):
                item = _exact_object(
                    files[label],
                    _RECOVERY_SNAPSHOT_FILE_FIELDS,
                    "recovery snapshot file",
                )
                name = _safe_id(item["name"], "recovery snapshot filename")
                if name in expected_entries:
                    raise ReleaseManagerError("recovery snapshot filenames are not unique")
                digest = item["sha256"]
                size = item["size"]
                if (
                    type(digest) is not str
                    or _REPORT_HASH_RE.fullmatch(digest) is None
                    or type(size) is not int
                    or size <= 0
                ):
                    raise ReleaseManagerError("recovery snapshot file metadata is invalid")
                candidate = path.parent / name
                info = candidate.lstat()
                if (
                    stat.S_ISLNK(info.st_mode)
                    or not stat.S_ISREG(info.st_mode)
                    or info.st_uid != int(os_mod.geteuid())
                    or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_size != size
                    or not hmac.compare_digest(_hash_file(candidate), digest)
                ):
                    raise ReleaseManagerError("recovery snapshot file verification failed")
                expected_entries.add(name)
                checksum_lines.add(f"{digest}  {name}")
                verified[label] = {"name": name, "sha256": digest, "size": size}
            checksum_path = path.parent / "SHA256SUMS"
            checksum_info = checksum_path.lstat()
            if (
                stat.S_ISLNK(checksum_info.st_mode)
                or not stat.S_ISREG(checksum_info.st_mode)
                or checksum_info.st_uid != int(os_mod.geteuid())
                or stat.S_IMODE(checksum_info.st_mode) != 0o600
            ):
                raise ReleaseManagerError("recovery snapshot checksum file is unsafe")
            checksum_raw = _read_safe_bytes(
                checksum_path,
                expected_uid=int(os_mod.geteuid()),
                expected_mode=0o600,
                maximum=max_json_bytes,
            )
            try:
                observed_checksum_lines = checksum_raw.decode("ascii").splitlines()
            except UnicodeError as exc:
                raise ReleaseManagerError("recovery snapshot checksum file is invalid") from exc
            if (
                len(observed_checksum_lines) != len(checksum_lines)
                or set(observed_checksum_lines) != checksum_lines
            ):
                raise ReleaseManagerError("recovery snapshot checksum inventory does not match")
            entries = list(os.scandir(path.parent))
            if {entry.name for entry in entries} != expected_entries:
                raise ReleaseManagerError("recovery snapshot is not a closed file set")
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if entry.is_symlink() or not stat.S_ISREG(info.st_mode):
                    raise ReleaseManagerError("recovery snapshot contains an unsafe path")
        except OSError as exc:
            raise ReleaseManagerError("recovery snapshot is unavailable or unsafe") from exc

        environment = verified["environment"]
        if not hmac.compare_digest(
            hashlib.sha256(self._read_environment_bytes()).hexdigest(),
            cast(str, environment["sha256"]),
        ):
            raise ReleaseManagerError("recovery snapshot environment has drifted")
        return {
            "snapshot_id": snapshot_id,
            "created_at": created_at,
            "manifest_sha256": expected_sha256,
            "database_sha256": verified["database"]["sha256"],
            "recovery_crypto_generation_id": recovery_crypto_generation_id,
            "backup_passphrase_generation_id": backup_passphrase_generation_id,
        }

    def _validate_gap_fence_evidence(
        self,
        path: Path,
        expected_sha256: str,
        manifest: ReleaseManifest,
        snapshot: Mapping[str, object],
        recovery_started_at: str,
    ) -> str:
        """验证缺口围栏已双人批准，且未知结果继续禁止自动重发。"""

        os_mod = _runtime_attr("os", os)
        self._validate_recovery_evidence_path(path, "recovery gap-fence evidence")
        expected_sha256 = self._validate_evidence_digest(
            expected_sha256,
            "recovery gap-fence evidence",
        )
        raw = _read_safe_bytes(
            path,
            expected_uid=int(os_mod.geteuid()),
            expected_mode=0o600,
            maximum=int(_runtime_attr("_MAX_JSON_BYTES", _MAX_JSON_BYTES)),
        )
        if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha256):
            raise ReleaseManagerError("recovery gap-fence evidence digest does not match")
        evidence = _exact_object(
            _parse_json_bytes(raw, "recovery gap-fence evidence"),
            _RECOVERY_GAP_FENCE_FIELDS,
            "recovery gap-fence evidence",
        )
        if (
            evidence["schema_version"] != 1
            or evidence["record_type"] != "production_recovery_gap_fence"
            or evidence["status"] != "approved"
            or evidence["snapshot_id"] != snapshot["snapshot_id"]
            or evidence["snapshot_manifest_sha256"] != snapshot["manifest_sha256"]
            or evidence["git_commit"] != manifest.commit
            or evidence["migration_head"] != manifest.migration_target
            or any(
                evidence[field] is not True
                for field in (
                    "old_primary_isolated",
                    "upstream_retries_frozen",
                    "unknown_results_blocked",
                    "automatic_resend_forbidden",
                )
            )
        ):
            raise ReleaseManagerError("recovery gap-fence evidence is not approved and bound")
        reviewers = evidence["approved_by"]
        if type(reviewers) is not list or len(reviewers) != 2:
            raise ReleaseManagerError("recovery gap-fence requires two reviewers")
        validated_reviewers = [
            _safe_id(reviewer, "recovery gap-fence reviewer") for reviewer in reviewers
        ]
        if len(set(validated_reviewers)) != 2:
            raise ReleaseManagerError("recovery gap-fence requires two distinct reviewers")
        counts: list[int] = []
        for field in (
            "upstream_request_count",
            "vendor_accepted_or_sent_count",
            "vendor_not_accepted_count",
            "vendor_unknown_count",
        ):
            value = evidence[field]
            if type(value) is not int or value < 0:
                raise ReleaseManagerError("recovery gap-fence counts are invalid")
            counts.append(value)
        if counts[0] != sum(counts[1:]):
            raise ReleaseManagerError("recovery gap-fence counts do not reconcile")
        started = _parse_utc(evidence["window_started_at"], "gap-fence window start")
        ended = _parse_utc(evidence["window_ended_at"], "gap-fence window end")
        approved = _parse_utc(evidence["approved_at"], "gap-fence approval")
        recovery_started = _parse_utc(
            recovery_started_at,
            "recovery started_at",
        )
        now = datetime.now(UTC)
        if (
            started != snapshot["created_at"]
            or not started <= ended <= approved <= now
            or (ended - started).total_seconds() > 24 * 60 * 60
            or approved < recovery_started
        ):
            raise ReleaseManagerError("recovery gap-fence timestamps are not bound")
        return expected_sha256

    def _recovery_live_database_fingerprint(self) -> str:
        """读取无 PII 的生产库身份与事实表水位，绑定实际恢复库而非文件声明。"""

        query = (
            "SELECT json_build_object("
            "'database',current_database(),"
            "'database_oid',(SELECT oid::text FROM pg_database WHERE datname=current_database()),"
            "'migration_head',(SELECT version_num FROM alembic_version),"
            "'batch_rows',(SELECT count(*) FROM sms_batch),"
            "'chunk_rows',(SELECT count(*) FROM sms_chunk),"
            "'outbox_rows',(SELECT count(*) FROM outbox_event),"
            "'max_batch_id',COALESCE((SELECT max(id) FROM sms_batch),0),"
            "'max_chunk_id',COALESCE((SELECT max(id) FROM sms_chunk),0)"
            ")::text"
        )
        probe = (
            "exec psql --no-psqlrc --set=ON_ERROR_STOP=1 --tuples-only --no-align "
            '--username "$POSTGRES_USER" --dbname "$POSTGRES_DB" '
            f'--command "{query}"'
        )
        raw = self._line(
            self._run(
                self._compose() + ["exec", "-T", "postgres", "sh", "-ec", probe],
                "recovery live database fingerprint",
            ),
            "recovery live database fingerprint",
        )
        try:
            value = json.loads(raw, object_pairs_hook=_reject_duplicate_keys)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ReleaseManagerError("recovery live database fingerprint is invalid") from exc
        fields = frozenset(
            {
                "database",
                "database_oid",
                "migration_head",
                "batch_rows",
                "chunk_rows",
                "outbox_rows",
                "max_batch_id",
                "max_chunk_id",
            }
        )
        fingerprint = _exact_object(value, fields, "recovery live database fingerprint")
        if (
            fingerprint["database"] != "sms"
            or type(fingerprint["database_oid"]) is not str
            or not fingerprint["database_oid"].isdigit()
            or type(fingerprint["migration_head"]) is not str
            or _MIGRATION_RE.fullmatch(fingerprint["migration_head"]) is None
            or any(
                type(fingerprint[field]) is not int or fingerprint[field] < 0
                for field in fields - {"database", "database_oid", "migration_head"}
            )
        ):
            raise ReleaseManagerError("recovery live database fingerprint is invalid")
        canonical = json.dumps(fingerprint, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(canonical).hexdigest()

    def _recovery_crypto_probe(self) -> tuple[str, str]:
        """用当前绑定密钥包只读验证审计 key 与历史密文，输出仅含计数。"""

        result = self._run(
            self._compose()
            + [
                "run",
                "--rm",
                "--no-deps",
                "migrate",
                "python",
                "-m",
                "scripts_support.recovery_crypto_probe",
            ],
            "recovery crypto generation probe",
        )
        if len(result.stdout.encode()) > 8192:
            raise ReleaseManagerError("recovery crypto probe result is invalid")
        try:
            value = json.loads(result.stdout, object_pairs_hook=_reject_duplicate_keys)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ReleaseManagerError("recovery crypto probe result is invalid") from exc
        status = self._validate_restore_crypto_probe_receipt(
            value,
            "recovery crypto probe",
        )
        canonical = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        return status, hashlib.sha256(canonical).hexdigest()

    def _validate_recovery_restore_receipt(
        self,
        path: Path,
        expected_sha256: str,
        manifest: ReleaseManifest,
        snapshot: Mapping[str, object],
        live_fingerprint_sha256: str,
        crypto_probe_status: str,
        crypto_probe_sha256: str,
        recovery_started_at: str,
    ) -> str:
        """验证人工批准的实际恢复回执与机器读取的生产库指纹完全一致。"""

        os_mod = _runtime_attr("os", os)
        self._validate_recovery_evidence_path(path, "recovery restore receipt")
        expected_sha256 = self._validate_evidence_digest(
            expected_sha256,
            "recovery restore receipt",
        )
        raw = _read_safe_bytes(
            path,
            expected_uid=int(os_mod.geteuid()),
            expected_mode=0o600,
            maximum=int(_runtime_attr("_MAX_JSON_BYTES", _MAX_JSON_BYTES)),
        )
        if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha256):
            raise ReleaseManagerError("recovery restore receipt digest does not match")
        receipt = _exact_object(
            _parse_json_bytes(raw, "recovery restore receipt"),
            _RECOVERY_RESTORE_RECEIPT_FIELDS,
            "recovery restore receipt",
        )
        if (
            receipt["schema_version"] != 1
            or receipt["record_type"] != "production_recovery_restore_receipt"
            or receipt["status"] != "approved"
            or receipt["snapshot_id"] != snapshot["snapshot_id"]
            or receipt["snapshot_manifest_sha256"] != snapshot["manifest_sha256"]
            or receipt["snapshot_database_sha256"] != snapshot["database_sha256"]
            or receipt["git_commit"] != manifest.commit
            or receipt["migration_head"] != manifest.migration_target
            or receipt["database"] != "sms"
            or receipt["recovery_crypto_generation_id"] != snapshot["recovery_crypto_generation_id"]
            or receipt["backup_passphrase_generation_id"]
            != snapshot["backup_passphrase_generation_id"]
            or type(receipt["live_database_fingerprint_sha256"]) is not str
            or not hmac.compare_digest(
                receipt["live_database_fingerprint_sha256"],
                live_fingerprint_sha256,
            )
            or receipt["crypto_probe_status"] != crypto_probe_status
            or type(receipt["crypto_probe_sha256"]) is not str
            or not hmac.compare_digest(
                receipt["crypto_probe_sha256"],
                crypto_probe_sha256,
            )
        ):
            raise ReleaseManagerError("recovery restore receipt is not approved and bound")
        reviewers = receipt["approved_by"]
        if type(reviewers) is not list or len(reviewers) != 2:
            raise ReleaseManagerError("recovery restore receipt requires two reviewers")
        reviewers = [_safe_id(item, "recovery restore reviewer") for item in reviewers]
        if len(set(reviewers)) != 2:
            raise ReleaseManagerError("recovery restore receipt requires distinct reviewers")
        restored_at = _parse_utc(receipt["restored_at"], "recovery restored_at")
        approved_at = _parse_utc(receipt["approved_at"], "recovery restore approved_at")
        recovery_started = _parse_utc(
            recovery_started_at,
            "recovery started_at",
        )
        now = datetime.now(UTC)
        snapshot_created_at = cast(datetime, snapshot["created_at"])
        if (
            not snapshot_created_at <= restored_at <= approved_at <= now
            or restored_at < recovery_started
        ):
            raise ReleaseManagerError("recovery restore receipt timestamps are invalid")
        return expected_sha256

    def _assert_recovery_services_stopped(self, services: Sequence[str]) -> None:
        compose = self._compose()
        for service in services:
            if service not in _BOOTSTRAP_CONTAINMENT_SERVICES:
                raise ReleaseManagerError("recovery containment selection is invalid")
            observed = self.runner.run(compose + ["ps", "-q", service], cwd=self.root)
            if observed.returncode != 0 or observed.stdout.strip():
                raise ReleaseManagerError("recovery consumer and outbound fence is not closed")

    def _assert_recovery_consumers_stopped(self) -> None:
        self._assert_recovery_services_stopped(_BOOTSTRAP_CONTAINMENT_SERVICES)

    def _contain_recovery_consumers(self) -> None:
        compose = self._compose()
        self._run(
            compose + ["stop", *_BOOTSTRAP_CONTAINMENT_SERVICES],
            "production recovery consumer containment",
        )
        self._assert_recovery_consumers_stopped()

    def _record_recovery_failure(
        self,
        state: Mapping[str, object],
        exc: Exception,
        *,
        store: ReleaseStore | None = None,
    ) -> ReleaseManagerError:
        """任何已建围栏后的异常都先围堵并持久化可读失败状态。"""

        containment_error: Exception | None = None
        try:
            self._contain_recovery_consumers()
        except Exception as failure:
            containment_error = failure
        store_state: object = None
        if store is not None:
            with suppress(Exception):
                store_state = store.read_state().get("state")
            if store_state == ReleaseState.ACTIVATING.value:
                with suppress(Exception):
                    store.transition(
                        ReleaseState.ACTIVATING,
                        ReleaseState.RECOVERY_REQUIRED,
                        recovery_failure_type=type(exc).__name__,
                    )
        critical = (
            containment_error is not None
            or store_state in {ReleaseState.ACTIVATING.value, ReleaseState.SUCCEEDED.value}
            or state.get("status") == "succeeded"
        )
        with suppress(Exception):
            self._checkpoint_recovery_state(
                state,
                status="recovery_required" if critical else "failed",
                phase="failed",
                failure_type=(
                    "RecoveryContainmentFailed"
                    if containment_error is not None
                    else type(exc).__name__
                ),
            )
        if containment_error is not None:
            return ReleaseManagerError("recovery containment failed; recovery_required")
        if isinstance(exc, ReleaseManagerError):
            return exc
        return ReleaseManagerError("recovery operation failed")

    def _recovery_watermark(self) -> dict[str, object]:
        """在消费面停止时读取不含 PII 的发送/outbox 稳定水位。"""

        query = (
            "SELECT json_build_object("
            "'batch_queued',(SELECT count(*) FROM sms_batch WHERE status='queued'),"
            "'batch_sending',(SELECT count(*) FROM sms_batch WHERE status='sending'),"
            "'chunk_pending',(SELECT count(*) FROM sms_chunk WHERE status='pending'),"
            "'submitting',(SELECT count(*) FROM sms_chunk WHERE status='submitting'),"
            "'retrying',(SELECT count(*) FROM sms_chunk WHERE status='retrying'),"
            "'submitted',(SELECT count(*) FROM sms_chunk WHERE status='submitted'),"
            "'uncertain',(SELECT count(*) FROM sms_chunk WHERE status='uncertain'),"
            "'max_chunk_id',COALESCE((SELECT max(id) FROM sms_chunk),0),"
            "'outbox_pending',(SELECT count(*) FROM outbox_event WHERE state='pending'),"
            "'outbox_leased',(SELECT count(*) FROM outbox_event WHERE state='leased'),"
            "'outbox_processing',(SELECT count(*) FROM outbox_event WHERE state='processing'),"
            "'max_outbox_created_at',COALESCE("
            "(SELECT max(created_at)::text FROM outbox_event),'')"
            ")::text"
        )
        probe = (
            "exec psql --no-psqlrc --set=ON_ERROR_STOP=1 --tuples-only --no-align "
            '--username "$POSTGRES_USER" --dbname "$POSTGRES_DB" '
            f'--command "{query}"'
        )
        raw = self._line(
            self._run(
                self._compose() + ["exec", "-T", "postgres", "sh", "-ec", probe],
                "recovery stable watermark observation",
            ),
            "recovery stable watermark observation",
        )
        try:
            value = json.loads(raw, object_pairs_hook=_reject_duplicate_keys)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ReleaseManagerError("recovery stable watermark is invalid") from exc
        fields = frozenset(
            {
                "submitting",
                "retrying",
                "submitted",
                "uncertain",
                "batch_queued",
                "batch_sending",
                "chunk_pending",
                "max_chunk_id",
                "outbox_pending",
                "outbox_leased",
                "outbox_processing",
                "max_outbox_created_at",
            }
        )
        watermark = _exact_object(value, fields, "recovery stable watermark")
        for field in fields - {"max_outbox_created_at"}:
            if type(watermark[field]) is not int or watermark[field] < 0:
                raise ReleaseManagerError("recovery stable watermark is invalid")
        if type(watermark["max_outbox_created_at"]) is not str:
            raise ReleaseManagerError("recovery stable watermark is invalid")
        in_flight_fields = (
            "submitting",
            "retrying",
            "outbox_leased",
            "outbox_processing",
        )
        if any(watermark[field] != 0 for field in in_flight_fields):
            raise ReleaseManagerError("recovery runtime has in-flight sending work")
        return cast(dict[str, object], watermark)

    def _stored_recovery_watermark(
        self,
        store: ReleaseStore,
        expected_sha256: str,
    ) -> dict[str, object]:
        os_mod = _runtime_attr("os", os)
        raw = _read_safe_bytes(
            store.release_dir / "artifacts" / "recovery-watermark.json",
            expected_uid=int(os_mod.geteuid()),
            expected_mode=0o600,
            maximum=int(_runtime_attr("_MAX_JSON_BYTES", _MAX_JSON_BYTES)),
        )
        if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha256):
            raise ReleaseManagerError("stored recovery watermark receipt has drifted")
        receipt = _exact_object(
            _parse_json_bytes(raw, "recovery watermark receipt"),
            frozenset({"schema_version", "captured_at", "values"}),
            "recovery watermark receipt",
        )
        if receipt["schema_version"] != 1:
            raise ReleaseManagerError("stored recovery watermark receipt is invalid")
        _parse_utc(receipt["captured_at"], "recovery watermark captured_at")
        if type(receipt["values"]) is not dict:
            raise ReleaseManagerError("stored recovery watermark receipt is invalid")
        return cast(dict[str, object], receipt["values"])
