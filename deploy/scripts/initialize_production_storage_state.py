"""块设备拓扑探测、LivePlan 构建、互斥锁与 intent/state 持久化日志管理。"""

from __future__ import annotations

import json
import os
import re
import stat
import struct
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import cast

from initialize_production_storage_contracts import (
    BLKGETSIZE64,
    CANONICAL_UUID_RE,
    EFI_SYSTEM_PARTITION_GUID,
    FAT_UUID_RE,
    LINUX_FILESYSTEM_PARTITION_GUID,
    LVM_IDENTIFIER_RE,
    MAJOR_MINOR_RE,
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
    OS_ROOT_FILESYSTEM_MINIMUM_BYTES,
    OS_ROOT_FILESYSTEM_MINIMUM_LV_PERCENT,
    OS_ROOT_LV_BASELINE_BYTES,
    SAMPLE_BYTES,
    SAMPLE_COUNT,
    BlockNode,
    DataRole,
    DeviceObservation,
    LivePlan,
    Role,
    RoleSpec,
    StorageInitializationError,
    StorageManifest,
    _ancestor_chain,
    _canonical_json,
    _flatten_nodes,
    _ips,
    _safe_identity_digest,
    _sha256,
)
from initialize_production_storage_io import _control_payload
from initialize_production_storage_preflight import _StoragePreflightMixin


