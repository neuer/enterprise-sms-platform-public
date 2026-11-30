#!/usr/bin/python3 -I
"""Fail-closed, operator-driven provisioning of the production data VMDKs.

This is a one-time production-host tool.  It is deliberately not imported by the
application, Compose wrapper, release manager, or server-update workflow.
"""

from __future__ import annotations

import argparse
import ctypes as ctypes
import errno as errno
import fcntl as fcntl
import hashlib as hashlib
import json
import os
import re
import stat
import struct as struct
import subprocess as subprocess
import sys
import uuid as uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TextIO, cast

_ENTRY_PATH = Path(__file__)
_INSTALLED_PATH = Path("/usr/local/sbin/sms-production-storage-init")
_MODULE_DIR = (
    Path("/usr/local/libexec/sms-platform/storage-init")
    if _ENTRY_PATH == _INSTALLED_PATH
    else _ENTRY_PATH.resolve().parent
)
if str(_MODULE_DIR) not in sys.path:
    sys.path.insert(0, str(_MODULE_DIR))

sys.modules.setdefault("initialize_production_storage", sys.modules[__name__])

import initialize_production_storage_contracts as _contracts  # noqa: E402
import initialize_production_storage_io as _io  # noqa: E402
from initialize_production_storage_contracts import (  # noqa: E402
    AT_FDCWD,
    BLKGETSIZE64,
    BLKID_BINARY,
    BOOT_ID_PATH,
    BY_ID_BASENAME_RE,
    CANONICAL_UUID_RE,
    COMMAND_TIMEOUT_SECONDS,
    DATA_ROLES,
    DATA_SPECS,
    DM_LVM_BY_ID_BASENAME_RE,
    DOCKER_BIND_MOUNT_SPECS,
    DOCKER_VOLUME_ROOT,
    EFI_SYSTEM_PARTITION_GUID,
    EXPECTED_FINDMNT_CLEAN_SUMMARY,
    EXPECTED_FINDMNT_SWAP_WARNING_STDERR,
    EXPECTED_FINDMNT_SWAP_WARNING_STDOUT,
    FAT_UUID_RE,
    FINDMNT_BINARY,
    FSTAB_PATH,
    GIB,
    HOST_ROOT_PATH,
    INSTALLED_ENTRYPOINT,
    INSTALLED_MODULE_DIR,
    INTENT_PATH,
    INTENT_SCHEMA_VERSION,
    LINUX_FILESYSTEM_PARTITION_GUID,
    LOCK_PATH,
    LSBLK_BINARY,
    LVM_IDENTIFIER_RE,
    MACHINE_ID_PATH,
    MAJOR_MINOR_RE,
    MANIFEST_DEFAULT,
    MAX_COMMAND_OUTPUT_BYTES,
    MAX_CONTROL_FILE_BYTES,
    MAX_FSTAB_BYTES,
    MAX_MANIFEST_BYTES,
    MKFS_TIMEOUT_SECONDS,
    MKFS_XFS_BINARY,
    MOUNT_BINARY,
    OS_BOOT_PARTITION_BYTES,
    OS_BOOT_PARTITION_NUMBER,
    OS_BOOT_PARTITION_START_SECTOR,
    OS_EFI_PARTITION_BYTES,
    OS_EFI_PARTITION_NUMBER,
    OS_EFI_PARTITION_START_SECTOR,
    OS_LAYOUT_TAIL_TOLERANCE_BYTES,
    OS_LOGICAL_SECTOR_BYTES,
    OS_LVM_PARTITION_BASELINE_BYTES,
    OS_LVM_PARTITION_NUMBER,
    OS_LVM_PARTITION_START_SECTOR,
    OS_RELEASE_PATH,
    OS_ROOT_FILESYSTEM_MINIMUM_BYTES,
    OS_ROOT_FILESYSTEM_MINIMUM_LV_PERCENT,
    OS_ROOT_LV_BASELINE_BYTES,
    OS_ROOT_LV_PATH,
    PID1_COMM_PATH,
    PID1_MOUNT_NS,
    PID1_ROOT_PATH,
    PLAN_SCHEMA_VERSION,
    PROC_SWAPS_PATH,
    PRODUCT_UUID_PATH,
    PSEUDO_FSTAB_TYPES,
    RENAME_NOREPLACE,
    ROLE_SPECS,
    SAFE_CHANGE_ID_RE,
    SAFE_FSTAB_TOKEN_RE,
    SAFE_IDENTITY_RE,
    SAFE_REVIEWER_RE,
    SAMPLE_BYTES,
    SAMPLE_COUNT,
    SCHEMA_VERSION,
    SELF_MOUNT_NS,
    SMS_STORAGE_ROOT,
    SPECS_BY_ROLE,
    STATE_PATH,
    STATE_SCHEMA_VERSION,
    SUBMODULE_FILENAMES,
    SWAP_ACTIVE_HEADER_MAX_BYTES,
    SWAP_FILE_BYTES,
    SWAP_FILE_PATH,
    SYS_VENDOR_PATH,
    SYSTEMCTL_BINARY,
    SYSTEMD_DETECT_VIRT_BINARY,
    TIMEDATECTL_BINARY,
    UDEVADM_BINARY,
    WIPEFS_BINARY,
    XFS_INFO_BINARY,
    XFS_UUID_RE,
    BlockNode,
    CommandResult,
    CommandRunner,
    ConfirmationReader,
    DataRole,
    DeviceObservation,
    DirectorySpec,
    DockerBindMountSpec,
    LivePlan,
    ManifestDevice,
    Phase,
    Role,
    RoleSpec,
    StorageInitializationError,
    StorageManifest,
    _canonical_json,
    _ips,
    _sha256,
    parse_lsblk,
    parse_manifest,
)
from initialize_production_storage_execution import _StorageExecutionMixin  # noqa: E402
from initialize_production_storage_io import (  # noqa: E402
    SubprocessRunner,
    TtyConfirmationReader,
    render_fstab,
)

