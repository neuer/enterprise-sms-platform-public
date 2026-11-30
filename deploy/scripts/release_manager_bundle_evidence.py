"""发布门禁报告、control-smoke 隔离身份、数据镜像与备份恢复变更证据核验 Mixin。"""

from __future__ import annotations

import hmac
import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from release_manager_bundle_trust import _ReleaseBundleTrustMixin
from release_manager_contracts import (
    _APP_VERSION_RE,
    _CONTROL_SMOKE_PURPOSE,
    _DRILL_DATABASE_RE,
    _IMAGE_NAMES,
    _POSTGRES_NORMALIZED_VERSION_RE,
    _PRODUCTION_RELEASE_ROOT,
    _REDIS_NORMALIZED_VERSION_RE,
    _REPO_DIGEST_RE,
    _REPORT_HASH_RE,
    _RUNTIME_ROOT_NAME,
    _SAFE_ID_RE,
    _SMOKE_PARENT_RE,
    _WORKFLOW_REPOSITORY_RE,
    ReleaseManagerError,
    _bound_evidence_metadata,
    _exact_object,
    _hash_file,
    _parse_utc,
    _read_bound_json,
    _read_json,
    _runtime_attr,
    _safe_id,
)
from release_manifest import (
    OFFLINE_IMAGE_SOURCE,
    ReleaseManifest,
    release_evidence_ref,
)

_RELEASE_REPORT_FIELDS = frozenset(
    {
        "schema_version",
        "gate_type",
        "candidate_commit",
        "source",
        "generated_at",
        "trivy_image",
        "images",
        "promotion_source",
        "passed",
    }
)
_RELEASE_SOURCE_FIELDS = frozenset(
    {
        "app_version",
        "git_sha",
        "schema_revision",
        "openapi_sha256",
        "workflow_repository",
        "workflow_run_id",
        "workflow_run_attempt",
        "sbom_sha256",
    }
)
_RELEASE_IMAGE_FIELDS = frozenset(
    {"ref", "image_id", "repo_digests", "scan_report_sha256", "scan_passed"}
)
_PROMOTION_SOURCE_FIELDS = frozenset({"report_sha256", "candidate_commit", "source", "images"})
_PROMOTION_IMAGE_FIELDS = frozenset({"ref", "image_id", "scan_report_sha256"})
_CONTROL_SMOKE_REPORT_FIELDS = frozenset(
    {
        "schema_version",
        "gate_type",
        "candidate_commit",
        "generated_at",
        "purpose",
        "scan_performed",
        "authorized_for_control_smoke",
        "images",
    }
)
_CONTROL_SMOKE_IMAGE_FIELDS = frozenset({"ref", "image_id", "platform"})
_DATA_REPORT_FIELDS = frozenset(
    {
        "schema_version",
        "gate_type",
        "candidate_commit",
        "generated_at",
        "images",
        "checks",
        "passed",
    }
)
_DATA_IMAGE_FIELDS = frozenset({"ref", "image_id", "platform", "version", "major"})
_DATA_CHECK_FIELDS = frozenset(
    {
        "postgres_role_constraints",
        "postgres_restart_persistence",
        "redis_aof_restart_persistence",
    }
)
_CHANGE_FIELDS = frozenset(
    {
        "schema_version",
        "record_type",
        "change_id",
        "release_id",
        "target_commit",
        "target_postgres_image_id",
        "approval",
        "restore",
    }
)
_APPROVAL_FIELDS = frozenset({"status", "approved_by", "approved_at"})
_RESTORE_BINDING_FIELDS = frozenset({"snapshot_id", "report_sha256"})
_RESTORE_REPORT_FIELDS = frozenset(
    {
        "schema_version",
        "status",
        "metric_scope",
        "business_rto_evidence",
        "snapshot_id",
        "recovery_crypto_generation_id",
        "backup_passphrase_generation_id",
        "git_commit",
        "database",
        "started_at",
        "finished_at",
        "restore_seconds",
        "restore_budget_seconds",
        "within_restore_budget",
        "checks",
        "crypto_probe_receipts",
        "table_counts",
    }
)
_RESTORE_CHECK_FIELDS = frozenset(
    {
        "alembic_version",
        "role_flags",
        "audit_privileges",
        "crypto_generation_binding",
        "historical_ciphertext_validation",
        "pre_migration_crypto_validation",
        "post_migration_crypto_validation",
    }
)
_TABLE_COUNT_FIELDS = frozenset({"sms_batch", "audit_log", "raw_vendor_log", "sms_message"})
_RESTORE_CRYPTO_PROBE_FIELDS = frozenset({"schema_version", "status", "counts", "coverage"})
_RESTORE_CRYPTO_PROBE_COUNT_FIELDS = frozenset(
    {
        "audit_context_keys",
        "encrypted_columns",
        "encrypted_rows",
        "ciphertext_samples_verified",
        "key_version_columns",
        "referenced_key_versions",
        "sms_message_rows",
    }
)
_RESTORE_CRYPTO_PROBE_COVERAGE_FIELDS = frozenset(
    {
        "app.callback_secret_enc",
        "blacklist.phone_enc",
        "callback_task.callback_secret_enc",
        "import_phone.phone_enc",
        "raw_vendor_log.payload_enc",
        "reply_event.content_enc",
        "reply_event.phone_enc",
        "report_event.phone_enc",
        "sensitive_metadata_archive.value_enc",
        "sms_batch.display_content_enc",
        "sms_batch.send_content_enc",
        "sms_message.phone_enc",
        "sms_reply.phone_enc",
        "sms_template.content_enc",
        "sms_template.name_enc",
        "unmatched_report.phone_enc",
    }
)
_RESTORE_CRYPTO_PROBE_COVERAGE_VALUE_FIELDS = frozenset({"rows", "key_versions_verified"})


