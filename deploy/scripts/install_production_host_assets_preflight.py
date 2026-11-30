"""生产宿主资产安装器的宿主就绪预检与状态核验混入类。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from install_production_host_assets_contracts import (  # noqa: E402
    COMMIT_RE,
    FINDMNT_BINARY,
    GIT_BINARY,
    MAX_ASSET_BYTES,
    MAX_INLINE_PREFLIGHT_BYTES,
    MAX_STATE_BYTES,
    PYTHON_BINARY,
    SHA256_RE,
    STATE_SCHEMA_VERSION,
    SYSTEMCTL_BINARY,
    UPGRADE_INTENT_NAME,
    AssetSnapshot,
    AssetSpec,
    CommandResult,
    CommandRunner,
    HostAssetInstallError,
    InstalledState,
    _assert_existing_path_chain_no_symlinks,
    _lexists,
    _read_regular_no_follow,
    _validate_empty_docker_root,
    _validate_existing_directory,
    _validate_installed_wrapper,
    _validated_git_sudo_uid,
)


class _HostAssetPreflightMixin:
    """只读宿主就绪检查、Git 对象核验与安装状态巡检。"""

    source_root: Path
    etc_root: Path
    systemd_root: Path
    local_sbin_root: Path
    docker_root: Path
    state_path: Path
    runner: CommandRunner
    expected_uid: int
    expected_gid: int
    effective_uid: int
    raw_sudo_uid: str | None
    assets: tuple[AssetSpec, ...]

    def _load_intent(self) -> dict[str, object] | None:
        raise NotImplementedError

    def _git(self, *arguments: str, git_sudo_uid: str | None) -> CommandResult:
        return self.runner.run(
            (
                GIT_BINARY,
                "-C",
                str(self.source_root),
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.untrackedCache=false",
                *arguments,
            ),
            git_sudo_uid=git_sudo_uid,
        )

    def _source_snapshots(self, expected_commit: str) -> tuple[AssetSnapshot, ...]:
        """Bind every working-tree asset to the clean expected Git commit."""

        if COMMIT_RE.fullmatch(expected_commit) is None:
            raise HostAssetInstallError(
                "expected commit must be a lowercase 40-character SHA"
            )
        try:
            _assert_existing_path_chain_no_symlinks(self.source_root)
            source_metadata = self.source_root.lstat()
        except HostAssetInstallError as exc:
            raise HostAssetInstallError("source root is unsafe") from exc
        except OSError as exc:
            raise HostAssetInstallError("source root is unsafe") from exc
        if not stat.S_ISDIR(source_metadata.st_mode) or stat.S_ISLNK(
            source_metadata.st_mode
        ):
            raise HostAssetInstallError("source root is unsafe")
        git_sudo_uid = _validated_git_sudo_uid(
            source_owner_uid=source_metadata.st_uid,
            effective_uid=self.effective_uid,
            raw_sudo_uid=self.raw_sudo_uid,
        )
        head = self._git(
            "rev-parse", "--verify", "HEAD^{commit}", git_sudo_uid=git_sudo_uid
        )
        object_type = self._git(
            "cat-file", "-t", expected_commit, git_sudo_uid=git_sudo_uid
        )
        clean = self._git(
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            git_sudo_uid=git_sudo_uid,
        )
        if (
            head.returncode != 0
            or head.stdout != f"{expected_commit}\n".encode("ascii")
            or object_type.returncode != 0
            or object_type.stdout != b"commit\n"
            or clean.returncode != 0
            or clean.stdout != b""
        ):
            raise HostAssetInstallError(
                "source checkout is not the clean expected commit"
            )

        snapshots: list[AssetSnapshot] = []
        for spec in self.assets:
            source = self.source_root / spec.source_relative
            payload, metadata = _read_regular_no_follow(source, MAX_ASSET_BYTES)
            if stat.S_IMODE(metadata.st_mode) != int(spec.git_mode[-3:], 8):
                raise HostAssetInstallError(
                    "source asset mode does not match the contract"
                )
            tree = self._git(
                "ls-tree",
                "-z",
                expected_commit,
                "--",
                spec.source_relative.as_posix(),
                git_sudo_uid=git_sudo_uid,
            )
            fields, separator, observed_path = tree.stdout.partition(b"\t")
            metadata_fields = fields.split()
            if (
                tree.returncode != 0
                or separator != b"\t"
                or observed_path
                != spec.source_relative.as_posix().encode("ascii") + b"\0"
                or len(metadata_fields) != 3
                or metadata_fields[0] != spec.git_mode.encode("ascii")
                or metadata_fields[1] != b"blob"
                or re.fullmatch(rb"[0-9a-f]{40,64}", metadata_fields[2]) is None
            ):
                raise HostAssetInstallError(
                    "source asset is not a regular file in the expected commit"
                )
            committed = self._git(
                "cat-file",
                "blob",
                f"{expected_commit}:{spec.source_relative.as_posix()}",
                git_sudo_uid=git_sudo_uid,
            )
            if committed.returncode != 0 or committed.stdout != payload:
                raise HostAssetInstallError(
                    "source asset bytes do not match the expected commit"
                )
            snapshots.append(
                AssetSnapshot(
                    spec=spec,
                    payload=payload,
                    sha256=hashlib.sha256(payload).hexdigest(),
                )
            )
        return tuple(snapshots)

    def _require_storage_ready(self, snapshots: Sequence[AssetSnapshot]) -> None:
        snapshot = next(
            (item for item in snapshots if item.spec.name == "storage-preflight"),
            None,
        )
        if snapshot is None or len(snapshot.payload) > MAX_INLINE_PREFLIGHT_BYTES:
            raise HostAssetInstallError(
                "verified production storage preflight is unavailable"
            )
        try:
            verified_source = snapshot.payload.decode("utf-8", errors="strict")
        except UnicodeError as exc:
            raise HostAssetInstallError(
                "verified production storage preflight is unavailable"
            ) from exc
        if "\x00" in verified_source:
            raise HostAssetInstallError(
                "verified production storage preflight is unavailable"
            )
        result = self.runner.run(
            (
                PYTHON_BINARY,
                "-I",
                "-c",
                verified_source,
                "--mode",
                "startup",
            )
        )
        if result.returncode != 0:
            raise HostAssetInstallError("production storage preflight did not pass")

    def _require_empty_docker_root(self) -> None:
        filesystem = self._require_safe_docker_root()
        _validate_empty_docker_root(
            self.docker_root,
            filesystem=filesystem,
            expected_uid=self.expected_uid,
            expected_gid=self.expected_gid,
            exact_mode=0o710,
        )

    def _require_safe_docker_root(self) -> str:
        """Require the fixed Docker mount ownership and mode without requiring empty."""

        result = self.runner.run(
            (
                FINDMNT_BINARY,
                "--noheadings",
                "--output",
                "FSTYPE",
                "--target",
                str(self.docker_root),
            )
        )
        try:
            filesystem = result.stdout.decode("ascii", errors="strict").strip()
        except UnicodeError as exc:
            raise HostAssetInstallError(
                "Docker root filesystem is unavailable"
            ) from exc
        if result.returncode != 0 or filesystem not in {"ext4", "xfs"}:
            raise HostAssetInstallError("Docker root filesystem is unavailable")
        _assert_existing_path_chain_no_symlinks(self.docker_root)
        try:
            _validate_existing_directory(
                self.docker_root,
                expected_uid=self.expected_uid,
                expected_gid=self.expected_gid,
                exact_mode=0o710,
            )
        except HostAssetInstallError as exc:
            raise HostAssetInstallError("Docker root is unsafe") from exc
        return filesystem

    def _require_docker_units_masked_inactive(self) -> None:
        for unit in ("docker.service", "docker.socket", "containerd.service"):
            load = self.runner.run(
                (
                    SYSTEMCTL_BINARY,
                    "show",
                    "--property=LoadState",
                    "--value",
                    unit,
                )
            )
            active = self.runner.run((SYSTEMCTL_BINARY, "is-active", unit))
            if (
                load.returncode != 0
                or load.stdout.strip() != b"masked"
                or active.returncode != 3
                or active.stdout.strip() != b"inactive"
            ):
                raise HostAssetInstallError(
                    "Docker service, socket, and containerd must be masked and inactive"
                )

    def _require_services_inactive(self) -> None:
        self._require_docker_units_masked_inactive()
        self._require_production_test_boundary()

        platform_load = self.runner.run(
            (
                SYSTEMCTL_BINARY,
                "show",
                "--property=LoadState",
                "--value",
                "sms-platform.service",
            )
        )
        platform_active = self.runner.run(
            (SYSTEMCTL_BINARY, "is-active", "sms-platform.service")
        )
        platform_absent = (
            platform_load.returncode == 0
            and platform_load.stdout.strip() == b"not-found"
            and platform_active.returncode in {3, 4}
            and platform_active.stdout.strip() in {b"inactive", b"unknown"}
        )
        if not platform_absent:
            raise HostAssetInstallError(
                "the not-yet-installed platform unit must be absent"
            )

    def _require_production_test_boundary(self) -> None:
        """生产宿主不得携带 test marker 或 development-only root unit。"""

        if _lexists(self.etc_root / "test-host") or _lexists(
            self.systemd_root / "vendor-control-agent.service"
        ):
            raise HostAssetInstallError(
                "development-only vendor control assets must be absent"
            )
        load = self.runner.run(
            (
                SYSTEMCTL_BINARY,
                "show",
                "--property=LoadState",
                "--value",
                "vendor-control-agent.service",
            )
        )
        active = self.runner.run(
            (
                SYSTEMCTL_BINARY,
                "show",
                "--property=ActiveState",
                "--value",
                "vendor-control-agent.service",
            )
        )
        if (
            load.returncode != 0
            or load.stdout.strip() != b"not-found"
            or active.returncode != 0
            or active.stdout.strip() != b"inactive"
        ):
            raise HostAssetInstallError(
                "development-only vendor control unit must be absent"
            )

    def _require_empty_destinations(self) -> None:
        destinations = [snapshot.destination for snapshot in self.assets]
        destinations.append(self.state_path)
        if any(_lexists(destination) for destination in destinations):
            raise HostAssetInstallError("host asset destination already exists")

    def _validate_plan_directories(self) -> None:
        for path in (self.systemd_root, self.local_sbin_root):
            _assert_existing_path_chain_no_symlinks(path)
            _validate_existing_directory(
                path,
                expected_uid=self.expected_uid,
                expected_gid=self.expected_gid,
            )
        for path, mode in (
            (self.etc_root, 0o700),
            (self.systemd_root / "docker.service.d", 0o755),
            (self.systemd_root / "sms-platform.service.d", 0o755),
        ):
            if _lexists(path):
                _assert_existing_path_chain_no_symlinks(path)
                _validate_existing_directory(
                    path,
                    expected_uid=self.expected_uid,
                    expected_gid=self.expected_gid,
                    exact_mode=mode,
                )
            else:
                _assert_existing_path_chain_no_symlinks(path.parent)

    def _require_no_retired_repair(self) -> None:
        """旧修复事务和中断暂存文件只保留，不得被当前首装路径接管。"""

        if _lexists(self.etc_root / UPGRADE_INTENT_NAME):
            raise HostAssetInstallError("retired host asset repair requires recovery")
        try:
            with os.scandir(self.etc_root) as entries:
                if any(
                    entry.name.startswith(f".{UPGRADE_INTENT_NAME}.")
                    and entry.name.endswith(".tmp")
                    for entry in entries
                ):
                    raise HostAssetInstallError(
                        "retired host asset repair requires recovery"
                    )
        except FileNotFoundError:
            return
        except OSError as exc:
            raise HostAssetInstallError(
                "host asset transaction is unavailable"
            ) from exc

    def _inspect_host_readiness(
        self, expected_commit: str
    ) -> tuple[AssetSnapshot, ...]:
        self._require_no_retired_repair()
        snapshots = self._source_snapshots(expected_commit)
        self._validate_plan_directories()
        self._require_storage_ready(snapshots)
        self._require_services_inactive()
        self._require_empty_docker_root()
        return snapshots

    def _inspect_plan(self, expected_commit: str) -> tuple[AssetSnapshot, ...]:
        snapshots = self._inspect_host_readiness(expected_commit)
        self._require_empty_destinations()
        return snapshots

    def plan(self, expected_commit: str) -> dict[str, object]:
        """只读检查当前首装条件并返回有界计划。"""

        self._inspect_plan(expected_commit)
        return {
            "action": "plan",
            "assets": len(self.assets),
            "source_commit": expected_commit,
            "status": "ready",
        }

    def _validated_state_manifest(self) -> InstalledState:
        payload, metadata = _read_regular_no_follow(self.state_path, MAX_STATE_BYTES)
        if (
            metadata.st_uid != self.expected_uid
            or metadata.st_gid != self.expected_gid
            or stat.S_IMODE(metadata.st_mode) != 0o600
        ):
            raise HostAssetInstallError("host asset state file is unsafe")
        try:
            state = json.loads(payload)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise HostAssetInstallError("host asset state file is invalid") from exc
        if not isinstance(state, dict):
            raise HostAssetInstallError("host asset state file is invalid")
        commit = state.get("source_commit")
        raw_assets = state.get("assets")
        if (
            state.get("schema_version") != STATE_SCHEMA_VERSION
            or not isinstance(commit, str)
            or COMMIT_RE.fullmatch(commit) is None
            or not isinstance(raw_assets, list)
            or len(raw_assets) != len(self.assets)
        ):
            raise HostAssetInstallError("host asset state file is invalid")
        by_name: dict[str, Mapping[str, object]] = {}
        for item in raw_assets:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                raise HostAssetInstallError("host asset state file is invalid")
            by_name[item["name"]] = item
        if len(by_name) != len(self.assets):
            raise HostAssetInstallError("host asset state file is invalid")
        for spec in self.assets:
            item = by_name.get(spec.name)
            if item is None:
                raise HostAssetInstallError("host asset state file is invalid")
            item_sha256 = item.get("sha256")
            if (
                not isinstance(item_sha256, str)
                or SHA256_RE.fullmatch(item_sha256) is None
            ):
                raise HostAssetInstallError("host asset state file is invalid")
            expected_item: dict[str, object] = {
                "destination": str(spec.destination),
                "kind": spec.kind,
                "mode": f"{spec.mode:04o}",
                "name": spec.name,
                "sha256": item_sha256,
            }
            if spec.symlink_target is not None:
                expected_item["target"] = str(spec.symlink_target)
            if item != expected_item:
                raise HostAssetInstallError("host asset state file is invalid")
        return InstalledState(
            commit=commit,
            assets_by_name=by_name,
        )

    def _destination_matches_state_item(
        self, spec: AssetSpec, item: Mapping[str, object]
    ) -> bool:
        item_sha256 = item.get("sha256")
        if not isinstance(item_sha256, str) or SHA256_RE.fullmatch(item_sha256) is None:
            return False
        if spec.kind == "symlink":
            try:
                _validate_installed_wrapper(
                    spec,
                    item_sha256,
                    expected_uid=self.expected_uid,
                    expected_gid=self.expected_gid,
                )
            except HostAssetInstallError:
                return False
            return True
        try:
            payload, metadata = _read_regular_no_follow(
                spec.destination, MAX_ASSET_BYTES
            )
        except HostAssetInstallError:
            return False
        return (
            hashlib.sha256(payload).hexdigest() == item_sha256
            and metadata.st_uid == self.expected_uid
            and metadata.st_gid == self.expected_gid
            and stat.S_IMODE(metadata.st_mode) == spec.mode
        )

    def _require_state_destinations_exact(self, state: InstalledState) -> None:
        for spec in self.assets:
            item = state.assets_by_name[spec.name]
            if not self._destination_matches_state_item(spec, item):
                raise HostAssetInstallError("installed host asset has drifted")

    def status(self) -> dict[str, object]:
        """Inspect the commit-last state and every installed asset without mutation."""

        present = [asset for asset in self.assets if _lexists(asset.destination)]
        try:
            self._require_no_retired_repair()
            self._require_production_test_boundary()
        except (HostAssetInstallError, OSError):
            return {
                "action": "status",
                "assets_present": len(present),
                "status": "drifted",
            }
        intent = self._load_intent()
        if not _lexists(self.state_path):
            if intent is not None:
                return {
                    "action": "status",
                    "assets_present": len(present),
                    "status": "installing",
                }
            return {
                "action": "status",
                "assets_present": len(present),
                "status": "absent" if not present else "rollback_required",
            }
        try:
            state = self._validated_state_manifest()
            self._require_state_destinations_exact(state)
        except (HostAssetInstallError, OSError):
            return {
                "action": "status",
                "assets_present": len(present),
                "status": "drifted",
            }
        return {
            "action": "status",
            "assets_present": len(present),
            "source_commit": state.commit,
            "status": "installed",
        }