__all__ = [
    "AT_FDCWD", "BLKGETSIZE64", "BLKID_BINARY", "BOOT_ID_PATH", "BY_ID_BASENAME_RE",
    "CANONICAL_UUID_RE", "COMMAND_TIMEOUT_SECONDS", "DATA_ROLES", "DATA_SPECS",
    "DM_LVM_BY_ID_BASENAME_RE", "DOCKER_BIND_MOUNT_SPECS", "DOCKER_VOLUME_ROOT",
    "EFI_SYSTEM_PARTITION_GUID", "EXPECTED_FINDMNT_CLEAN_SUMMARY",
    "EXPECTED_FINDMNT_SWAP_WARNING_STDERR", "EXPECTED_FINDMNT_SWAP_WARNING_STDOUT",
    "FAT_UUID_RE", "FINDMNT_BINARY", "FSTAB_PATH", "GIB", "HOST_ROOT_PATH",
    "INSTALLED_ENTRYPOINT", "INSTALLED_MODULE_DIR", "INTENT_PATH",
    "INTENT_SCHEMA_VERSION", "LINUX_FILESYSTEM_PARTITION_GUID",
    "LOCK_PATH", "LSBLK_BINARY", "LVM_IDENTIFIER_RE", "MACHINE_ID_PATH",
    "MAJOR_MINOR_RE", "MANIFEST_DEFAULT", "MAX_COMMAND_OUTPUT_BYTES",
    "MAX_CONTROL_FILE_BYTES", "MAX_FSTAB_BYTES", "MAX_MANIFEST_BYTES",
    "MKFS_TIMEOUT_SECONDS", "MKFS_XFS_BINARY", "MOUNT_BINARY",
    "OS_BOOT_PARTITION_BYTES", "OS_BOOT_PARTITION_NUMBER",
    "OS_BOOT_PARTITION_START_SECTOR", "OS_EFI_PARTITION_BYTES",
    "OS_EFI_PARTITION_NUMBER", "OS_EFI_PARTITION_START_SECTOR",
    "OS_LAYOUT_TAIL_TOLERANCE_BYTES", "OS_LOGICAL_SECTOR_BYTES",
    "OS_LVM_PARTITION_BASELINE_BYTES", "OS_LVM_PARTITION_NUMBER",
    "OS_LVM_PARTITION_START_SECTOR", "OS_RELEASE_PATH",
    "OS_ROOT_FILESYSTEM_MINIMUM_BYTES", "OS_ROOT_FILESYSTEM_MINIMUM_LV_PERCENT",
    "OS_ROOT_LV_BASELINE_BYTES", "OS_ROOT_LV_PATH", "PID1_COMM_PATH",
    "PID1_MOUNT_NS", "PID1_ROOT_PATH", "PLAN_SCHEMA_VERSION", "PROC_SWAPS_PATH",
    "PRODUCT_UUID_PATH", "PSEUDO_FSTAB_TYPES", "RENAME_NOREPLACE", "ROLE_SPECS",
    "SAFE_CHANGE_ID_RE", "SAFE_FSTAB_TOKEN_RE", "SAFE_IDENTITY_RE",
    "SAFE_REVIEWER_RE", "SAMPLE_BYTES", "SAMPLE_COUNT", "SCHEMA_VERSION",
    "SELF_MOUNT_NS", "SMS_STORAGE_ROOT", "SPECS_BY_ROLE", "STATE_PATH",
    "STATE_SCHEMA_VERSION", "SUBMODULE_FILENAMES", "SWAP_ACTIVE_HEADER_MAX_BYTES",
    "SWAP_FILE_BYTES", "SWAP_FILE_PATH", "SYSTEMCTL_BINARY", "SYSTEMD_DETECT_VIRT_BINARY",
    "SYS_VENDOR_PATH", "TIMEDATECTL_BINARY", "UDEVADM_BINARY", "WIPEFS_BINARY",
    "XFS_INFO_BINARY", "XFS_UUID_RE", "BlockNode", "CommandResult",
    "CommandRunner", "ConfirmationReader", "DataRole", "DeviceObservation",
    "DirectorySpec", "DockerBindMountSpec", "LivePlan", "ManifestDevice", "Phase",
    "ProductionStorageInitializer", "Role", "RoleSpec", "StorageInitializationError",
    "StorageManifest", "SubprocessRunner", "TtyConfirmationReader", "main",
    "parse_lsblk", "parse_manifest", "render_fstab",
]

