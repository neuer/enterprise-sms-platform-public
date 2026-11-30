"""生产 Compose 拓扑身份、bootstrap/recovery 持久状态与运行快照读写 Mixin。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from release_manager_contracts import (
    _BOOTSTRAP_STATE_FIELDS,
    _BOOTSTRAP_STATE_NAME,
    _ENV_IMAGE_KEYS,
    _IMAGE_NAMES,
    _MAX_JSON_BYTES,
    _MIGRATION_RE,
    _RECOVERY_STATE_NAME,
    _REPORT_HASH_RE,
    _RUNTIME_SERVICES,
    ReleaseManagerError,
    _exact_object,
    _parse_utc,
    _read_json,
    _read_safe_bytes,
    _runtime_attr,
    _safe_id,
)
from release_manager_core import _ReleaseCoreMixin
from release_manager_recovery_cli import _RECOVERY_STATE_FIELDS
from release_manifest import ReleaseManifest
from release_store import ReleaseStore


class _ReleaseTopologyMixin(_ReleaseCoreMixin):
    """封装生产拓扑摘要、首装/灾难恢复状态文件与运行态快照持久化。"""

    def _production_topology(self) -> dict[str, object]:
        if self.mode != "production":
            raise ReleaseManagerError(
                "production topology is unavailable in development"
            )
        compose = self._compose()
        max_json_bytes = int(_runtime_attr("_MAX_JSON_BYTES", _MAX_JSON_BYTES))
        files: list[dict[str, str]] = []
        for index, token in enumerate(compose):
            if token != "-f":
                continue
            try:
                path = Path(compose[index + 1])
                relative = path.relative_to(self.control_root).as_posix()
                digest = hashlib.sha256(
                    _read_safe_bytes(path, maximum=max_json_bytes)
                ).hexdigest()
            except (IndexError, OSError, ValueError) as exc:
                raise ReleaseManagerError(
                    "production compose topology is invalid"
                ) from exc
            files.append({"name": relative, "sha256": digest})
        if not files:
            raise ReleaseManagerError("production compose topology is invalid")
        if self._production_redis_mode is None:
            raise ReleaseManagerError("production compose topology is invalid")
        observed_mode = self._production_redis_ha_mode()
        if observed_mode != self._production_redis_mode:
            raise ReleaseManagerError("production compose topology is unstable")
        identity = {
            "schema_version": 1,
            "redis_ha_mode": observed_mode,
            "compose_files": files,
            "root_env_non_image_sha256": self._root_env_non_image_sha256(),
        }
        topology_id = hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return {**identity, "topology_id": topology_id}

    def _root_env_non_image_sha256(self) -> str:
        try:
            raw = self._read_environment_bytes()
            lines = raw.decode("utf-8").splitlines(keepends=True)
        except (ReleaseManagerError, UnicodeError) as exc:
            raise ReleaseManagerError("root env is unavailable") from exc
        image_keys = frozenset(_ENV_IMAGE_KEYS.values())
        retained: list[str] = []
        seen: set[str] = set()
        for line in lines:
            body = line.rstrip("\r\n")
            if "=" in body:
                key = body.split("=", 1)[0].strip()
                if key in image_keys:
                    if key in seen:
                        raise ReleaseManagerError(
                            "root env image references are invalid"
                        )
                    seen.add(key)
                    continue
            retained.append(line)
        if seen != image_keys:
            raise ReleaseManagerError("root env image references are invalid")
        return hashlib.sha256("".join(retained).encode("utf-8")).hexdigest()

    def _assert_production_topology(self, state: Mapping[str, object]) -> None:
        if self.mode != "production":
            return
        try:
            actual = self._production_topology()
        except ReleaseManagerError as exc:
            raise ReleaseManagerError(
                "prepared production topology has drifted"
            ) from exc
        if state.get("production_topology") != actual:
            raise ReleaseManagerError("prepared production topology has drifted")

    def _assert_bootstrap_mutation_allowed(
        self, release_id: str | None = None
    ) -> None:
        if self.mode != "production":
            return
        state = self._read_bootstrap_state()
        if state is None or state["status"] == "succeeded":
            return
        internal_release = self._bootstrap_execution_release_id
        if internal_release == state["release_id"] and (
            release_id is None or release_id == internal_release
        ):
            return
        raise ReleaseManagerError(
            "unfinished production bootstrap requires manual recovery"
        )

    @property
    def _bootstrap_state_path(self) -> Path:
        return self.release_root / _BOOTSTRAP_STATE_NAME

    def _read_bootstrap_state(self) -> dict[str, Any] | None:
        try:
            self._bootstrap_state_path.lstat()
        except FileNotFoundError:
            return None
        state = _exact_object(
            _read_json(self._bootstrap_state_path, "production bootstrap state"),
            _BOOTSTRAP_STATE_FIELDS,
            "production bootstrap state",
        )
        if (
            state["schema_version"] != 1
            or state["status"] not in {"running", "succeeded", "failed"}
            or type(state["release_id"]) is not str
            or type(state["commit"]) is not str
            or type(state["manifest_sha256"]) is not str
            or _REPORT_HASH_RE.fullmatch(state["manifest_sha256"]) is None
            or type(state["production_topology"]) is not dict
            or type(state["phase"]) is not str
            or type(state["started_at"]) is not str
            or type(state["updated_at"]) is not str
            or (
                state["failure_type"] is not None
                and type(state["failure_type"]) is not str
            )
        ):
            raise ReleaseManagerError("production bootstrap state is invalid")
        _safe_id(state["release_id"], "bootstrap release id")
        _safe_id(state["phase"], "bootstrap phase")
        _parse_utc(state["started_at"], "bootstrap started_at")
        _parse_utc(state["updated_at"], "bootstrap updated_at")
        return state

    def _write_bootstrap_state(self, state: Mapping[str, object]) -> None:
        rendered = (
            json.dumps(state, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode()
        ReleaseStore._atomic_write(self._bootstrap_state_path, rendered)

    @property
    def _recovery_state_path(self) -> Path:
        return self.release_root / _RECOVERY_STATE_NAME

    @staticmethod
    def _validate_evidence_digest(value: str, context: str) -> str:
        if _REPORT_HASH_RE.fullmatch(value) is None:
            raise ReleaseManagerError(f"{context} digest is invalid")
        return value

    def _read_recovery_state(self) -> dict[str, Any] | None:
        try:
            self._recovery_state_path.lstat()
        except FileNotFoundError:
            return None
        state = _exact_object(
            _read_json(self._recovery_state_path, "production recovery state"),
            _RECOVERY_STATE_FIELDS,
            "production recovery state",
        )
        if (
            state["schema_version"] != 1
            or state["status"]
            not in {"running", "succeeded", "failed", "recovery_required"}
            or state["phase"]
            not in {
                "validated",
                "data_starting",
                "data_started",
                "observed",
                "adopted",
                "api_started",
                "callback_started",
                "workers_started",
                "outbox_started",
                "beat_started",
                "succeeded",
                "failed",
            }
            or type(state["production_topology"]) is not dict
            or any(
                type(state[field]) is not str
                for field in (
                    "release_id",
                    "commit",
                    "manifest_sha256",
                    "migration_head",
                    "snapshot_id",
                    "snapshot_manifest_sha256",
                    "snapshot_database_sha256",
                    "recovery_crypto_generation_id",
                    "backup_passphrase_generation_id",
                    "runtime_secrets_target",
                    "started_at",
                    "updated_at",
                )
            )
            or (
                state["failure_type"] is not None
                and type(state["failure_type"]) is not str
            )
            or (
                state["gap_fence_sha256"] is not None
                and type(state["gap_fence_sha256"]) is not str
            )
            or (
                state["recovery_watermark_sha256"] is not None
                and type(state["recovery_watermark_sha256"]) is not str
            )
            or (
                state["restore_receipt_sha256"] is not None
                and type(state["restore_receipt_sha256"]) is not str
            )
            or (
                state["live_database_fingerprint_sha256"] is not None
                and type(state["live_database_fingerprint_sha256"]) is not str
            )
            or (
                state["crypto_probe_status"] is not None
                and state["crypto_probe_status"]
                not in {"performed", "not_applicable_empty"}
            )
            or (
                state["crypto_probe_sha256"] is not None
                and type(state["crypto_probe_sha256"]) is not str
            )
        ):
            raise ReleaseManagerError("production recovery state is invalid")
        _safe_id(state["release_id"], "recovery release id")
        _safe_id(state["snapshot_id"], "recovery snapshot id")
        if re.fullmatch(r"[0-9a-f]{40}", state["commit"]) is None:
            raise ReleaseManagerError("production recovery state is invalid")
        for field in (
            "manifest_sha256",
            "snapshot_manifest_sha256",
            "snapshot_database_sha256",
        ):
            self._validate_evidence_digest(state[field], "production recovery state")
        for field in (
            "gap_fence_sha256",
            "recovery_watermark_sha256",
            "restore_receipt_sha256",
            "live_database_fingerprint_sha256",
            "crypto_probe_sha256",
        ):
            if state[field] is not None:
                self._validate_evidence_digest(
                    state[field], "production recovery state"
                )
        if _MIGRATION_RE.fullmatch(state["migration_head"]) is None:
            raise ReleaseManagerError("production recovery state is invalid")
        _parse_utc(state["started_at"], "recovery started_at")
        _parse_utc(state["updated_at"], "recovery updated_at")
        return state

    def _write_recovery_state(self, state: Mapping[str, object]) -> None:
        rendered = (
            json.dumps(state, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode()
        ReleaseStore._atomic_write(self._recovery_state_path, rendered)

    def _checkpoint_recovery_state(
        self,
        state: Mapping[str, object],
        *,
        status: Literal["running", "succeeded", "failed", "recovery_required"],
        phase: str,
        failure_type: str | None = None,
    ) -> dict[str, object]:
        updated = {
            **state,
            "status": status,
            "phase": phase,
            "failure_type": failure_type,
            "updated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        self._write_recovery_state(updated)
        return updated

    def _read_snapshot(
        self,
        store: ReleaseStore,
        *,
        allow_legacy_report_worker: bool = False,
    ) -> dict[str, Any]:
        snapshot = _read_json(
            store.release_dir / "current-snapshot.json", "release snapshot"
        )
        required = {
            "current_commit",
            "current_refs",
            "container_ids",
            "image_ids",
            "migration_head",
            "service_container_ids",
            "target_commit",
            "target_image_ids",
        }
        if set(snapshot) != required:
            raise ReleaseManagerError("release snapshot fields are invalid")
        for field in (
            "current_refs",
            "container_ids",
            "image_ids",
            "target_image_ids",
        ):
            value = snapshot[field]
            if type(value) is not dict or set(value) != set(_IMAGE_NAMES):
                raise ReleaseManagerError("release snapshot mapping is invalid")
        service_ids = snapshot["service_container_ids"]
        expected_services = set(_RUNTIME_SERVICES)
        accepted_services = {frozenset(expected_services)}
        if allow_legacy_report_worker:
            accepted_services.add(frozenset(expected_services - {"worker-report"}))
        if (
            type(service_ids) is not dict
            or frozenset(service_ids) not in accepted_services
        ):
            raise ReleaseManagerError("release snapshot service mapping is invalid")
        return snapshot

    def _write_snapshot(
        self,
        store: ReleaseStore,
        *,
        current_commit: str,
        current_refs: Mapping[str, str],
        container_ids: Mapping[str, str],
        image_ids: Mapping[str, str],
        migration_head: str,
        manifest: ReleaseManifest,
        service_container_ids: Mapping[str, str],
        target_image_ids: Mapping[str, str],
    ) -> None:
        payload = {
            "current_commit": current_commit,
            "current_refs": dict(current_refs),
            "container_ids": dict(container_ids),
            "image_ids": dict(image_ids),
            "migration_head": migration_head,
            "service_container_ids": dict(service_container_ids),
            "target_commit": manifest.commit,
            "target_image_ids": dict(target_image_ids),
        }
        rendered = (
            json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode()
        ReleaseStore._atomic_write(
            store.release_dir / "current-snapshot.json", rendered
        )