class _StorageStateMixin(_StoragePreflightMixin):
    """负责块设备布局核验、计划摘要生成以及持久化控制日志读写。"""

    def _lsblk(self) -> tuple[BlockNode, ...]:
        ips = _ips()
        result = self._run(
            (
                ips.LSBLK_BINARY,
                "--bytes",
                "--json",
                "--paths",
                "--output",
                "NAME,PATH,TYPE,SIZE,FSTYPE,LABEL,UUID,MOUNTPOINTS,SERIAL,WWN,RO,RM,MAJ:MIN,PTTYPE,PARTTYPE,PARTUUID,PARTN,START,LOG-SEC",
            ),
            code="lsblk_failed",
        )
        return cast(tuple[BlockNode, ...], ips.parse_lsblk(result.stdout))

    def _root_major_minor(self) -> str:
        ips = _ips()
        result = self._run(
            (
                ips.FINDMNT_BINARY,
                "--noheadings",
                "--output",
                "MAJ:MIN",
                "--target",
                "/",
            ),
            code="root_device_unavailable",
        )
        value = result.stdout.decode("ascii", errors="strict").strip()
        if MAJOR_MINOR_RE.fullmatch(value) is None:
            raise StorageInitializationError("root_device_invalid")
        return value

    def _resolve_by_id(self, path: Path) -> tuple[Path, os.stat_result]:
        os_mod = _ips().os
        try:
            link_metadata = path.lstat()
            if (
                not stat.S_ISLNK(link_metadata.st_mode)
                or link_metadata.st_uid != 0
                or link_metadata.st_gid != 0
            ):
                raise StorageInitializationError("by_id_symlink_unsafe")
            target = cast(str, os_mod.readlink(path))
            resolved = (
                Path(target) if Path(target).is_absolute() else path.parent / target
            )
            resolved = Path(os_mod.path.normpath(resolved))
            if resolved.parent != Path("/dev"):
                raise StorageInitializationError("by_id_target_invalid")
            metadata = resolved.lstat()
        except OSError as exc:
            raise StorageInitializationError("by_id_unavailable") from exc
        if not stat.S_ISBLK(metadata.st_mode):
            raise StorageInitializationError("by_id_not_block_device")
        return resolved, metadata

    def _assert_no_holders(self, major_minor: str) -> None:
        os_mod = _ips().os
        path = Path("/sys/dev/block") / major_minor / "holders"
        try:
            descriptor = os_mod.open(
                path,
                os_mod.O_RDONLY
                | getattr(os_mod, "O_DIRECTORY", 0)
                | getattr(os_mod, "O_NOFOLLOW", 0),
            )
            try:
                with os_mod.scandir(descriptor) as entries:
                    if next(entries, None) is not None:
                        raise StorageInitializationError("device_has_holders")
            finally:
                os_mod.close(descriptor)
        except StorageInitializationError:
            raise
        except OSError as exc:
            raise StorageInitializationError("device_holders_unavailable") from exc

    def _assert_blank_signatures(
        self,
        path: Path,
        *,
        pass_fds: Sequence[int] = (),
    ) -> None:
        ips = _ips()
        wipefs = self._run(
            (ips.WIPEFS_BINARY, "--no-act", "--json", str(path)),
            code="wipefs_probe_failed",
            pass_fds=pass_fds,
        )
        try:
            raw = json.loads(wipefs.stdout)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise StorageInitializationError("wipefs_output_invalid") from exc
        if not isinstance(raw, dict) or set(raw) != {"signatures"}:
            raise StorageInitializationError("wipefs_output_invalid")
        signatures = raw["signatures"]
        if not isinstance(signatures, list) or signatures:
            raise StorageInitializationError("device_signature_present")
        blkid = self._run(
            (ips.BLKID_BINARY, "-p", "-o", "export", str(path)),
            code="blkid_blank_probe_failed",
            allowed_returncodes=frozenset({2}),
            pass_fds=pass_fds,
        )
        if blkid.stdout or blkid.stderr:
            raise StorageInitializationError("blkid_blank_probe_invalid")

    def _assert_zero_samples_descriptor(self, descriptor: int, size_bytes: int) -> None:
        ips = _ips()
        os_mod = ips.os
        fcntl_mod = ips.fcntl
        try:
            metadata_before = os_mod.fstat(descriptor)
            if not stat.S_ISBLK(metadata_before.st_mode):
                raise StorageInitializationError("device_sample_invalid")
            raw_size = cast(
                bytes, fcntl_mod.ioctl(descriptor, BLKGETSIZE64, b"\0" * 8)
            )
            if struct.unpack("=Q", raw_size)[0] != size_bytes:
                raise StorageInitializationError("device_size_mismatch")
            maximum_offset = size_bytes - SAMPLE_BYTES
            offsets = {0, maximum_offset}
            for index in range(1, SAMPLE_COUNT - 1):
                offsets.add(maximum_offset * index // (SAMPLE_COUNT - 1))
            for offset in sorted(offsets):
                sample = cast(bytes, os_mod.pread(descriptor, SAMPLE_BYTES, offset))
                if len(sample) != SAMPLE_BYTES:
                    raise StorageInitializationError("device_sample_short_read")
                if any(sample):
                    raise StorageInitializationError("device_sample_not_zero")
            metadata_after = os_mod.fstat(descriptor)
            if (
                metadata_after.st_rdev != metadata_before.st_rdev
                or metadata_after.st_size != metadata_before.st_size
            ):
                raise StorageInitializationError("device_identity_changed")
        except OSError as exc:
            raise StorageInitializationError("device_sample_failed") from exc

    def _assert_zero_samples(self, path: Path, size_bytes: int) -> None:
        os_mod = _ips().os
        flags = (
            os_mod.O_RDONLY
            | getattr(os_mod, "O_CLOEXEC", 0)
            | getattr(os_mod, "O_NOFOLLOW", 0)
        )
        try:
            descriptor = os_mod.open(path, flags)
        except OSError as exc:
            raise StorageInitializationError("device_sample_unavailable") from exc
        try:
            self._assert_zero_samples_descriptor(descriptor, size_bytes)
        finally:
            os_mod.close(descriptor)

    def _block_device_size(self, path: Path) -> int:
        ips = _ips()
        os_mod = ips.os
        fcntl_mod = ips.fcntl
        flags = (
            os_mod.O_RDONLY
            | getattr(os_mod, "O_CLOEXEC", 0)
            | getattr(os_mod, "O_NOFOLLOW", 0)
        )
        try:
            descriptor = os_mod.open(path, flags)
        except OSError as exc:
            raise StorageInitializationError("device_size_unavailable") from exc
        try:
            metadata = os_mod.fstat(descriptor)
            if not stat.S_ISBLK(metadata.st_mode):
                raise StorageInitializationError("device_size_invalid")
            raw_size = cast(
                bytes, fcntl_mod.ioctl(descriptor, BLKGETSIZE64, b"\0" * 8)
            )
            return cast(int, struct.unpack("=Q", raw_size)[0])
        except OSError as exc:
            raise StorageInitializationError("device_size_ioctl_failed") from exc
        finally:
            os_mod.close(descriptor)

    def _assert_os_disk_layout(
        self,
        os_disk: BlockNode,
        *,
        root_major_minor: str,
        parents: Mapping[str, str | None],
    ) -> None:
        os_root_lv_path: Path = _ips().OS_ROOT_LV_PATH
        if (
            os_disk.partition_table_type != "gpt"
            or os_disk.logical_sector_size != OS_LOGICAL_SECTOR_BYTES
            or len(os_disk.children) != 3
        ):
            raise StorageInitializationError("os_disk_layout_invalid")
        by_partition_number = {
            child.partition_number: child for child in os_disk.children
        }
        if set(by_partition_number) != {
            OS_EFI_PARTITION_NUMBER,
            OS_BOOT_PARTITION_NUMBER,
            OS_LVM_PARTITION_NUMBER,
        }:
            raise StorageInitializationError("os_disk_layout_invalid")
        efi = by_partition_number[OS_EFI_PARTITION_NUMBER]
        boot = by_partition_number[OS_BOOT_PARTITION_NUMBER]
        lvm_partition = by_partition_number[OS_LVM_PARTITION_NUMBER]
        if len(lvm_partition.children) != 1:
            raise StorageInitializationError("os_disk_layout_invalid")
        root = lvm_partition.children[0]
        try:
            partition_uuids = tuple(
                str(uuid.UUID(child.partition_uuid)) for child in os_disk.children
            )
        except ValueError as exc:
            raise StorageInitializationError("os_disk_layout_invalid") from exc
        lvm_partition_end = (
            lvm_partition.start_sector * OS_LOGICAL_SECTOR_BYTES
            + lvm_partition.size_bytes
        )
        if (
            len(set(partition_uuids)) != 3
            or partition_uuids
            != tuple(child.partition_uuid for child in os_disk.children)
            or efi.device_type != "part"
            or efi.logical_sector_size != OS_LOGICAL_SECTOR_BYTES
            or efi.start_sector != OS_EFI_PARTITION_START_SECTOR
            or efi.size_bytes != OS_EFI_PARTITION_BYTES
            or efi.filesystem != "vfat"
            or FAT_UUID_RE.fullmatch(efi.filesystem_uuid.upper()) is None
            or efi.partition_type != EFI_SYSTEM_PARTITION_GUID
            or efi.mountpoints != ("/boot/efi",)
            or efi.children
            or boot.device_type != "part"
            or boot.logical_sector_size != OS_LOGICAL_SECTOR_BYTES
            or boot.start_sector != OS_BOOT_PARTITION_START_SECTOR
            or boot.size_bytes != OS_BOOT_PARTITION_BYTES
            or boot.filesystem != "ext4"
            or CANONICAL_UUID_RE.fullmatch(boot.filesystem_uuid) is None
            or boot.partition_type != LINUX_FILESYSTEM_PARTITION_GUID
            or boot.mountpoints != ("/boot",)
            or boot.children
            or lvm_partition.device_type != "part"
            or lvm_partition.logical_sector_size != OS_LOGICAL_SECTOR_BYTES
            or lvm_partition.start_sector != OS_LVM_PARTITION_START_SECTOR
            or lvm_partition.size_bytes < OS_LVM_PARTITION_BASELINE_BYTES
            or lvm_partition.filesystem != "LVM2_member"
            or LVM_IDENTIFIER_RE.fullmatch(lvm_partition.filesystem_uuid) is None
            or lvm_partition.partition_type != LINUX_FILESYSTEM_PARTITION_GUID
            or lvm_partition.mountpoints
            or lvm_partition_end > os_disk.size_bytes
            or os_disk.size_bytes - lvm_partition_end
            > OS_LAYOUT_TAIL_TOLERANCE_BYTES
            or root.path != os_root_lv_path
            or root.device_type != "lvm"
            or root.logical_sector_size != OS_LOGICAL_SECTOR_BYTES
            or root.size_bytes < OS_ROOT_LV_BASELINE_BYTES
            or root.size_bytes > lvm_partition.size_bytes
            or lvm_partition.size_bytes - root.size_bytes
            > OS_LAYOUT_TAIL_TOLERANCE_BYTES
            or root.filesystem != "ext4"
            or CANONICAL_UUID_RE.fullmatch(root.filesystem_uuid) is None
            or root.mountpoints != ("/",)
            or root.children
            or root.major_minor != root_major_minor
            or parents.get(root.major_minor) != lvm_partition.major_minor
            or parents.get(lvm_partition.major_minor) != os_disk.major_minor
        ):
            raise StorageInitializationError("os_disk_layout_invalid")
        capacity = self._root_filesystem_capacity()
        if (
            capacity < OS_ROOT_FILESYSTEM_MINIMUM_BYTES
            or capacity
            < root.size_bytes * OS_ROOT_FILESYSTEM_MINIMUM_LV_PERCENT // 100
            or capacity > root.size_bytes
        ):
            raise StorageInitializationError("root_filesystem_not_grown_to_lv")

    def _observe_devices(
        self,
        manifest: StorageManifest,
        *,
        require_blank: frozenset[DataRole],
        allow_expected_filesystems: frozenset[DataRole] = frozenset(),
        allow_device_growth: bool = False,
    ) -> dict[Role, DeviceObservation]:
        ips = _ips()
        os_mod = ips.os
        role_specs: tuple[RoleSpec, ...] = ips.ROLE_SPECS
        data_roles: tuple[DataRole, ...] = ips.DATA_ROLES
        roots = self._lsblk()
        by_device, parents = _flatten_nodes(roots)
        root_major_minor = self._root_major_minor()
        protected = _ancestor_chain(root_major_minor, parents)
        if len([node for node in roots if node.device_type == "disk"]) != 5:
            raise StorageInitializationError("exactly_five_disks_required")
        observations: dict[Role, DeviceObservation] = {}
        selected_devices: set[str] = set()
        selected_serials: set[str] = set()
        for spec in role_specs:
            requested = manifest.devices[spec.role]
            resolved, metadata = self._resolve_by_id(requested.by_id)
            major_minor = f"{os_mod.major(metadata.st_rdev)}:{os_mod.minor(metadata.st_rdev)}"
            node = by_device.get(major_minor)
            if node is None or node.path != resolved:
                raise StorageInitializationError("device_not_in_lsblk_snapshot")
            if spec.role != "os" and major_minor in protected:
                raise StorageInitializationError("system_device_selected_as_data")
            if (
                node.device_type != "disk"
                or node.read_only
                or node.removable
                or node.serial != requested.expected_serial
            ):
                raise StorageInitializationError("device_contract_mismatch")
            if spec.role != "os" and node.children:
                raise StorageInitializationError("data_device_has_children")
            expected_size = spec.nominal_bytes
            if spec.role == "os" or allow_device_growth:
                size_invalid = node.size_bytes < expected_size
            else:
                size_invalid = node.size_bytes != expected_size
            if size_invalid:
                raise StorageInitializationError("device_size_mismatch")
            if self._block_device_size(resolved) != node.size_bytes:
                raise StorageInitializationError("device_size_mismatch")
            if major_minor in selected_devices or node.serial in selected_serials:
                raise StorageInitializationError("device_identity_reused")
            selected_devices.add(major_minor)
            selected_serials.add(node.serial)
            if spec.role == "os" and major_minor not in protected:
                raise StorageInitializationError("os_device_does_not_back_root")
            self._assert_no_holders(major_minor)
            observation = DeviceObservation(
                role=spec.role,
                by_id=requested.by_id,
                resolved_path=resolved,
                size_bytes=node.size_bytes,
                serial=node.serial,
                wwn=node.wwn,
                major_minor=node.major_minor,
                filesystem=node.filesystem,
                label=node.label,
                filesystem_uuid=node.filesystem_uuid,
                mountpoints=node.mountpoints,
                identity_sha256=_safe_identity_digest(
                    by_id=requested.by_id,
                    node=node,
                ),
            )
            observations[spec.role] = observation
            if spec.role in require_blank:
                if (
                    node.filesystem
                    or node.label
                    or node.filesystem_uuid
                    or node.mountpoints
                ):
                    raise StorageInitializationError("device_not_blank")
                self._assert_blank_signatures(requested.by_id)
                self._assert_zero_samples(resolved, node.size_bytes)
            elif spec.role in allow_expected_filesystems:
                assert requested.filesystem_uuid is not None
                if (
                    node.filesystem != "xfs"
                    or node.label != spec.label
                    or node.filesystem_uuid != requested.filesystem_uuid
                ):
                    raise StorageInitializationError("planned_filesystem_mismatch")
        for role in data_roles:
            expected_uuid = manifest.devices[role].filesystem_uuid
            assert expected_uuid is not None
            matches = [
                node
                for node in by_device.values()
                if node.filesystem_uuid == expected_uuid
            ]
            if not matches:
                continue
            own = observations[role]
            if (
                role in require_blank
                or len(matches) != 1
                or matches[0].major_minor != own.major_minor
            ):
                raise StorageInitializationError("planned_filesystem_uuid_conflict")
        os_observation = observations["os"]
        self._assert_os_disk_layout(
            by_device[os_observation.major_minor],
            root_major_minor=root_major_minor,
            parents=parents,
        )
        if {node.major_minor for node in roots if node.device_type == "disk"} != selected_devices:
            raise StorageInitializationError("unapproved_disk_present")
        return observations

    def _build_plan(self, manifest: StorageManifest) -> LivePlan:
        ips = _ips()
        role_specs: tuple[RoleSpec, ...] = ips.ROLE_SPECS
        data_roles: tuple[DataRole, ...] = ips.DATA_ROLES
        self._require_control_path_contract()
        self._require_tools()
        self._require_real_vm_host()
        self._require_time_contract()
        self._require_services_stopped()
        self._require_root_filesystem_contract()
        observations = self._observe_devices(
            manifest,
            require_blank=frozenset(data_roles),
        )
        self._inspect_mountpoint_candidates()
        fstab, fstab_metadata, root_filesystem_uuid = self._inspect_fstab()
        self._assert_fstab_sources_disjoint_from_data(fstab, observations)
        host_identity = self._host_identity()
        devices: list[dict[str, object]] = []
        for spec in role_specs:
            observation = observations[spec.role]
            payload = observation.plan_payload()
            if spec.role != "os":
                payload["filesystem_uuid"] = manifest.devices[spec.role].filesystem_uuid
            devices.append(payload)
        canonical: dict[str, object] = {
            "change_id": manifest.change_id,
            "devices": devices,
            "filesystem_layout": (
                "ubuntu_gpt_efi_boot_single_pv_single_root_lv_swapfile_"
                "plus_four_whole_device_xfs_data_disks"
            ),
            "fstab": {
                "inode": fstab_metadata.st_ino,
                "mode": f"{stat.S_IMODE(fstab_metadata.st_mode):04o}",
                "sha256": _sha256(fstab),
            },
            "host_identity": host_identity,
            "manifest_sha256": manifest.sha256,
            "not_after": manifest.not_after.isoformat(),
            "plan_schema_version": ips.PLAN_SCHEMA_VERSION,
            "reviewer": manifest.reviewer,
            "root_filesystem_uuid": root_filesystem_uuid,
            "script_sha256": self._script_sha256(),
        }
        digest = _sha256(_canonical_json(canonical))
        hostname = str(ips.os.uname().nodename)
        safe_hostname = re.sub(r"[^A-Za-z0-9.-]", "-", hostname)[:63] or "host"
        return LivePlan(
            canonical=canonical,
            sha256=digest,
            observations=observations,
            confirmation_token=f"ERASE-4-DATA-DISKS-{safe_hostname}-{digest[:16]}",
        )

    def _ensure_control_directory(self) -> None:
        ips = _ips()
        self._require_control_path_contract()
        parent = self.state_path.parent
        if not ips.os.path.lexists(parent):
            grandparent = parent.parent
            ips._assert_path_chain(grandparent, allow_missing=False)
        try:
            ips._create_fixed_directory(parent, uid=0, gid=0, mode=0o700)
        except StorageInitializationError as exc:
            raise StorageInitializationError("control_directory_unsafe") from exc

    @contextmanager
    def _exclusive_lock(self) -> Iterator[None]:
        ips = _ips()
        os_mod = ips.os
        fcntl_mod = ips.fcntl
        parent = self.lock_path.parent
        ips._assert_path_chain(parent, allow_missing=False)
        flags = (
            os_mod.O_RDWR
            | os_mod.O_CREAT
            | getattr(os_mod, "O_CLOEXEC", 0)
            | getattr(os_mod, "O_NOFOLLOW", 0)
        )
        try:
            descriptor = int(os_mod.open(self.lock_path, flags, 0o600))
        except OSError as exc:
            raise StorageInitializationError("storage_lock_unavailable") from exc
        try:
            metadata = os_mod.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != 0
                or metadata.st_gid != 0
                or stat.S_IMODE(metadata.st_mode) != 0o600
            ):
                raise StorageInitializationError("storage_lock_unsafe")
            try:
                fcntl_mod.flock(descriptor, fcntl_mod.LOCK_EX | fcntl_mod.LOCK_NB)
            except BlockingIOError as exc:
                raise StorageInitializationError("storage_lock_busy") from exc
            if self._active_lock_fd is not None:
                raise StorageInitializationError("storage_lock_state_invalid")
            self._active_lock_fd = descriptor
            yield
        finally:
            try:
                if self._active_lock_fd == descriptor:
                    self._active_lock_fd = None
                fcntl_mod.flock(descriptor, fcntl_mod.LOCK_UN)
            finally:
                os_mod.close(descriptor)

    def _write_intent(self, intent: Mapping[str, object]) -> None:
        _ips()._atomic_write(
            self.intent_path,
            _control_payload(intent),
            mode=0o600,
            uid=0,
            gid=0,
        )

    def _write_state(self, state: Mapping[str, object]) -> None:
        ips = _ips()
        if ips.os.path.lexists(self.state_path):
            raise StorageInitializationError("state_already_exists")
        ips._atomic_create(
            self.state_path,
            _control_payload(state),
            mode=0o600,
            uid=0,
            gid=0,
        )

    def _read_control(self, path: Path) -> dict[str, object]:
        ips = _ips()
        payload, _metadata = cast(
            tuple[bytes, os.stat_result],
            ips._read_regular_secure(
                path,
                maximum_bytes=ips.MAX_CONTROL_FILE_BYTES,
                expected_uid=0,
                modes=frozenset({0o600}),
            ),
        )
        try:
            raw = json.loads(payload)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise StorageInitializationError("control_file_invalid") from exc
        if not isinstance(raw, dict):
            raise StorageInitializationError("control_file_invalid")
        return cast(dict[str, object], raw)

    def _new_intent(self, plan: LivePlan) -> dict[str, object]:
        return {
            "current_role": None,
            "directories_complete": False,
            "formatted": [],
            "fstab": None,
            "intent_schema_version": _ips().INTENT_SCHEMA_VERSION,
            "mounted": [],
            "phase": "prepared",
            "plan": plan.canonical,
            "plan_sha256": plan.sha256,
        }

    def _validate_plan_object(
        self, value: object, digest: object
    ) -> Mapping[str, object]:
        ips = _ips()
        role_specs: tuple[RoleSpec, ...] = ips.ROLE_SPECS
        if (
            not isinstance(value, dict)
            or not isinstance(digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None
            or _sha256(_canonical_json(value)) != digest
            or value.get("plan_schema_version") != ips.PLAN_SCHEMA_VERSION
            or not isinstance(value.get("devices"), list)
            or len(cast(list[object], value["devices"])) != len(role_specs)
        ):
            raise StorageInitializationError("stored_plan_invalid")
        return cast(Mapping[str, object], value)

    def _load_intent(self) -> dict[str, object]:
        ips = _ips()
        data_roles: tuple[DataRole, ...] = ips.DATA_ROLES
        intent = self._read_control(self.intent_path)
        expected_keys = {
            "current_role",
            "directories_complete",
            "formatted",
            "fstab",
            "intent_schema_version",
            "mounted",
            "phase",
            "plan",
            "plan_sha256",
        }
        if (
            set(intent) != expected_keys
            or intent.get("intent_schema_version") != ips.INTENT_SCHEMA_VERSION
        ):
            raise StorageInitializationError("intent_invalid")
        self._validate_plan_object(intent.get("plan"), intent.get("plan_sha256"))
        phase = intent.get("phase")
        current_role = intent.get("current_role")
        formatted = intent.get("formatted")
        mounted = intent.get("mounted")
        if phase not in {
            "prepared",
            "formatting",
            "formatted",
            "fstab_prepared",
            "fstab_written",
            "mounting",
            "directories",
            "verifying",
        }:
            raise StorageInitializationError("intent_invalid")
        if current_role is not None and current_role not in data_roles:
            raise StorageInitializationError("intent_invalid")
        if (
            not isinstance(formatted, list)
            or any(role not in data_roles for role in formatted)
            or len(set(cast(list[str], formatted))) != len(formatted)
            or not isinstance(mounted, list)
            or any(role not in data_roles for role in mounted)
            or len(set(cast(list[str], mounted))) != len(mounted)
            or not isinstance(intent.get("directories_complete"), bool)
        ):
            raise StorageInitializationError("intent_invalid")
        if cast(list[str], formatted) != list(data_roles[: len(formatted)]):
            raise StorageInitializationError("intent_invalid")
        if cast(list[str], mounted) != list(data_roles[: len(mounted)]):
            raise StorageInitializationError("intent_invalid")
        raw_fstab = intent.get("fstab")
        if raw_fstab is not None:
            if not isinstance(raw_fstab, dict) or set(raw_fstab) != {
                "backup_path",
                "expected_sha256",
                "original_inode",
                "original_sha256",
            }:
                raise StorageInitializationError("intent_invalid")
            backup_path = raw_fstab.get("backup_path")
            if (
                not isinstance(backup_path, str)
                or Path(backup_path).parent != self.fstab_path.parent
                or not Path(backup_path).name.startswith("fstab.sms-platform.")
                or any(
                    not isinstance(raw_fstab.get(key), str)
                    or re.fullmatch(r"[0-9a-f]{64}", cast(str, raw_fstab[key])) is None
                    for key in ("expected_sha256", "original_sha256")
                )
                or not isinstance(raw_fstab.get("original_inode"), int)
                or isinstance(raw_fstab.get("original_inode"), bool)
            ):
                raise StorageInitializationError("intent_invalid")
        return intent

    def _clear_intent(self) -> None:
        try:
            self.intent_path.unlink()
            _ips()._fsync_directory(self.intent_path.parent)
        except OSError as exc:
            raise StorageInitializationError("intent_clear_failed") from exc

