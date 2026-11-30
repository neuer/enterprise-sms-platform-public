#!/usr/bin/env python3
"""持久化生产旧系统切回围栏，并在消费者确认停止前失败关闭。"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import secrets
import subprocess as subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.modules.setdefault("continuity_manager", sys.modules[__name__])

from continuity_manager_contracts import (  # noqa: E402
    APPROVAL_MAX_AGE,
    COMPOSE_FILES,
    CONSUMER_SERVICES,
    ENGAGE_FIELDS,
    FUTURE_SKEW,
    MAX_JSON_BYTES,
    OPAQUE_ID,
    PRODUCTION_ENVIRONMENT_FILE,
    RELEASE_FIELDS,
    SHA256,
    STATE_FIELDS,
    STATE_FILE,
    STATE_ROOT,
    UTC_SECONDS,
    ContinuityError,
    Runner,
    SubprocessRunner,
    _atomic_write,
    _format_utc,
    _json_bytes,
    _parse_exact_json,
    _parse_utc,
    _read_safe_file,
    _reject_duplicate_keys,
    _validate_private_directory,
    _validate_production_environment_file,
    utc_now,
)

__all__ = [
    "APPROVAL_MAX_AGE",
    "COMPOSE_FILES",
    "CONSUMER_SERVICES",
    "ENGAGE_FIELDS",
    "FUTURE_SKEW",
    "MAX_JSON_BYTES",
    "OPAQUE_ID",
    "PRODUCTION_ENVIRONMENT_FILE",
    "RELEASE_FIELDS",
    "SHA256",
    "STATE_FIELDS",
    "STATE_FILE",
    "STATE_ROOT",
    "UTC_SECONDS",
    "ContinuityError",
    "ContinuityManager",
    "Runner",
    "SubprocessRunner",
    "_atomic_write",
    "_format_utc",
    "_json_bytes",
    "_parse_exact_json",
    "_parse_utc",
    "_parser",
    "_read_safe_file",
    "_reject_duplicate_keys",
    "_validate_private_directory",
    "_validate_production_environment_file",
    "main",
    "utc_now",
]


class ContinuityManager:
    """维护 production-only 持久围栏；任何不完整状态均阻断启动。"""

    def __init__(
        self,
        *,
        platform_root: Path,
        control_root: Path | None = None,
        environment_file: Path | None = None,
        mode: Literal["production", "development"] = "development",
        state_root: Path = STATE_ROOT,
        runner: Runner | None = None,
        clock: Callable[[], datetime] = utc_now,
        expected_uid: int = 0,
        expected_gid: int = 0,
    ) -> None:
        self.platform_root = platform_root.absolute()
        self.control_root = (control_root or platform_root).absolute()
        if mode == "production":
            if environment_file != PRODUCTION_ENVIRONMENT_FILE:
                raise ContinuityError("production environment file is invalid")
            self.environment_file = _validate_production_environment_file(
                environment_file,
                expected_uid=expected_uid,
                expected_gid=expected_gid,
            ).absolute()
        else:
            expected_environment_file = self.platform_root / ".env"
            if (
                environment_file is not None
                and environment_file.absolute() != expected_environment_file
            ):
                raise ContinuityError("development environment file is invalid")
            self.environment_file = expected_environment_file
        self.state_root = state_root.absolute()
        self.runner = runner or SubprocessRunner()
        self.clock = clock
        self.expected_uid = expected_uid
        self.expected_gid = expected_gid

    @property
    def state_path(self) -> Path:
        return self.state_root / STATE_FILE

    def _ensure_state_root(self) -> None:
        if not self.state_root.exists():
            try:
                self.state_root.mkdir(mode=0o700)
            except OSError as exc:
                raise ContinuityError(
                    "continuity state directory cannot be created"
                ) from exc
            os.chmod(self.state_root, 0o700, follow_symlinks=False)
        _validate_private_directory(
            self.state_root,
            expected_uid=self.expected_uid,
            expected_gid=self.expected_gid,
        )

    def _read_input(
        self, path: Path, expected_sha256: str, context: str
    ) -> tuple[dict[str, Any], bytes]:
        if not path.is_absolute() or not SHA256.fullmatch(expected_sha256):
            raise ContinuityError(f"invalid {context} binding")
        raw = _read_safe_file(
            path,
            expected_uid=self.expected_uid,
            expected_gid=self.expected_gid,
        )
        actual = hashlib.sha256(raw).hexdigest()
        if not hmac.compare_digest(actual, expected_sha256):
            raise ContinuityError(f"{context} digest mismatch")
        fields = ENGAGE_FIELDS if context == "engage evidence" else RELEASE_FIELDS
        return _parse_exact_json(raw, fields, context), raw

    def _validate_approval(
        self, value: object, context: str, *, require_fresh: bool
    ) -> str:
        parsed = _parse_utc(value, context)
        if require_fresh:
            now = self.clock().astimezone(UTC)
            if parsed > now + FUTURE_SKEW or now - parsed > APPROVAL_MAX_AGE:
                raise ContinuityError(f"{context} is not fresh")
        return cast(str, value)

    def _validate_engage_evidence(
        self, value: Mapping[str, Any], *, require_fresh: bool
    ) -> None:
        if (
            value["schema_version"] != 1
            or value["kind"] != "production_continuity_engage"
            or type(value["evidence_id"]) is not str
            or OPAQUE_ID.fullmatch(value["evidence_id"]) is None
            or value["business_rto_seconds"] != 43200
            or value["old_system_fallback_allowed"] is not True
        ):
            raise ContinuityError("invalid engage evidence values")
        self._validate_approval(
            value["approved_at"], "engage approval", require_fresh=require_fresh
        )
        outage_start = _parse_utc(value["outage_start"], "outage start")
        if outage_start > self.clock().astimezone(UTC) + FUTURE_SKEW:
            raise ContinuityError("outage start is in the future")

    def _validate_release_evidence(
        self,
        value: Mapping[str, Any],
        state: Mapping[str, Any],
        *,
        require_fresh: bool,
    ) -> None:
        hashes = (
            value["change_record_sha256"],
            value["approver_one_subject_sha256"],
            value["approver_two_subject_sha256"],
        )
        if (
            value["schema_version"] != 1
            or value["kind"] != "production_continuity_release"
            or value["fence_id"] != state["fence_id"]
            or value["engage_evidence_sha256"] != state["engage_evidence_sha256"]
            or value["outage_start"] != state["outage_start"]
            or any(
                type(item) is not str or SHA256.fullmatch(item) is None
                for item in hashes
            )
            or hmac.compare_digest(cast(str, hashes[1]), cast(str, hashes[2]))
        ):
            raise ContinuityError("release evidence is not bound to the current fence")
        for field in (
            "approver_one_controlled",
            "approver_two_controlled",
            "old_route_disabled",
            "new_route_exclusive",
            "inflight_reconciled",
            "uncertain_no_auto_resend",
        ):
            if value[field] is not True:
                raise ContinuityError("release evidence assertions are incomplete")
        self._validate_approval(
            value["approved_at"], "release approval", require_fresh=require_fresh
        )

    def _evidence_path(self, kind: str, fence_id: str) -> Path:
        if kind not in {"engage", "release"} or OPAQUE_ID.fullmatch(fence_id) is None:
            raise ContinuityError("invalid continuity evidence reference")
        return self.state_root / f"{kind}-{fence_id}.json"

    def _persist_evidence(self, kind: str, fence_id: str, raw: bytes) -> None:
        path = self._evidence_path(kind, fence_id)
        try:
            existing = _read_safe_file(
                path,
                expected_uid=self.expected_uid,
                expected_gid=self.expected_gid,
            )
        except ContinuityError:
            if path.exists() or path.is_symlink():
                raise
            _atomic_write(
                path,
                raw,
                expected_uid=self.expected_uid,
                expected_gid=self.expected_gid,
            )
            return
        if not hmac.compare_digest(
            hashlib.sha256(existing).digest(), hashlib.sha256(raw).digest()
        ):
            raise ContinuityError("stored continuity evidence differs")

    def _write_state(self, value: Mapping[str, Any]) -> None:
        if set(value) != STATE_FIELDS:
            raise ContinuityError("invalid continuity state fields")
        _atomic_write(
            self.state_path,
            _json_bytes(value),
            expected_uid=self.expected_uid,
            expected_gid=self.expected_gid,
        )

    def _read_state(self) -> dict[str, Any] | None:
        if not self.state_path.exists() and not self.state_path.is_symlink():
            if self.state_root.exists() or self.state_root.is_symlink():
                _validate_private_directory(
                    self.state_root,
                    expected_uid=self.expected_uid,
                    expected_gid=self.expected_gid,
                )
            return None
        _validate_private_directory(
            self.state_root,
            expected_uid=self.expected_uid,
            expected_gid=self.expected_gid,
        )
        raw = _read_safe_file(
            self.state_path,
            expected_uid=self.expected_uid,
            expected_gid=self.expected_gid,
        )
        state = _parse_exact_json(raw, STATE_FIELDS, "continuity state")
        if (
            state["schema_version"] != 1
            or type(state["fence_id"]) is not str
            or OPAQUE_ID.fullmatch(state["fence_id"]) is None
            or state["status"] not in {"intent", "engaged", "released"}
            or type(state["engage_evidence_sha256"]) is not str
            or SHA256.fullmatch(state["engage_evidence_sha256"]) is None
            or type(state["consumer_stop_verified"]) is not bool
        ):
            raise ContinuityError("invalid continuity state values")
        _parse_utc(state["outage_start"], "stored outage start")
        _parse_utc(state["updated_at"], "continuity update time")
        fence_id = state["fence_id"]
        engage_raw = _read_safe_file(
            self._evidence_path("engage", fence_id),
            expected_uid=self.expected_uid,
            expected_gid=self.expected_gid,
        )
        if not hmac.compare_digest(
            hashlib.sha256(engage_raw).hexdigest(),
            state["engage_evidence_sha256"],
        ):
            raise ContinuityError("stored engage evidence digest mismatch")
        engage_evidence = _parse_exact_json(
            engage_raw, ENGAGE_FIELDS, "stored engage evidence"
        )
        self._validate_engage_evidence(engage_evidence, require_fresh=False)
        if engage_evidence["outage_start"] != state["outage_start"]:
            raise ContinuityError("stored engage evidence is not bound to state")
        if state["status"] == "intent":
            if (
                state["engaged_at"] is not None
                or state["released_at"] is not None
                or state["release_evidence_sha256"] is not None
                or state["consumer_stop_verified"] is not False
                or state["failure_code"] not in {None, "consumer_stop_failed"}
            ):
                raise ContinuityError("invalid intent continuity state")
        elif state["status"] == "engaged":
            if (
                state["consumer_stop_verified"] is not True
                or state["engaged_at"] is None
                or state["released_at"] is not None
                or state["release_evidence_sha256"] is not None
                or state["failure_code"] is not None
            ):
                raise ContinuityError("invalid engaged continuity state")
            _parse_utc(state["engaged_at"], "continuity engaged time")
        else:
            if (
                state["consumer_stop_verified"] is not True
                or state["released_at"] is None
                or type(state["release_evidence_sha256"]) is not str
                or SHA256.fullmatch(state["release_evidence_sha256"]) is None
                or state["failure_code"] is not None
            ):
                raise ContinuityError("invalid released continuity state")
            if state["engaged_at"] is not None:
                _parse_utc(state["engaged_at"], "continuity engaged time")
            _parse_utc(state["released_at"], "continuity released time")
            release_raw = _read_safe_file(
                self._evidence_path("release", fence_id),
                expected_uid=self.expected_uid,
                expected_gid=self.expected_gid,
            )
            if not hmac.compare_digest(
                hashlib.sha256(release_raw).hexdigest(),
                state["release_evidence_sha256"],
            ):
                raise ContinuityError("stored release evidence digest mismatch")
            release = _parse_exact_json(
                release_raw, RELEASE_FIELDS, "stored release evidence"
            )
            self._validate_release_evidence(release, state, require_fresh=False)
        return state

    def _compose(self) -> list[str]:
        return [
            "docker",
            "compose",
            "--env-file",
            str(self.environment_file),
            *(
                argument
                for filename in COMPOSE_FILES
                for argument in (
                    "-f",
                    str(self.control_root / "deploy" / filename),
                )
            ),
        ]

    def _consumers_are_stopped(self) -> bool:
        command = self._compose()
        for service in CONSUMER_SERVICES:
            output = self.runner.run(
                [*command, "ps", "--status", "running", "-q", service]
            )
            if output.strip():
                return False
        return True

    def gate(self) -> dict[str, Any]:
        state = self._read_state()
        if state is not None and state["status"] != "released":
            raise ContinuityError("production continuity fence is active")
        return {
            "schema_version": 1,
            "status": "released" if state is not None else "absent",
            "blocked": False,
        }

    def status(self) -> dict[str, Any]:
        state = self._read_state()
        if state is None:
            return {"schema_version": 1, "status": "absent", "blocked": False}
        return {
            "schema_version": 1,
            "status": state["status"],
            "blocked": state["status"] != "released",
            "fence_id": state["fence_id"],
            "outage_start": state["outage_start"],
            "consumer_stop_verified": state["consumer_stop_verified"],
            "updated_at": state["updated_at"],
        }

    def engage(self, evidence_path: Path, evidence_sha256: str) -> dict[str, Any]:
        evidence, raw = self._read_input(
            evidence_path, evidence_sha256, "engage evidence"
        )
        self._validate_engage_evidence(evidence, require_fresh=True)
        self._ensure_state_root()
        existing = self._read_state()
        now = _format_utc(self.clock())
        if existing is not None and existing["status"] != "released":
            if not hmac.compare_digest(
                cast(str, existing["engage_evidence_sha256"]), evidence_sha256
            ):
                raise ContinuityError("a different continuity fence is already active")
            state = existing
        else:
            fence_id = secrets.token_hex(16)
            self._persist_evidence("engage", fence_id, raw)
            state = {
                "schema_version": 1,
                "fence_id": fence_id,
                "status": "intent",
                "outage_start": evidence["outage_start"],
                "engage_evidence_sha256": evidence_sha256,
                "consumer_stop_verified": False,
                "engaged_at": None,
                "release_evidence_sha256": None,
                "released_at": None,
                "failure_code": None,
                "updated_at": now,
            }
            self._write_state(state)

        stop_failed = False
        try:
            self.runner.run([*self._compose(), "stop", *CONSUMER_SERVICES])
        except ContinuityError:
            stop_failed = True
        try:
            consumers_stopped = self._consumers_are_stopped()
        except ContinuityError:
            consumers_stopped = False
        if stop_failed or not consumers_stopped:
            failed = {
                **state,
                "status": "intent",
                "consumer_stop_verified": False,
                "engaged_at": None,
                "release_evidence_sha256": None,
                "released_at": None,
                "failure_code": "consumer_stop_failed",
                "updated_at": _format_utc(self.clock()),
            }
            self._write_state(failed)
            raise ContinuityError("continuity consumer stop verification failed")
        engaged = {
            **state,
            "status": "engaged",
            "consumer_stop_verified": True,
            "engaged_at": _format_utc(self.clock()),
            "release_evidence_sha256": None,
            "released_at": None,
            "failure_code": None,
            "updated_at": _format_utc(self.clock()),
        }
        self._write_state(engaged)
        return self.status()

    def release(self, evidence_path: Path, evidence_sha256: str) -> dict[str, Any]:
        state = self._read_state()
        if state is None:
            raise ContinuityError("no continuity fence exists")
        evidence, raw = self._read_input(
            evidence_path, evidence_sha256, "release evidence"
        )
        self._validate_release_evidence(evidence, state, require_fresh=True)
        if state["status"] == "released":
            if not hmac.compare_digest(
                cast(str, state["release_evidence_sha256"]), evidence_sha256
            ):
                raise ContinuityError(
                    "continuity fence was released with different evidence"
                )
            return self.status()
        if not self._consumers_are_stopped():
            raise ContinuityError("continuity consumers are not stopped")
        fence_id = cast(str, state["fence_id"])
        self._persist_evidence("release", fence_id, raw)
        released = {
            **state,
            "status": "released",
            "consumer_stop_verified": True,
            "release_evidence_sha256": evidence_sha256,
            "released_at": _format_utc(self.clock()),
            "failure_code": None,
            "updated_at": _format_utc(self.clock()),
        }
        self._write_state(released)
        return self.status()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="production continuity fence")
    parser.add_argument(
        "--root",
        "--platform-root",
        dest="platform_root",
        required=True,
        type=Path,
    )
    parser.add_argument("--control-root", type=Path)
    parser.add_argument("--environment-file", type=Path)
    parser.add_argument("--mode", required=True, choices=("production", "development"))
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("gate")
    subparsers.add_parser("status")
    for name in ("engage", "release"):
        command = subparsers.add_parser(name)
        command.add_argument("--evidence", required=True, type=Path)
        command.add_argument("--evidence-sha256", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    if arguments.mode != "production":
        raise ContinuityError("continuity fence is production-only")
    if (
        arguments.command in {"engage", "release"}
        and (
            os.environ.get("SMS_LIFECYCLE_LOCKED") != "1"
            or not os.environ.get("SMS_LIFECYCLE_LOCK_FD", "").isdecimal()
        )
    ):
        raise ContinuityError("continuity mutation requires lifecycle lock")
    manager = ContinuityManager(
        platform_root=arguments.platform_root,
        control_root=arguments.control_root,
        environment_file=arguments.environment_file,
        mode=arguments.mode,
    )
    if arguments.command == "gate":
        result = manager.gate()
    elif arguments.command == "status":
        try:
            result = manager.status()
        except ContinuityError:
            print(
                json.dumps(
                    {
                        "schema_version": 1,
                        "status": "invalid",
                        "blocked": True,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
            return 1
    elif arguments.command == "engage":
        result = manager.engage(arguments.evidence, arguments.evidence_sha256)
    else:
        result = manager.release(arguments.evidence, arguments.evidence_sha256)
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ContinuityError as exc:
        print(f"continuity: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