# 保留既有模块级内部原语符号，兼容外部脚本及测试 monkeypatch。
_ancestor_chain = _contracts._ancestor_chain
_assert_fstab_target_paths_safe = _io._assert_fstab_target_paths_safe
_assert_path_chain = _io._assert_path_chain
_assert_same_directory_object = _io._assert_same_directory_object
_atomic_create = _io._atomic_create
_atomic_write = _io._atomic_write
_control_payload = _io._control_payload
_create_fixed_directory = _io._create_fixed_directory
_directory_identity_without_symlinks = _io._directory_identity_without_symlinks
_directory_is_empty = _io._directory_is_empty
_findmnt_verify_output_is_accepted = _contracts._findmnt_verify_output_is_accepted
_flatten_nodes = _contracts._flatten_nodes
_fsync_directory = _io._fsync_directory
_fsync_existing_regular_secure = _io._fsync_existing_regular_secure
_is_exact_swap_fstab_fields = _io._is_exact_swap_fstab_fields
_is_root_lvm_fstab_source = _io._is_root_lvm_fstab_source
_parse_any_canonical_uuid = _contracts._parse_any_canonical_uuid
_parse_block_node = _contracts._parse_block_node
_parse_bool = _contracts._parse_bool
_parse_canonical_uuid = _contracts._parse_canonical_uuid
_parse_mountpoints = _contracts._parse_mountpoints
_parse_nonnegative_int = _contracts._parse_nonnegative_int
_parse_not_after = _contracts._parse_not_after
_parse_optional_nonnegative_int = _contracts._parse_optional_nonnegative_int
_read_regular_secure = _io._read_regular_secure
_rename_noreplace = _io._rename_noreplace
_renameat2 = _io._renameat2
_safe_by_id = _contracts._safe_by_id
_safe_identity_digest = _contracts._safe_identity_digest


