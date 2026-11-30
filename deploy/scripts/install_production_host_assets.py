#!/usr/bin/env python3
"""规划、安装并只读核验固定的生产宿主资产。"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import stat
import subprocess as subprocess
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import install_production_host_assets_contracts as _contracts  # noqa: E402
from install_production_host_assets_contracts import (  # noqa: E402
    COMMAND_OUTPUT_LIMIT_RETURN_CODE,
    COMMAND_TIMEOUT_SECONDS,
    COMMIT_RE,
    DECIMAL_UID_RE,
    DOCKER_ROOT,
    ETC_ROOT,
    FINDMNT_BINARY,
    GIT_BINARY,
    INTENT_NAME,
    INTENT_SCHEMA_VERSION,
    LOCAL_SBIN_ROOT,
    LOCK_NAME,
    MAX_ASSET_BYTES,
    MAX_COMMAND_OUTPUT_BYTES,
    MAX_INLINE_PREFLIGHT_BYTES,
    MAX_INTENT_BYTES,
    MAX_STATE_BYTES,
    MAX_UID,
    PYTHON_BINARY,
    SHA256_RE,
    SOURCE_ROOT,
    STATE_PATH,
    STATE_SCHEMA_VERSION,
    SYSTEMCTL_BINARY,
    SYSTEMD_ROOT,
    UPGRADE_INTENT_NAME,
    AssetKind,
    AssetSnapshot,
    AssetSpec,
    CommandResult,
    CommandRunner,
    HostAssetInstallError,
    InstalledState,
    SubprocessRunner,
    build_asset_specs,
)
from install_production_host_assets_preflight import (  # noqa: E402
    _HostAssetPreflightMixin,
)

__all__ = [
    "COMMAND_OUTPUT_LIMIT_RETURN_CODE",
    "COMMAND_TIMEOUT_SECONDS",
    "COMMIT_RE",
    "DECIMAL_UID_RE",
    "DOCKER_ROOT",
    "ETC_ROOT",
    "FINDMNT_BINARY",
    "GIT_BINARY",
    "INTENT_NAME",
    "INTENT_SCHEMA_VERSION",
    "LOCAL_SBIN_ROOT",
    "LOCK_NAME",
    "MAX_ASSET_BYTES",
    "MAX_COMMAND_OUTPUT_BYTES",
    "MAX_INLINE_PREFLIGHT_BYTES",
    "MAX_INTENT_BYTES",
    "MAX_STATE_BYTES",
    "MAX_UID",
    "PYTHON_BINARY",
    "SHA256_RE",
    "SOURCE_ROOT",
    "STATE_PATH",
    "STATE_SCHEMA_VERSION",
    "SYSTEMCTL_BINARY",
    "SYSTEMD_ROOT",
    "UPGRADE_INTENT_NAME",
    "AssetKind",
    "AssetSnapshot",
    "AssetSpec",
    "CommandResult",
    "CommandRunner",
    "HostAssetInstallError",
    "InstalledState",
    "ProductionHostAssetInstaller",
    "SubprocessRunner",
    "build_asset_specs",
    "main",
]

# 保留内部原语重导出，兼容单元测试直接调用与 monkeypatch。
_assert_existing_path_chain_no_symlinks = (
    _contracts._assert_existing_path_chain_no_symlinks
)
_commit_regular_no_replace = _contracts._commit_regular_no_replace
_commit_regular_replace = _contracts._commit_regular_replace
_commit_symlink_no_replace = _contracts._commit_symlink_no_replace
_create_fixed_directory = _contracts._create_fixed_directory
_fsync_directory = _contracts._fsync_directory
_is_fixed_read_only_git_command = _contracts._is_fixed_read_only_git_command
_lexists = _contracts._lexists
_read_regular_no_follow = _contracts._read_regular_no_follow
_stage_regular = _contracts._stage_regular
_state_payload = _contracts._state_payload
_validate_empty_docker_root = _contracts._validate_empty_docker_root
_validate_existing_directory = _contracts._validate_existing_directory
_validate_installed_wrapper = _contracts._validate_installed_wrapper
_validate_wrapper_target = _contracts._validate_wrapper_target
_validated_git_sudo_uid = _contracts._validated_git_sudo_uid


class ProductionHostAssetInstaller(_HostAssetPreflightMixin):
    """Fail-closed controller for the one-time host asset installation."""

    def __init__(
        self,
        *,
        source_root: Path = SOURCE_ROOT,
        etc_root: Path = ETC_ROOT,
        systemd_root: Path = SYSTEMD_ROOT,
        local_sbin_root: Path = LOCAL_SBIN_ROOT,
        docker_root: Path = DOCKER_ROOT,
        state_path: Path | None = None,
        runner: CommandRunner | None = None,
        expected_uid: int = 0,
        expected_gid: int = 0,
        effective_uid: int | None = None,
        invocation_environment: Mapping[str, str] | None = None,
    ) -> None:
        self.source_root = source_root
        self.etc_root = etc_root
        self.systemd_root = systemd_root
        self.local_sbin_root = local_sbin_root
        self.docker_root = docker_root
        self.state_path = state_path or etc_root / STATE_PATH.name
        self.runner = runner or SubprocessRunner()
        self.expected_uid = expected_uid
        self.expected_gid = expected_gid
        self.effective_uid = os.geteuid() if effective_uid is None else effective_uid
        environment = (
            os.environ if invocation_environment is None else invocation_environment
        )
        self.raw_sudo_uid = environment.get("SUDO_UID")
        self.assets = build_asset_specs(
            source_root=source_root,
            etc_root=etc_root,
            systemd_root=systemd_root,
            local_sbin_root=local_sbin_root,
        )

    def _intent_path(self) -> Path:
        return self.etc_root / INTENT_NAME

    def _lock_path(self) -> Path:
        return self.etc_root / LOCK_NAME

    @contextmanager
    def _exclusive_lock(self) -> Iterator[None]:
        file_obj = self._lock_path().open("a+")
        try:
            fcntl.flock(file_obj.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            file_obj.close()
            raise HostAssetInstallError("installer lock is busy") from exc
        try:
            yield
        finally:
            fcntl.flock(file_obj.fileno(), fcntl.LOCK_UN)
            file_obj.close()

    def _intent_payload(
        self,
        expected_commit: str,
        snapshots: Sequence[AssetSnapshot],
        *,
        published: Sequence[str] | None = None,
        phase: str = "publishing",
    ) -> dict[str, object]:
        return {
            "schema_version": INTENT_SCHEMA_VERSION,
            "commit": expected_commit,
            "phase": phase,
            "published": list(published or []),
            "assets": [
                {
                    "destination": str(snapshot.spec.destination),
                    "kind": snapshot.spec.kind,
                    "mode": f"{snapshot.spec.mode:04o}",
                    "name": snapshot.spec.name,
                    "owner": f"{self.expected_uid}:{self.expected_gid}",
                    "sha256": snapshot.sha256,
                    **(
                        {"target": str(snapshot.spec.symlink_target)}
                        if snapshot.spec.symlink_target is not None
                        else {}
                    ),
                }
                for snapshot in snapshots
            ],
        }

    def _write_intent(self, intent: Mapping[str, object]) -> None:
        payload = (
            json.dumps(
                dict(intent),
                ensure_ascii=True,
                separators=(",", ":"),
                sort_keys=True,
            )
            + "\n"
        ).encode("ascii")
        if len(payload) > MAX_INTENT_BYTES:
            raise HostAssetInstallError("install intent exceeds its size limit")
        temporary = _stage_regular(
            self._intent_path(),
            payload,
            mode=0o600,
            expected_uid=self.expected_uid,
            expected_gid=self.expected_gid,
        )
        _commit_regular_replace(temporary, self._intent_path())

    def _load_intent(self) -> dict[str, object] | None:
        path = self._intent_path()
        if not _lexists(path):
            return None
        try:
            payload, metadata = _read_regular_no_follow(path, MAX_INTENT_BYTES)
        except HostAssetInstallError:
            return None
        if (
            metadata.st_uid != self.expected_uid
            or metadata.st_gid != self.expected_gid
            or stat.S_IMODE(metadata.st_mode) != 0o600
        ):
            return None
        try:
            value = json.loads(payload)
        except (UnicodeError, json.JSONDecodeError):
            return None
        if (
            not isinstance(value, dict)
            or value.get("schema_version") != INTENT_SCHEMA_VERSION
            or not isinstance(value.get("commit"), str)
            or COMMIT_RE.fullmatch(str(value["commit"])) is None
            or not isinstance(value.get("assets"), list)
            or not value["assets"]
        ):
            return None
        published = value.get("published")
        if published is not None and not isinstance(published, list):
            return None
        return value

    def _clear_intent(self) -> None:
        path = self._intent_path()
        if _lexists(path):
            path.unlink()
            _fsync_directory(path.parent)

    def _published_names(self, intent: Mapping[str, object]) -> list[str]:
        published = intent.get("published")
        if not isinstance(published, list):
            return []
        return [str(name) for name in published]

    def _mark_published(
        self, intent: dict[str, object], name: str, *, phase: str = "publishing"
    ) -> dict[str, object]:
        published = self._published_names(intent)
        if name not in published:
            published.append(name)
        updated = {**intent, "phase": phase, "published": published}
        self._write_intent(updated)
        return updated

    def _destination_matches_snapshot(self, snapshot: AssetSnapshot) -> bool:
        destination = snapshot.spec.destination
        if not _lexists(destination):
            return False
        if snapshot.spec.kind == "symlink":
            try:
                metadata = destination.lstat()
            except OSError:
                return False
            if (
                not stat.S_ISLNK(metadata.st_mode)
                or metadata.st_uid != self.expected_uid
                or metadata.st_gid != self.expected_gid
                or os.readlink(destination) != str(snapshot.spec.symlink_target)
            ):
                return False
            try:
                _validate_wrapper_target(snapshot.spec, snapshot.sha256)
            except HostAssetInstallError:
                return False
            return True
        try:
            payload, metadata = _read_regular_no_follow(destination, MAX_ASSET_BYTES)
        except HostAssetInstallError:
            return False
        return (
            hashlib.sha256(payload).hexdigest() == snapshot.sha256
            and metadata.st_uid == self.expected_uid
            and metadata.st_gid == self.expected_gid
            and stat.S_IMODE(metadata.st_mode) == snapshot.spec.mode
        )

    def _reject_mismatched_existing(self, snapshots: Sequence[AssetSnapshot]) -> None:
        for snapshot in snapshots:
            if not _lexists(snapshot.spec.destination):
                continue
            if not self._destination_matches_snapshot(snapshot):
                raise HostAssetInstallError("host asset destination already exists")

    def _create_destination_directories(self) -> None:
        for path, mode in (
            (self.etc_root, 0o700),
            (self.systemd_root / "docker.service.d", 0o755),
            (self.systemd_root / "sms-platform.service.d", 0o755),
        ):
            _create_fixed_directory(
                path,
                mode=mode,
                expected_uid=self.expected_uid,
                expected_gid=self.expected_gid,
            )

    def apply(
        self,
        expected_commit: str,
        *,
        confirm_dedicated_production_host: bool,
        confirm_vcenter_storage_reviewed: bool,
    ) -> dict[str, object]:
        """Install only fixed assets; never prepare disks, secrets, or services."""

        if self.effective_uid != 0:
            raise HostAssetInstallError("apply requires root")
        if (
            not confirm_dedicated_production_host
            or not confirm_vcenter_storage_reviewed
        ):
            raise HostAssetInstallError(
                "both production host confirmations are required"
            )
        snapshots = self._inspect_host_readiness(expected_commit)
        self._create_destination_directories()
        with self._exclusive_lock():
            return self._install_or_resume(
                expected_commit, snapshots, allow_fresh=True, action="apply"
            )

    def resume(self, expected_commit: str) -> dict[str, object]:
        """续作持久化首装事务，拒绝覆盖已漂移的目标。"""

        if self.effective_uid != 0:
            raise HostAssetInstallError("resume requires root")
        snapshots = self._inspect_host_readiness(expected_commit)
        self._create_destination_directories()
        with self._exclusive_lock():
            return self._install_or_resume(
                expected_commit, snapshots, allow_fresh=False, action="resume"
            )

    def rollback(
        self,
        expected_commit: str,
        *,
        confirm_rollback_this_install: bool,
    ) -> dict[str, object]:
        """Delete only destinations that still match this install intent."""

        if self.effective_uid != 0:
            raise HostAssetInstallError("rollback requires root")
        if not confirm_rollback_this_install:
            raise HostAssetInstallError("rollback confirmation is required")
        if COMMIT_RE.fullmatch(expected_commit) is None:
            raise HostAssetInstallError(
                "expected commit must be a lowercase 40-character SHA"
            )
        self._require_no_retired_repair()
        self.etc_root.mkdir(parents=True, exist_ok=True)
        with self._exclusive_lock():
            self._require_no_retired_repair()
            if _lexists(self.state_path):
                raise HostAssetInstallError(
                    "completed installation cannot be rolled back"
                )
            intent = self._load_intent()
            if intent is None or str(intent.get("commit")) != expected_commit:
                raise HostAssetInstallError(
                    "install intent is missing or does not match"
                )
            snapshots = {
                snapshot.spec.name: snapshot
                for snapshot in self._source_snapshots(expected_commit)
            }
            removed = 0
            for spec in self.assets:
                if not _lexists(spec.destination):
                    continue
                snapshot = snapshots.get(spec.name)
                if snapshot is None or not self._destination_matches_snapshot(snapshot):
                    continue
                spec.destination.unlink()
                _fsync_directory(spec.destination.parent)
                removed += 1
            self._clear_intent()
            return {
                "action": "rollback",
                "assets_removed": removed,
                "source_commit": expected_commit,
                "status": "rolled_back",
            }

    def _install_or_resume(
        self,
        expected_commit: str,
        snapshots: Sequence[AssetSnapshot],
        *,
        allow_fresh: bool,
        action: str,
    ) -> dict[str, object]:
        self._require_no_retired_repair()
        intent = self._load_intent()
        if intent is None:
            if not allow_fresh:
                raise HostAssetInstallError("install intent is missing")
            self._require_empty_destinations()
            intent = self._intent_payload(expected_commit, snapshots)
            self._write_intent(intent)
        elif str(intent.get("commit")) != expected_commit:
            raise HostAssetInstallError("install intent does not match expected commit")
        else:
            self._reject_mismatched_existing(snapshots)

        staged: list[tuple[Path, AssetSnapshot]] = []
        state_temporary: Path | None = None
        try:
            for snapshot in snapshots:
                if snapshot.spec.kind != "regular":
                    continue
                if self._destination_matches_snapshot(snapshot):
                    intent = self._mark_published(intent, snapshot.spec.name)
                    continue
                if _lexists(snapshot.spec.destination):
                    raise HostAssetInstallError("host asset destination already exists")
                staged.append(
                    (
                        _stage_regular(
                            snapshot.spec.destination,
                            snapshot.payload,
                            mode=snapshot.spec.mode,
                            expected_uid=self.expected_uid,
                            expected_gid=self.expected_gid,
                        ),
                        snapshot,
                    )
                )
            state_temporary = _stage_regular(
                self.state_path,
                _state_payload(expected_commit, snapshots),
                mode=0o600,
                expected_uid=self.expected_uid,
                expected_gid=self.expected_gid,
            )
            for temporary, snapshot in staged:
                _commit_regular_no_replace(temporary, snapshot.spec.destination)
                intent = self._mark_published(intent, snapshot.spec.name)
            wrapper_snapshot = next(
                snapshot for snapshot in snapshots if snapshot.spec.kind == "symlink"
            )
            if self._destination_matches_snapshot(wrapper_snapshot):
                intent = self._mark_published(
                    intent, wrapper_snapshot.spec.name, phase="state"
                )
            elif _lexists(wrapper_snapshot.spec.destination):
                raise HostAssetInstallError("host asset destination already exists")
            else:
                _validate_wrapper_target(wrapper_snapshot.spec, wrapper_snapshot.sha256)
                _commit_symlink_no_replace(
                    wrapper_snapshot.spec,
                    expected_uid=self.expected_uid,
                    expected_gid=self.expected_gid,
                )
                _validate_installed_wrapper(
                    wrapper_snapshot.spec,
                    wrapper_snapshot.sha256,
                    expected_uid=self.expected_uid,
                    expected_gid=self.expected_gid,
                )
                intent = self._mark_published(
                    intent, wrapper_snapshot.spec.name, phase="state"
                )
            _commit_regular_no_replace(state_temporary, self.state_path)
            state_temporary = None
            self._clear_intent()
        finally:
            for temporary, _snapshot in staged:
                temporary.unlink(missing_ok=True)
            if state_temporary is not None:
                state_temporary.unlink(missing_ok=True)
        installed_status = self.status()
        if (
            installed_status.get("status") != "installed"
            or installed_status.get("source_commit") != expected_commit
        ):
            raise HostAssetInstallError(
                "installed host assets failed post-publish verification"
            )
        return {
            "action": action,
            "assets": len(snapshots),
            "source_commit": expected_commit,
            "status": "installed",
        }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "plan/apply 经 sudo 读取非 root checkout 时，SUDO_UID 必须为与项目根 owner "
            "一致的十进制 UID；不会配置 safe.directory。"
            "status 仅在完整 installed 且无漂移时退出 0；absent、installing、"
            "rollback_required、incomplete、drifted 均退出 1。"
        ),
    )
    subparsers = parser.add_subparsers(dest="action", required=True)
    plan = subparsers.add_parser("plan")
    plan.add_argument("--expected-commit", required=True)
    apply = subparsers.add_parser("apply")
    apply.add_argument("--expected-commit", required=True)
    apply.add_argument("--confirm-dedicated-production-host", action="store_true")
    apply.add_argument("--confirm-vcenter-storage-reviewed", action="store_true")
    resume = subparsers.add_parser("resume")
    resume.add_argument("--expected-commit", required=True)
    rollback = subparsers.add_parser("rollback")
    rollback.add_argument("--expected-commit", required=True)
    rollback.add_argument("--confirm-rollback-this-install", action="store_true")
    subparsers.add_parser("status")
    return parser


def _result_exit_code(result: dict[str, object]) -> int:
    successful_results = {
        ("plan", "ready"),
        ("apply", "installed"),
        ("resume", "installed"),
        ("rollback", "rolled_back"),
        ("status", "installed"),
    }
    return (
        0 if (result.get("action"), result.get("status")) in successful_results else 1
    )


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    installer = ProductionHostAssetInstaller()
    try:
        if arguments.action == "plan":
            result = installer.plan(arguments.expected_commit)
        elif arguments.action == "apply":
            result = installer.apply(
                arguments.expected_commit,
                confirm_dedicated_production_host=(
                    arguments.confirm_dedicated_production_host
                ),
                confirm_vcenter_storage_reviewed=(
                    arguments.confirm_vcenter_storage_reviewed
                ),
            )
        elif arguments.action == "resume":
            result = installer.resume(arguments.expected_commit)
        elif arguments.action == "rollback":
            result = installer.rollback(
                arguments.expected_commit,
                confirm_rollback_this_install=arguments.confirm_rollback_this_install,
            )
        else:
            result = installer.status()
    except HostAssetInstallError:
        print(
            json.dumps(
                {"action": arguments.action, "status": "blocked"},
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result, sort_keys=True))
    return _result_exit_code(result)


if __name__ == "__main__":
    raise SystemExit(main())