class _ReleaseBundleEvidenceMixin(_ReleaseBundleTrustMixin):
    """封装发布安全扫描证据、control-smoke 边界、数据镜像与备份恢复回执校验。"""

    def _validate_control_smoke_context(self, manifest: ReleaseManifest) -> None:
        os_mod = _runtime_attr("os", os)
        production_release_root = cast(
            Path,
            _runtime_attr("_PRODUCTION_RELEASE_ROOT", _PRODUCTION_RELEASE_ROOT),
        )
        if manifest.mode != "development" or self.mode != "development":
            raise ReleaseManagerError(
                "control smoke release evidence is only valid for development"
            )
        if os_mod.environ.get("SMS_RELEASE_SMOKE") != "1":
            raise ReleaseManagerError("control smoke context is not fully gated")
        if os_mod.environ.get("SMS_RELEASE_ROOT") != str(self.release_root):
            raise ReleaseManagerError("control smoke context is not fully gated")
        if self.release_root == production_release_root:
            raise ReleaseManagerError("control smoke context is not fully gated")
        validated_root = self._validate_smoke_release_root()
        if validated_root == production_release_root:
            raise ReleaseManagerError("control smoke context is not fully gated")
        runtime_value = os_mod.environ.get("SMS_RUNTIME_ROOT")
        if not runtime_value:
            raise ReleaseManagerError("control smoke context is not fully gated")
        runtime_root = Path(runtime_value)
        raw_runtime = str(runtime_root)
        if (
            not runtime_root.is_absolute()
            or ".." in runtime_root.parts
            or runtime_root.name != _RUNTIME_ROOT_NAME
            or runtime_root.parent != self.release_root.parent
            or any(ord(character) < 32 or ord(character) == 127 for character in raw_runtime)
        ):
            raise ReleaseManagerError("control smoke context is not fully gated")
        try:
            runtime_info = runtime_root.lstat()
            runtime_resolved = runtime_root.resolve(strict=True)
            parent_resolved = self.release_root.parent.resolve(strict=True)
        except (FileNotFoundError, OSError) as exc:
            raise ReleaseManagerError("control smoke context is not fully gated") from exc
        if (
            stat.S_ISLNK(runtime_info.st_mode)
            or not stat.S_ISDIR(runtime_info.st_mode)
            or runtime_info.st_uid != int(os_mod.geteuid())
            or stat.S_IMODE(runtime_info.st_mode) != 0o700
            or runtime_resolved.parent != parent_resolved
        ):
            raise ReleaseManagerError("control smoke context is not fully gated")
        compose_project = os_mod.environ.get("COMPOSE_PROJECT_NAME")
        if (
            type(compose_project) is not str
            or compose_project != self.release_root.parent.name
            or _SMOKE_PARENT_RE.fullmatch(compose_project) is None
        ):
            raise ReleaseManagerError("control smoke context is not fully gated")

    def _validate_release_runtime_context(self, manifest: ReleaseManifest) -> None:
        """在任何发布运行态读取或写入前重验隔离 control-smoke 身份。"""

        if (
            self.mode == "development"
            and manifest.evidence["release_gate_kind"] == "release_control_smoke"
        ):
            self._validate_control_smoke_context(manifest)

    def _validate_control_smoke_evidence(
        self,
        manifest: ReleaseManifest,
        artifacts: Path,
    ) -> None:
        path = artifacts / cast(str, manifest.evidence["release_gate"])
        report = _exact_object(
            _read_bound_json(
                path,
                cast(str, manifest.evidence["release_gate_sha256"]),
                "control smoke evidence",
            ),
            _CONTROL_SMOKE_REPORT_FIELDS,
            "control smoke evidence",
        )
        if (
            report["schema_version"] != 1
            or report["gate_type"] != "release_control_smoke"
            or report["candidate_commit"] != manifest.commit
            or report["purpose"] != _CONTROL_SMOKE_PURPOSE
            or report["scan_performed"] is not False
            or report["authorized_for_control_smoke"] is not True
        ):
            raise ReleaseManagerError("control smoke evidence is not a bound authorized report")
        _parse_utc(report["generated_at"], "control smoke evidence generated_at")
        images = _exact_object(
            report["images"],
            frozenset(_IMAGE_NAMES),
            "control smoke evidence images",
        )
        for name in _IMAGE_NAMES:
            image = _exact_object(
                images[name],
                _CONTROL_SMOKE_IMAGE_FIELDS,
                "control smoke image evidence",
            )
            if (
                image["ref"] != manifest.images[name].ref
                or image["image_id"] != manifest.images[name].image_id
                or image["platform"] != "linux/amd64"
            ):
                raise ReleaseManagerError("control smoke image evidence is not bound")

    def _validate_release_source(
        self,
        value: object,
        manifest: ReleaseManifest,
        context: str,
    ) -> dict[str, Any]:
        source = _exact_object(value, _RELEASE_SOURCE_FIELDS, context)
        sboms = _exact_object(
            source["sbom_sha256"],
            frozenset(_IMAGE_NAMES),
            f"{context} SBOMs",
        )
        workflow_repository = source["workflow_repository"]
        if (
            type(source["app_version"]) is not str
            or _APP_VERSION_RE.fullmatch(source["app_version"]) is None
            or source["git_sha"] != manifest.commit
            or source["schema_revision"] != manifest.migration_target
            or type(source["openapi_sha256"]) is not str
            or _REPORT_HASH_RE.fullmatch(source["openapi_sha256"]) is None
            or type(workflow_repository) is not str
            or _WORKFLOW_REPOSITORY_RE.fullmatch(workflow_repository) is None
            or (self.mode == "production" and workflow_repository == "local")
            or type(source["workflow_run_id"]) is not int
            or type(source["workflow_run_attempt"]) is not int
            or source["workflow_run_id"] < (1 if workflow_repository != "local" else 0)
            or source["workflow_run_attempt"] < (1 if workflow_repository != "local" else 0)
            or any(
                type(digest) is not str or _REPORT_HASH_RE.fullmatch(digest) is None
                for digest in sboms.values()
            )
        ):
            raise ReleaseManagerError(f"{context} is invalid")
        return source

    def _release_app_version(
        self,
        manifest: ReleaseManifest,
        artifacts: Path,
    ) -> str:
        report = _exact_object(
            _read_bound_json(
                artifacts / cast(str, manifest.evidence["release_gate"]),
                cast(str, manifest.evidence["release_gate_sha256"]),
                "release evidence",
            ),
            _RELEASE_REPORT_FIELDS,
            "release evidence",
        )
        source = self._validate_release_source(
            report["source"],
            manifest,
            "release source evidence",
        )
        return cast(str, source["app_version"])

    def _validate_release_evidence(
        self,
        manifest: ReleaseManifest,
        artifacts: Path,
    ) -> tuple[str, bool]:
        gate_kind = cast(str, manifest.evidence["release_gate_kind"])
        if gate_kind == "release_control_smoke":
            self._validate_control_smoke_context(manifest)
            self._validate_control_smoke_evidence(manifest, artifacts)
            return gate_kind, False
        path = artifacts / cast(str, manifest.evidence["release_gate"])
        report = _exact_object(
            _read_bound_json(
                path,
                cast(str, manifest.evidence["release_gate_sha256"]),
                "release evidence",
            ),
            _RELEASE_REPORT_FIELDS,
            "release evidence",
        )
        if (
            report["schema_version"] != 1
            or report["gate_type"] != "release"
            or report["passed"] is not True
            or report["candidate_commit"] != manifest.commit
        ):
            raise ReleaseManagerError("release evidence is not a passing bound report")
        _parse_utc(report["generated_at"], "release evidence generated_at")
        release_source = self._validate_release_source(
            report["source"],
            manifest,
            "release source evidence",
        )
        if (
            type(report["trivy_image"]) is not str
            or _REPO_DIGEST_RE.fullmatch(report["trivy_image"]) is None
        ):
            raise ReleaseManagerError("release evidence scanner is not digest pinned")
        if manifest.image_source == OFFLINE_IMAGE_SOURCE:
            self._validate_offline_image_index(manifest, artifacts)
        images = _exact_object(
            report["images"],
            frozenset(_IMAGE_NAMES),
            "release evidence images",
        )
        offline = manifest.image_source == OFFLINE_IMAGE_SOURCE
        for name in _IMAGE_NAMES:
            image = _exact_object(
                images[name],
                _RELEASE_IMAGE_FIELDS,
                "release image evidence",
            )
            repo_digests = image["repo_digests"]
            if type(repo_digests) is not list or not all(
                type(value) is str and _REPO_DIGEST_RE.fullmatch(value) is not None
                for value in repo_digests
            ):
                raise ReleaseManagerError("release RepoDigests evidence is invalid")
            if (
                image["ref"] != release_evidence_ref(manifest, name)
                or image["image_id"] != manifest.images[name].image_id
                or type(image["scan_report_sha256"]) is not str
                or _REPORT_HASH_RE.fullmatch(image["scan_report_sha256"]) is None
                or image["scan_passed"] is not True
            ):
                raise ReleaseManagerError("release image evidence is not bound")
            if (
                self.mode == "production"
                and not offline
                and manifest.images[name].ref not in repo_digests
            ):
                raise ReleaseManagerError("production release evidence lacks target RepoDigest")
        promotion = report["promotion_source"]
        if self.mode == "development":
            if promotion is not None:
                raise ReleaseManagerError("development release evidence cannot be promoted")
            return gate_kind, True
        if offline:
            if promotion is not None:
                raise ReleaseManagerError("offline release evidence cannot have a promotion source")
            return gate_kind, True
        source = _exact_object(
            promotion,
            _PROMOTION_SOURCE_FIELDS,
            "promotion source evidence",
        )
        if (
            source["candidate_commit"] != manifest.commit
            or type(source["report_sha256"]) is not str
            or _REPORT_HASH_RE.fullmatch(source["report_sha256"]) is None
        ):
            raise ReleaseManagerError("promotion source evidence is not bound")
        promoted_source = self._validate_release_source(
            source["source"],
            manifest,
            "promotion source metadata",
        )
        if promoted_source != release_source:
            raise ReleaseManagerError("promotion source metadata is not bound")
        source_images = _exact_object(
            source["images"],
            frozenset(_IMAGE_NAMES),
            "promotion source images",
        )
        for name in _IMAGE_NAMES:
            source_image = _exact_object(
                source_images[name],
                _PROMOTION_IMAGE_FIELDS,
                "promotion source image",
            )
            if (
                source_image["ref"] != f"sms-platform-release-{name}:{manifest.commit}"
                or source_image["image_id"] != manifest.images[name].image_id
                or type(source_image["scan_report_sha256"]) is not str
                or _REPORT_HASH_RE.fullmatch(source_image["scan_report_sha256"]) is None
            ):
                raise ReleaseManagerError("promotion source image is not bound")
        return gate_kind, True

    def _validate_data_evidence(
        self,
        manifest: ReleaseManifest,
        artifacts: Path,
    ) -> dict[str, dict[str, object]] | None:
        binding = manifest.evidence["data_images"]
        if binding is None:
            return None
        if manifest.schema_version == 2:
            filename, expected_sha256, expected_size = _bound_evidence_metadata(
                binding,
                "data image evidence",
            )
            payload = _read_bound_json(
                artifacts / filename,
                expected_sha256,
                "data image evidence",
                expected_size=expected_size,
            )
        else:
            filename = cast(str, binding)
            payload = _read_json(artifacts / filename, "data image evidence")
        report = _exact_object(
            payload,
            _DATA_REPORT_FIELDS,
            "data image evidence",
        )
        if (
            report["schema_version"] != 1
            or report["gate_type"] != "data_images"
            or report["passed"] is not True
            or report["candidate_commit"] != manifest.commit
        ):
            raise ReleaseManagerError("data image evidence is not a passing bound report")
        _parse_utc(report["generated_at"], "data image evidence generated_at")
        checks = _exact_object(report["checks"], _DATA_CHECK_FIELDS, "data image checks")
        if any(checks[name] is not True for name in _DATA_CHECK_FIELDS):
            raise ReleaseManagerError("data image checks did not all pass")
        images = _exact_object(
            report["images"],
            frozenset({"postgres", "redis"}),
            "data image evidence images",
        )
        validated: dict[str, dict[str, object]] = {}
        for name in ("postgres", "redis"):
            image = _exact_object(images[name], _DATA_IMAGE_FIELDS, "data image evidence")
            version = image["version"]
            major = image["major"]
            if (
                type(version) is not str
                or type(major) is not int
                or major <= 0
                or (
                    name == "postgres"
                    and _POSTGRES_NORMALIZED_VERSION_RE.fullmatch(version) is None
                )
                or (name == "redis" and _REDIS_NORMALIZED_VERSION_RE.fullmatch(version) is None)
                or int(version.split(".", 1)[0]) != major
            ):
                raise ReleaseManagerError("data image version evidence is invalid")
            if (
                image["ref"] != release_evidence_ref(manifest, name)
                or image["image_id"] != manifest.images[name].image_id
                or image["platform"] != "linux/amd64"
            ):
                raise ReleaseManagerError("data image evidence is not bound")
            validated[name] = image
        return validated

    @staticmethod
    def _validate_restore_crypto_probe_receipt(
        value: object,
        context: str,
    ) -> str:
        probe = _exact_object(value, _RESTORE_CRYPTO_PROBE_FIELDS, context)
        counts = _exact_object(
            probe["counts"],
            _RESTORE_CRYPTO_PROBE_COUNT_FIELDS,
            context,
        )
        coverage = _exact_object(
            probe["coverage"],
            _RESTORE_CRYPTO_PROBE_COVERAGE_FIELDS,
            context,
        )
        status = probe["status"]
        if (
            probe["schema_version"] != 2
            or status not in {"performed", "not_applicable_empty"}
            or any(type(item) is not int or item < 0 for item in counts.values())
        ):
            raise ReleaseManagerError("restore report crypto receipt is invalid")
        encrypted_rows = 0
        samples = 0
        sms_message_rows = -1
        for label in _RESTORE_CRYPTO_PROBE_COVERAGE_FIELDS:
            item = _exact_object(
                coverage[label],
                _RESTORE_CRYPTO_PROBE_COVERAGE_VALUE_FIELDS,
                context,
            )
            rows = item["rows"]
            verified = item["key_versions_verified"]
            if (
                type(rows) is not int
                or rows < 0
                or type(verified) is not int
                or verified < 0
                or (rows == 0) != (verified == 0)
                or verified > rows
            ):
                raise ReleaseManagerError("restore report crypto receipt is invalid")
            encrypted_rows += rows
            samples += verified
            if label == "sms_message.phone_enc":
                sms_message_rows = rows
        if (
            counts["audit_context_keys"] != 4
            or counts["encrypted_columns"] != len(_RESTORE_CRYPTO_PROBE_COVERAGE_FIELDS)
            or counts["key_version_columns"] < 1
            or counts["encrypted_rows"] != encrypted_rows
            or counts["ciphertext_samples_verified"] != samples
            or counts["sms_message_rows"] != sms_message_rows
            or (
                status == "performed"
                and (
                    counts["encrypted_rows"] < 1
                    or counts["ciphertext_samples_verified"] < 1
                    or counts["referenced_key_versions"] < 1
                )
            )
            or (
                status == "not_applicable_empty"
                and (counts["encrypted_rows"] != 0 or counts["ciphertext_samples_verified"] != 0)
            )
        ):
            raise ReleaseManagerError("restore report crypto receipt is invalid")
        return cast(str, status)

    def _validate_backup_evidence(
        self,
        manifest: ReleaseManifest,
        artifacts: Path,
    ) -> None:
        binding = manifest.evidence["backup_restore_change"]
        if binding is None:
            return
        if not isinstance(binding, Mapping):
            raise ReleaseManagerError("backup evidence mapping is invalid")
        if manifest.schema_version == 2:
            record_name, record_sha256, record_size = _bound_evidence_metadata(
                binding.get("record"),
                "backup change record",
            )
            report_name, report_sha256, report_size = _bound_evidence_metadata(
                binding.get("restore_report"),
                "backup restore report",
            )
            change_path = artifacts / record_name
            report_path = artifacts / report_name
            change_payload = _read_bound_json(
                change_path,
                record_sha256,
                "backup change record",
                expected_size=record_size,
            )
            report_payload = _read_bound_json(
                report_path,
                report_sha256,
                "restore report",
                expected_size=report_size,
            )
        else:
            change_path = artifacts / cast(str, binding["record"])
            report_path = artifacts / cast(str, binding["restore_report"])
            change_payload = _read_json(change_path, "backup change record")
            report_payload = _read_json(report_path, "restore report")
        change = _exact_object(
            change_payload,
            _CHANGE_FIELDS,
            "backup change record",
        )
        approval = _exact_object(change["approval"], _APPROVAL_FIELDS, "backup approval")
        restore_binding = _exact_object(
            change["restore"],
            _RESTORE_BINDING_FIELDS,
            "backup restore binding",
        )
        if (
            change["schema_version"] != 1
            or change["record_type"] != "postgres_backup_restore_change"
            or change["release_id"] != manifest.release_id
            or change["target_commit"] != manifest.commit
            or change["target_postgres_image_id"] != manifest.images["postgres"].image_id
            or approval["status"] != "approved"
        ):
            raise ReleaseManagerError("backup change record is not approved and bound")
        _safe_id(change["change_id"], "change id")
        _safe_id(approval["approved_by"], "approver")
        _safe_id(restore_binding["snapshot_id"], "snapshot id")
        report_hash = restore_binding["report_sha256"]
        if type(report_hash) is not str or _REPORT_HASH_RE.fullmatch(report_hash) is None:
            raise ReleaseManagerError("restore report binding is invalid")
        if not hmac.compare_digest(_hash_file(report_path), report_hash):
            raise ReleaseManagerError("restore report does not match its change record")
        report = _exact_object(
            report_payload,
            _RESTORE_REPORT_FIELDS,
            "restore report",
        )
        checks = _exact_object(report["checks"], _RESTORE_CHECK_FIELDS, "restore checks")
        counts = _exact_object(report["table_counts"], _TABLE_COUNT_FIELDS, "table counts")
        crypto_receipts = _exact_object(
            report["crypto_probe_receipts"],
            frozenset({"pre_migration", "post_migration"}),
            "restore crypto probe receipts",
        )
        pre_crypto_status = self._validate_restore_crypto_probe_receipt(
            crypto_receipts["pre_migration"],
            "pre-migration restore crypto probe receipt",
        )
        post_crypto_status = self._validate_restore_crypto_probe_receipt(
            crypto_receipts["post_migration"],
            "post-migration restore crypto probe receipt",
        )
        if any(
            cast(dict[str, object], cast(dict[str, object], crypto_receipts[name])["counts"])[
                "sms_message_rows"
            ]
            != counts["sms_message"]
            for name in ("pre_migration", "post_migration")
        ):
            raise ReleaseManagerError("restore report crypto receipt is not bound")
        if (
            report["schema_version"] != 2
            or report["status"] != "success"
            or report["metric_scope"] != "database_restore"
            or report["business_rto_evidence"] is not False
            or report["within_restore_budget"] is not True
            or type(report["database"]) is not str
            or _DRILL_DATABASE_RE.fullmatch(report["database"]) is None
            or report["git_commit"] != manifest.commit
            or report["snapshot_id"] != restore_binding["snapshot_id"]
            or type(report["recovery_crypto_generation_id"]) is not str
            or _SAFE_ID_RE.fullmatch(report["recovery_crypto_generation_id"]) is None
            or type(report["backup_passphrase_generation_id"]) is not str
            or _SAFE_ID_RE.fullmatch(report["backup_passphrase_generation_id"]) is None
            or checks["role_flags"] != "7|true"
            or checks["audit_privileges"] != "true"
            or checks["crypto_generation_binding"] != "matched_host_generation_ids"
            or checks["alembic_version"] != manifest.migration_target
            or checks["pre_migration_crypto_validation"] != pre_crypto_status
            or checks["post_migration_crypto_validation"] != post_crypto_status
            or checks["historical_ciphertext_validation"] != pre_crypto_status
            or any(
                type(counts[name]) is not int or counts[name] < 0 for name in _TABLE_COUNT_FIELDS
            )
        ):
            raise ReleaseManagerError("restore report does not satisfy the release contract")
        for duration_field in ("restore_seconds", "restore_budget_seconds"):
            duration = report[duration_field]
            if type(duration) not in {int, float} or duration < 0:
                raise ReleaseManagerError("restore report durations are invalid")
        started = _parse_utc(report["started_at"], "restore started_at")
        finished = _parse_utc(report["finished_at"], "restore finished_at")
        approved = _parse_utc(approval["approved_at"], "approval approved_at")
        if not started <= finished <= approved:
            raise ReleaseManagerError("restore and approval timestamps are out of order")