class ProductionStorageInitializer(_StorageExecutionMixin):
    """Plan, apply, resume and inspect the fixed production storage contract."""

    def _verify_all_xfs_ftype(self) -> None:
        data_specs: tuple[RoleSpec, ...] = _ips().DATA_SPECS
        for spec in data_specs:
            self._verify_xfs_ftype(spec.mount_path)

    def _assert_exact_data_mountpoints(
        self,
        observations: Mapping[Role, DeviceObservation],
        *,
        allow_runtime_docker_binds: bool = False,
    ) -> None:
        ips = _ips()
        data_roles: tuple[DataRole, ...] = ips.DATA_ROLES
        data_specs: tuple[RoleSpec, ...] = ips.DATA_SPECS
        bind_specs: tuple[DockerBindMountSpec, ...] = ips.DOCKER_BIND_MOUNT_SPECS
        approved_by_role: dict[DataRole, dict[str, DockerBindMountSpec]] = {
            role: {} for role in data_roles
        }
        for bind_spec in bind_specs:
            approved_by_role[bind_spec.role][str(bind_spec.target_path)] = bind_spec
        for spec in data_specs:
            role = cast(DataRole, spec.role)
            observation = observations[role]
            actual = observation.mountpoints
            main_mount = str(spec.mount_path)
            if len(actual) != len(set(actual)) or main_mount not in actual:
                raise StorageInitializationError("unexpected_data_device_mountpoint")
            extras = set(actual) - {main_mount}
            if not allow_runtime_docker_binds:
                if extras:
                    raise StorageInitializationError("unexpected_data_device_mountpoint")
                continue
            approved = approved_by_role[role]
            if not extras <= set(approved):
                raise StorageInitializationError("unexpected_data_device_mountpoint")
            for target in sorted(extras):
                self._verify_runtime_docker_bind_mount(approved[target], observation)

    def _verify_runtime_docker_bind_mount(
        self,
        bind_spec: DockerBindMountSpec,
        observation: DeviceObservation,
    ) -> None:
        os_mod = _ips().os
        try:
            metadata = bind_spec.target_path.lstat()
            canonical = bind_spec.target_path.resolve(strict=True)
        except OSError as exc:
            raise StorageInitializationError(
                "docker_bind_mount_contract_mismatch"
            ) from exc
        record = self._findmnt_record(bind_spec.target_path)
        options = record.get("options")
        if (
            canonical != bind_spec.target_path
            or not stat.S_ISDIR(metadata.st_mode)
            or stat.S_ISLNK(metadata.st_mode)
            or f"{os_mod.major(metadata.st_dev)}:{os_mod.minor(metadata.st_dev)}"
            != observation.major_minor
            or record.get("target") != str(bind_spec.target_path)
            or record.get("fstype") != "xfs"
            or record.get("fsroot") != str(bind_spec.filesystem_root)
            or record.get("maj:min") != observation.major_minor
            or not isinstance(options, str)
            or not {"rw", "nodev", "nosuid"} <= set(options.split(","))
            or "ro" in set(options.split(","))
        ):
            raise StorageInitializationError("docker_bind_mount_contract_mismatch")

    def _verify_final_layout(
        self,
        plan: Mapping[str, object],
        *,
        allow_device_growth: bool = False,
        allow_runtime_docker_binds: bool = False,
    ) -> dict[Role, DeviceObservation]:
        ips = _ips()
        data_roles: tuple[DataRole, ...] = ips.DATA_ROLES
        data_specs: tuple[RoleSpec, ...] = ips.DATA_SPECS
        self._assert_storage_parent_contract(allow_missing=False)
        if plan.get("root_filesystem_uuid") != self._root_filesystem_uuid():
            raise StorageInitializationError("root_filesystem_uuid_changed")
        manifest = self._manifest_from_plan(plan)
        self._active_manifest = manifest
        observations = self._observe_devices(
            manifest,
            require_blank=frozenset(),
            allow_expected_filesystems=frozenset(data_roles),
            allow_device_growth=allow_device_growth,
        )
        self._assert_stable_plan_devices(
            plan, observations, allow_device_growth=allow_device_growth
        )
        plan_digest = _sha256(_canonical_json(plan))
        backup_path = (
            self.fstab_path.parent / f"fstab.sms-platform.{plan_digest[:16]}.bak"
        )
        original, _ = cast(
            tuple[bytes, os.stat_result],
            ips._read_regular_secure(
                backup_path,
                maximum_bytes=ips.MAX_FSTAB_BYTES,
                expected_uid=0,
                modes=frozenset({0o600}),
            ),
        )
        plan_fstab = plan.get("fstab")
        if (
            not isinstance(plan_fstab, dict)
            or plan_fstab.get("sha256") != _sha256(original)
        ):
            raise StorageInitializationError("fstab_backup_mismatch")
        current, _ = cast(
            tuple[bytes, os.stat_result],
            ips._read_regular_secure(
                self.fstab_path,
                maximum_bytes=ips.MAX_FSTAB_BYTES,
                expected_uid=0,
                modes=frozenset({0o600, 0o644}),
            ),
        )
        ips._assert_fstab_target_paths_safe(current)
        if current != ips.render_fstab(original, manifest, plan_digest):
            raise StorageInitializationError("fstab_live_state_mismatch")
        self._assert_exact_data_mountpoints(
            observations, allow_runtime_docker_binds=allow_runtime_docker_binds
        )
        for spec in data_specs:
            self._verify_expected_filesystem(
                cast(DataRole, spec.role), observations[spec.role].by_id
            )
            self._verify_mount(cast(DataRole, spec.role), observations[spec.role])
            mount_metadata = spec.mount_path.lstat()
            if (
                not stat.S_ISDIR(mount_metadata.st_mode)
                or stat.S_ISLNK(mount_metadata.st_mode)
                or mount_metadata.st_uid != spec.mount_uid
                or mount_metadata.st_gid != spec.mount_gid
                or stat.S_IMODE(mount_metadata.st_mode) != spec.mount_mode
            ):
                raise StorageInitializationError("mountpoint_contract_mismatch")
            for directory in spec.directories:
                metadata = directory.path.lstat()
                if (
                    not stat.S_ISDIR(metadata.st_mode)
                    or stat.S_ISLNK(metadata.st_mode)
                    or metadata.st_uid != directory.uid
                    or metadata.st_gid != directory.gid
                    or stat.S_IMODE(metadata.st_mode) != directory.mode
                    or metadata.st_dev != mount_metadata.st_dev
                ):
                    raise StorageInitializationError("directory_contract_mismatch")
        self._verify_all_xfs_ftype()
        return observations

    def _continue(self, intent: dict[str, object]) -> dict[str, object]:
        ips = _ips()
        data_roles: tuple[DataRole, ...] = ips.DATA_ROLES
        plan = cast(Mapping[str, object], intent["plan"])
        formatted = cast(list[DataRole], intent["formatted"])
        current_role = cast(DataRole | None, intent["current_role"])
        if not formatted and current_role is None and intent.get("fstab") is None:
            initial_observations, _complete = self._phase_observations(
                intent, current_role_may_be_complete=False
            )
            self._ensure_mountpoints(initial_observations)
        if current_role is not None:
            observations, complete = self._phase_observations(
                intent, current_role_may_be_complete=True
            )
            if not complete:
                self._format_role(current_role, observations[current_role])
            formatted.append(current_role)
            intent = {
                **intent,
                "current_role": None,
                "formatted": formatted,
                "phase": "formatted",
            }
            self._write_intent(intent)

        for role in data_roles[len(formatted) :]:
            intent = {**intent, "current_role": role, "phase": "formatting"}
            self._write_intent(intent)
            observations, complete = self._phase_observations(
                intent, current_role_may_be_complete=True
            )
            if not complete:
                self._format_role(role, observations[role])
            formatted = [*formatted, role]
            intent = {
                **intent,
                "current_role": None,
                "formatted": formatted,
                "phase": "formatted",
            }
            self._write_intent(intent)

        all_formatted = self._observe_devices(
            self._active_manifest,
            require_blank=frozenset(),
            allow_expected_filesystems=frozenset(data_roles),
        )
        self._assert_stable_plan_devices(plan, all_formatted)
        for role in data_roles:
            self._verify_xfs_ftype(all_formatted[role].by_id)
        fstab_info = intent.get("fstab")
        if fstab_info is None:
            self._inspect_mountpoint_candidates()
            intent, original, expected = self._prepare_fstab_intent(intent)
            fstab_info = cast(dict[str, object], intent["fstab"])
        else:
            if not isinstance(fstab_info, dict):
                raise StorageInitializationError("intent_invalid")
            backup_path = Path(cast(str, fstab_info["backup_path"]))
            has_backup = bool(ips.os.path.lexists(backup_path))
            original, _ = cast(
                tuple[bytes, os.stat_result],
                ips._read_regular_secure(
                    backup_path if has_backup else self.fstab_path,
                    maximum_bytes=ips.MAX_FSTAB_BYTES,
                    expected_uid=0,
                    modes=frozenset({0o600}) if has_backup else frozenset({0o600, 0o644}),
                ),
            )
            expected = cast(
                bytes,
                ips.render_fstab(
                    original, self._active_manifest, cast(str, intent["plan_sha256"])
                ),
            )
            if (
                _sha256(original) != fstab_info.get("original_sha256")
                or _sha256(expected) != fstab_info.get("expected_sha256")
            ):
                raise StorageInitializationError("fstab_intent_mismatch")

        assert isinstance(fstab_info, dict)
        backup_path = Path(cast(str, fstab_info["backup_path"]))
        self._secure_backup(backup_path, original)
        self._replace_fstab(
            original=original,
            expected=expected,
            original_inode=cast(int, fstab_info["original_inode"]),
        )
        intent = {**intent, "phase": "fstab_written"}
        self._write_intent(intent)

        observations = self._observe_devices(
            self._active_manifest,
            require_blank=frozenset(),
            allow_expected_filesystems=frozenset(data_roles),
        )
        self._assert_stable_plan_devices(plan, observations)
        self._ensure_mountpoints(observations)
        mounted = cast(list[DataRole], intent["mounted"])
        for role in data_roles:
            intent = {**intent, "phase": "mounting"}
            self._write_intent(intent)
            self._mount_role(role, observations[role])
            if role not in mounted:
                mounted = [*mounted, role]
            intent = {**intent, "mounted": mounted, "phase": "mounting"}
            self._write_intent(intent)

        intent = {**intent, "phase": "directories"}
        self._write_intent(intent)
        self._set_mount_permissions_and_directories(observations)
        intent = {**intent, "directories_complete": True, "phase": "verifying"}
        self._write_intent(intent)
        self._verify_final_layout(plan)
        state: dict[str, object] = {
            "plan": plan,
            "plan_sha256": intent["plan_sha256"],
            "state_schema_version": ips.STATE_SCHEMA_VERSION,
            "status": "initialized",
        }
        self._write_state(state)
        self._clear_intent()
        return {
            "action": "apply",
            "change_id": plan["change_id"],
            "plan_sha256": intent["plan_sha256"],
            "status": "initialized",
        }

    def plan(self) -> dict[str, object]:
        """Execute read-only checks and return the exact live plan digest."""

        if os.path.lexists(self.intent_path):
            raise StorageInitializationError("unfinished_intent_exists")
        if os.path.lexists(self.state_path):
            raise StorageInitializationError("storage_already_initialized")
        return self._build_plan(self._read_manifest()).public_payload()

    def apply(self, expected_plan_sha256: str) -> dict[str, object]:
        """Apply a freshly revalidated plan after controlling-TTY confirmations."""

        if re.fullmatch(r"[0-9a-f]{64}", expected_plan_sha256) is None:
            raise StorageInitializationError("plan_sha256_invalid")
        if os.path.lexists(self.state_path):
            status = self.status()
            if status.get("status") == "initialized":
                if status.get("plan_sha256") != expected_plan_sha256:
                    raise StorageInitializationError("plan_sha256_mismatch")
                return {
                    "action": "apply",
                    "plan_sha256": status["plan_sha256"],
                    "status": "already_initialized",
                }
            raise StorageInitializationError("existing_state_not_verified")
        if os.path.lexists(self.intent_path):
            raise StorageInitializationError("resume_required")
        manifest = self._read_manifest()
        plan = self._build_plan(manifest)
        if plan.sha256 != expected_plan_sha256:
            raise StorageInitializationError("plan_sha256_mismatch")
        self.confirmation_reader.confirm(plan)
        self._ensure_control_directory()
        with self._exclusive_lock():
            if os.path.lexists(self.intent_path) or os.path.lexists(self.state_path):
                raise StorageInitializationError("storage_state_changed")
            manifest = self._read_manifest()
            plan = self._build_plan(manifest)
            if plan.sha256 != expected_plan_sha256:
                raise StorageInitializationError("plan_changed_before_apply")
            self._active_manifest = manifest
            intent = self._new_intent(plan)
            self._write_intent(intent)
            return self._continue(intent)

    def resume(self, expected_plan_sha256: str) -> dict[str, object]:
        """Continue only the exact durable intent; never adopt an unrelated filesystem."""

        if re.fullmatch(r"[0-9a-f]{64}", expected_plan_sha256) is None:
            raise StorageInitializationError("plan_sha256_invalid")
        if os.path.lexists(self.state_path) and os.path.lexists(self.intent_path):
            status = self.status()
            if (
                status.get("status") != "finalization_required"
                or status.get("plan_sha256") != expected_plan_sha256
            ):
                raise StorageInitializationError("finalization_state_not_verified")
            self._require_services_stopped()
            state = self._read_control(self.state_path)
            plan = self._validate_state(state)
            self._assert_recovery_context(plan)
            manifest = self._manifest_from_plan(plan)
            self._active_manifest = manifest
            observations = self._observe_devices(
                manifest,
                require_blank=frozenset(),
                allow_expected_filesystems=frozenset(DATA_ROLES),
            )
            token_host = re.sub(
                r"[^A-Za-z0-9.-]", "-", os.uname().nodename
            )[:63]
            confirmation_plan = LivePlan(
                canonical=plan,
                sha256=expected_plan_sha256,
                observations=observations,
                confirmation_token=(
                    f"FINALIZE-4-DATA-DISKS-{token_host}-{expected_plan_sha256[:16]}"
                ),
            )
            self.confirmation_reader.confirm(confirmation_plan)
            with self._exclusive_lock():
                self._assert_recovery_context(plan)
                self._verify_final_layout(plan)
                self._clear_intent()
            return {
                "action": "resume",
                "change_id": plan["change_id"],
                "plan_sha256": expected_plan_sha256,
                "status": "initialized",
            }
        if not os.path.lexists(self.intent_path):
            if os.path.lexists(self.state_path):
                status = self.status()
                if status.get("status") == "initialized":
                    if status.get("plan_sha256") != expected_plan_sha256:
                        raise StorageInitializationError("plan_sha256_mismatch")
                    return {
                        "action": "resume",
                        "plan_sha256": status["plan_sha256"],
                        "status": "already_initialized",
                    }
            raise StorageInitializationError("intent_missing")
        self._require_tools()
        self._require_real_vm_host()
        self._require_services_stopped()
        self._require_root_filesystem_contract()
        intent = self._load_intent()
        if intent["plan_sha256"] != expected_plan_sha256:
            raise StorageInitializationError("plan_sha256_mismatch")
        plan = cast(Mapping[str, object], intent["plan"])
        self._assert_recovery_context(plan)
        manifest = self._read_manifest(allow_expired_recovery=True)
        if manifest.sha256 != plan.get("manifest_sha256"):
            raise StorageInitializationError("manifest_changed_during_resume")
        stored_manifest = self._manifest_from_plan(plan)
        self._active_manifest = stored_manifest
        confirmation_plan = LivePlan(
            canonical=plan,
            sha256=expected_plan_sha256,
            observations=self._observe_devices(
                stored_manifest,
                require_blank=frozenset(),
            ),
            confirmation_token=(
                f"RESUME-4-DATA-DISKS-"
                f"{re.sub(r'[^A-Za-z0-9.-]', '-', os.uname().nodename)[:63]}-"
                f"{expected_plan_sha256[:16]}"
            ),
        )
        self.confirmation_reader.confirm(confirmation_plan)
        self._ensure_control_directory()
        with self._exclusive_lock():
            intent = self._load_intent()
            if intent["plan_sha256"] != expected_plan_sha256:
                raise StorageInitializationError("intent_changed_before_resume")
            plan = cast(Mapping[str, object], intent["plan"])
            self._assert_recovery_context(plan)
            result = self._continue(intent)
            return {**result, "action": "resume"}

    def status(self) -> dict[str, object]:
        """Read back all live evidence; never create a lock, directory, mount or file."""

        intent_present = os.path.lexists(self.intent_path)
        state_present = os.path.lexists(self.state_path)
        if not state_present:
            if not intent_present:
                return {"action": "status", "status": "absent"}
            try:
                intent = self._load_intent()
            except StorageInitializationError:
                return {"action": "status", "status": "unsafe_partial"}
            return {
                "action": "status",
                "current_role": intent["current_role"],
                "phase": intent["phase"],
                "plan_sha256": intent["plan_sha256"],
                "status": "in_progress",
            }
        try:
            self._require_tools()
            self._require_real_vm_host()
            self._require_root_filesystem_contract()
            state = self._read_control(self.state_path)
            plan = self._validate_state(state)
            self._assert_recovery_context(plan)
            if intent_present:
                intent = self._load_intent()
                if intent.get("plan_sha256") != state.get("plan_sha256"):
                    raise StorageInitializationError("state_intent_mismatch")
            self._verify_final_layout(
                plan,
                allow_device_growth=not intent_present,
                allow_runtime_docker_binds=not intent_present,
            )
        except (OSError, StorageInitializationError):
            return {"action": "status", "status": "drifted"}
        return {
            "action": "status",
            "change_id": plan["change_id"],
            "plan_sha256": state["plan_sha256"],
            "status": "initialized" if not intent_present else "finalization_required",
        }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "plan/status are read-only. apply/resume require root, a controlling TTY, "
            "the exact live plan SHA-256, and a root-owned 0600 manifest. There is no "
            "force, wipe, rollback, generic device, or non-interactive option."
        ),
    )
    parser.add_argument("--manifest", type=Path, default=MANIFEST_DEFAULT)
    subparsers = parser.add_subparsers(dest="action", required=True)
    subparsers.add_parser("plan")
    apply_parser = subparsers.add_parser("apply")
    apply_parser.add_argument("--plan-sha256", required=True)
    resume_parser = subparsers.add_parser("resume")
    resume_parser.add_argument("--plan-sha256", required=True)
    subparsers.add_parser("status")
    return parser


def _exit_code(result: Mapping[str, object]) -> int:
    return (
        0
        if result.get("status")
        in {"ready", "initialized", "already_initialized"}
        else 1
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO = sys.stdout,
    stderr: TextIO = sys.stderr,
) -> int:
    arguments = _parser().parse_args(argv)
    initializer = ProductionStorageInitializer(manifest_path=arguments.manifest)
    try:
        if arguments.action == "plan":
            result = initializer.plan()
        elif arguments.action == "apply":
            result = initializer.apply(arguments.plan_sha256)
        elif arguments.action == "resume":
            result = initializer.resume(arguments.plan_sha256)
        else:
            result = initializer.status()
    except StorageInitializationError as exc:
        print(
            json.dumps(
                {
                    "action": arguments.action,
                    "safe_code": exc.code,
                    "status": "blocked",
                },
                sort_keys=True,
            ),
            file=stderr,
        )
        return 1
    print(json.dumps(result, sort_keys=True), file=stdout)
    return _exit_code(result)


if __name__ == "__main__":
    raise SystemExit(main())
