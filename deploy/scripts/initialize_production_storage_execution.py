"""块设备 FD 锁定、XFS 格式化、fstab 原子替换、挂载与目录权限初始化。"""

from __future__ import annotations

import os
import re
import stat
import struct
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import cast

from initialize_production_storage_contracts import (
    BLKGETSIZE64,
    MKFS_TIMEOUT_SECONDS,
    SAFE_IDENTITY_RE,
    DataRole,
    DeviceObservation,
    ManifestDevice,
    Role,
    RoleSpec,
    StorageInitializationError,
    StorageManifest,
    _flatten_nodes,
    _ips,
    _parse_canonical_uuid,
    _safe_by_id,
    _safe_identity_digest,
    _sha256,
)
from initialize_production_storage_state import _StorageStateMixin


class _StorageExecutionMixin(_StorageStateMixin):
    """负责计划设备核验、格式化、fstab 原子更新、挂载与目录权限设置。"""

    def _manifest_from_plan(self, plan: Mapping[str, object]) -> StorageManifest:
        role_specs: tuple[RoleSpec, ...] = _ips().ROLE_SPECS
        raw_devices = plan.get("devices")
        if not isinstance(raw_devices, list):
            raise StorageInitializationError("stored_plan_invalid")
        devices: dict[Role, ManifestDevice] = {}
        for expected_spec, raw_device in zip(role_specs, raw_devices, strict=True):
            if (
                not isinstance(raw_device, dict)
                or raw_device.get("role") != expected_spec.role
            ):
                raise StorageInitializationError("stored_plan_invalid")
            try:
                by_id = _safe_by_id(raw_device["by_id"])
                serial = raw_device["serial"]
            except KeyError as exc:
                raise StorageInitializationError("stored_plan_invalid") from exc
            if not isinstance(serial, str) or SAFE_IDENTITY_RE.fullmatch(serial) is None:
                raise StorageInitializationError("stored_plan_invalid")
            filesystem_uuid = None
            if expected_spec.role != "os":
                filesystem_uuid = _parse_canonical_uuid(
                    raw_device.get("filesystem_uuid")
                )
            devices[expected_spec.role] = ManifestDevice(by_id, serial, filesystem_uuid)
        expiry = plan.get("not_after")
        if not isinstance(expiry, str):
            raise StorageInitializationError("stored_plan_invalid")
        try:
            parsed_expiry = datetime.fromisoformat(expiry)
        except ValueError as exc:
            raise StorageInitializationError("stored_plan_invalid") from exc
        change_id = plan.get("change_id")
        reviewer = plan.get("reviewer")
        manifest_sha256 = plan.get("manifest_sha256")
        if (
            not isinstance(change_id, str)
            or not isinstance(reviewer, str)
            or not isinstance(manifest_sha256, str)
        ):
            raise StorageInitializationError("stored_plan_invalid")
        return StorageManifest(
            change_id,
            reviewer,
            parsed_expiry,
            devices,
            manifest_sha256,
        )

    def _assert_stable_plan_devices(
        self,
        plan: Mapping[str, object],
        observations: Mapping[Role, DeviceObservation],
        *,
        allow_device_growth: bool = False,
    ) -> None:
        role_specs: tuple[RoleSpec, ...] = _ips().ROLE_SPECS
        raw_devices = plan.get("devices")
        if not isinstance(raw_devices, list):
            raise StorageInitializationError("stored_plan_invalid")
        for spec, raw in zip(role_specs, raw_devices, strict=True):
            if not isinstance(raw, dict):
                raise StorageInitializationError("stored_plan_invalid")
            observation = observations[spec.role]
            if (
                raw.get("role") != spec.role
                or raw.get("by_id") != str(observation.by_id)
                or raw.get("serial") != observation.serial
                or raw.get("nominal_size_bytes") != spec.nominal_bytes
                or raw.get("identity_sha256") != observation.identity_sha256
                or (
                    observation.size_bytes < spec.nominal_bytes
                    if spec.role == "os" or allow_device_growth
                    else observation.size_bytes != spec.nominal_bytes
                )
            ):
                raise StorageInitializationError("planned_device_identity_changed")

    def _assert_recovery_context(self, plan: Mapping[str, object]) -> None:
        stored_host = plan.get("host_identity")
        if (
            plan.get("script_sha256") != self._script_sha256()
            or not isinstance(stored_host, dict)
            or set(stored_host)
            != {"boot_id", "machine_id_sha256", "product_uuid_sha256"}
            or any(not isinstance(value, str) for value in stored_host.values())
        ):
            raise StorageInitializationError("recovery_context_invalid")
        current_host = self._host_identity()
        if (
            stored_host.get("machine_id_sha256")
            != current_host["machine_id_sha256"]
            or stored_host.get("product_uuid_sha256")
            != current_host["product_uuid_sha256"]
        ):
            raise StorageInitializationError("recovery_host_changed")

    def _validate_state(self, state: Mapping[str, object]) -> Mapping[str, object]:
        if set(state) != {"plan", "plan_sha256", "state_schema_version", "status"}:
            raise StorageInitializationError("state_invalid")
        if (
            state.get("state_schema_version") != _ips().STATE_SCHEMA_VERSION
            or state.get("status") != "initialized"
        ):
            raise StorageInitializationError("state_invalid")
        return self._validate_plan_object(state.get("plan"), state.get("plan_sha256"))

    @contextmanager
    def _open_revalidated_blank_device(
        self,
        observation: DeviceObservation,
    ) -> Iterator[int]:
        """Revalidate and pin the exact block object used by ``mkfs.xfs``.

        The parent deliberately does not use ``O_EXCL``: xfsprogs acquires its own
        exclusive claim when it reopens the inherited ``/proc/self/fd/N`` path.
        """

        ips = _ips()
        os_mod = ips.os
        fcntl_mod = ips.fcntl
        lock_descriptor = self._active_lock_fd
        if lock_descriptor is None:
            raise StorageInitializationError("destructive_lock_required")
        flags = (
            os_mod.O_RDWR
            | getattr(os_mod, "O_CLOEXEC", 0)
            | getattr(os_mod, "O_NOFOLLOW", 0)
        )
        try:
            descriptor = int(os_mod.open(observation.resolved_path, flags))
        except OSError as exc:
            raise StorageInitializationError("device_pin_failed") from exc
        try:
            claimed = os_mod.fstat(descriptor)
            if not stat.S_ISBLK(claimed.st_mode):
                raise StorageInitializationError("device_pin_invalid")
            claimed_major_minor = (
                f"{os_mod.major(claimed.st_rdev)}:{os_mod.minor(claimed.st_rdev)}"
            )
            resolved, linked = self._resolve_by_id(observation.by_id)
            roots = self._lsblk()
            by_device, _parents = _flatten_nodes(roots)
            node = by_device.get(claimed_major_minor)
            if (
                claimed.st_rdev != linked.st_rdev
                or resolved != observation.resolved_path
                or claimed_major_minor != observation.major_minor
                or node is None
                or node.path != resolved
                or node.device_type != "disk"
                or node.read_only
                or node.removable
                or node.children
                or node.size_bytes != observation.size_bytes
                or node.serial != observation.serial
                or node.wwn != observation.wwn
                or node.filesystem
                or node.label
                or node.filesystem_uuid
                or node.mountpoints
                or _safe_identity_digest(by_id=observation.by_id, node=node)
                != observation.identity_sha256
            ):
                raise StorageInitializationError("device_changed_before_mkfs")
            self._assert_no_holders(claimed_major_minor)
            inherited = (descriptor, lock_descriptor)
            descriptor_path = Path(f"/proc/self/fd/{descriptor}")
            self._assert_blank_signatures(descriptor_path, pass_fds=inherited)
            self._assert_zero_samples_descriptor(descriptor, observation.size_bytes)
            yield descriptor
            after = os_mod.fstat(descriptor)
            if after.st_rdev != claimed.st_rdev:
                raise StorageInitializationError("device_identity_changed_during_mkfs")
            raw_size = cast(
                bytes, fcntl_mod.ioctl(descriptor, BLKGETSIZE64, b"\0" * 8)
            )
            if struct.unpack("=Q", raw_size)[0] != observation.size_bytes:
                raise StorageInitializationError("device_size_changed_during_mkfs")
        except StorageInitializationError:
            raise
        except OSError as exc:
            raise StorageInitializationError("device_claim_readback_failed") from exc
        finally:
            os_mod.close(descriptor)

    def _verify_expected_filesystem(
        self,
        role: DataRole,
        path: Path,
        *,
        pass_fds: Sequence[int] = (),
    ) -> None:
        ips = _ips()
        specs_by_role: Mapping[Role, RoleSpec] = ips.SPECS_BY_ROLE
        spec = specs_by_role[role]
        manifest = self._active_manifest
        expected_uuid = manifest.devices[role].filesystem_uuid
        assert expected_uuid is not None and spec.label is not None
        result = self._run(
            (ips.BLKID_BINARY, "-p", "-o", "export", str(path)),
            code="planned_filesystem_probe_failed",
            pass_fds=pass_fds,
        )
        values: dict[str, str] = {}
        try:
            text = result.stdout.decode("ascii", errors="strict")
        except UnicodeError as exc:
            raise StorageInitializationError("planned_filesystem_probe_invalid") from exc
        for raw_line in text.splitlines():
            key, separator, value = raw_line.partition("=")
            if not separator or key in values or not re.fullmatch(r"[A-Z0-9_]+", key):
                raise StorageInitializationError("planned_filesystem_probe_invalid")
            values[key] = value
        if (
            values.get("TYPE") != "xfs"
            or values.get("UUID", "").lower() != expected_uuid
            or values.get("LABEL") != spec.label
        ):
            raise StorageInitializationError("planned_filesystem_mismatch")

    def _format_role(self, role: DataRole, observation: DeviceObservation) -> None:
        ips = _ips()
        specs_by_role: Mapping[Role, RoleSpec] = ips.SPECS_BY_ROLE
        spec = specs_by_role[role]
        expected_uuid = self._active_manifest.devices[role].filesystem_uuid
        assert expected_uuid is not None and spec.label is not None
        self._run(
            (ips.UDEVADM_BINARY, "settle", "--timeout=30"),
            code="udev_settle_failed",
        )
        with self._open_revalidated_blank_device(observation) as descriptor:
            lock_descriptor = self._active_lock_fd
            if lock_descriptor is None:
                raise StorageInitializationError("destructive_lock_required")
            inherited = (descriptor, lock_descriptor)
            descriptor_path = Path(f"/proc/self/fd/{descriptor}")
            self._run(
                (
                    ips.MKFS_XFS_BINARY,
                    "-q",
                    "-L",
                    spec.label,
                    "-m",
                    f"uuid={expected_uuid}",
                    "-n",
                    "ftype=1",
                    str(descriptor_path),
                ),
                code="mkfs_xfs_failed",
                timeout_seconds=MKFS_TIMEOUT_SECONDS,
                pass_fds=inherited,
            )
            self._verify_expected_filesystem(
                role,
                descriptor_path,
                pass_fds=inherited,
            )
            self._verify_xfs_ftype(descriptor_path, pass_fds=inherited)
        self._run(
            (ips.UDEVADM_BINARY, "settle", "--timeout=30"),
            code="udev_settle_failed",
        )
        self._verify_expected_filesystem(role, observation.by_id)

    def _phase_observations(
        self,
        intent: Mapping[str, object],
        *,
        current_role_may_be_complete: bool,
    ) -> tuple[dict[Role, DeviceObservation], bool]:
        ips = _ips()
        data_roles: tuple[DataRole, ...] = ips.DATA_ROLES
        specs_by_role: Mapping[Role, RoleSpec] = ips.SPECS_BY_ROLE
        plan = cast(Mapping[str, object], intent["plan"])
        self._require_services_stopped()
        self._assert_fstab_matches_plan(plan)
        self._inspect_mountpoint_candidates()
        manifest = self._manifest_from_plan(plan)
        self._active_manifest = manifest
        formatted = cast(list[DataRole], intent["formatted"])
        current = cast(DataRole | None, intent["current_role"])
        remaining = [
            role for role in data_roles if role not in formatted and role != current
        ]
        observations = self._observe_devices(
            manifest,
            require_blank=frozenset(remaining),
            allow_expected_filesystems=frozenset(formatted),
        )
        for formatted_role in formatted:
            self._verify_xfs_ftype(observations[formatted_role].by_id)
        current_complete = False
        if current is not None:
            observation = observations[current]
            expected_uuid = manifest.devices[current].filesystem_uuid
            spec = specs_by_role[current]
            if (
                observation.filesystem == "xfs"
                and observation.label == spec.label
                and observation.filesystem_uuid == expected_uuid
            ):
                if not current_role_may_be_complete:
                    raise StorageInitializationError("unexpected_planned_filesystem")
                self._verify_expected_filesystem(current, observation.by_id)
                self._verify_xfs_ftype(observation.by_id)
                current_complete = True
            elif (
                not observation.filesystem
                and not observation.label
                and not observation.filesystem_uuid
                and not observation.mountpoints
            ):
                self._assert_blank_signatures(observation.by_id)
                self._assert_zero_samples(
                    observation.resolved_path, observation.size_bytes
                )
            else:
                raise StorageInitializationError("unsafe_partial_filesystem")
        self._assert_stable_plan_devices(plan, observations)
        return observations, current_complete

    def _prepare_fstab_intent(
        self,
        intent: dict[str, object],
    ) -> tuple[dict[str, object], bytes, bytes]:
        ips = _ips()
        original, metadata = cast(
            tuple[bytes, os.stat_result],
            ips._read_regular_secure(
                self.fstab_path,
                maximum_bytes=ips.MAX_FSTAB_BYTES,
                expected_uid=0,
                modes=frozenset({0o600, 0o644}),
            ),
        )
        self._assert_fstab_matches_plan(cast(Mapping[str, object], intent["plan"]))
        plan_sha256 = cast(str, intent["plan_sha256"])
        expected = cast(
            bytes, ips.render_fstab(original, self._active_manifest, plan_sha256)
        )
        backup_path = (
            self.fstab_path.parent / f"fstab.sms-platform.{plan_sha256[:16]}.bak"
        )
        updated: dict[str, object] = {
            **intent,
            "fstab": {
                "backup_path": str(backup_path),
                "expected_sha256": _sha256(expected),
                "original_inode": metadata.st_ino,
                "original_sha256": _sha256(original),
            },
            "phase": "fstab_prepared",
        }
        self._write_intent(updated)
        return updated, original, expected

    def _secure_backup(self, path: Path, expected_payload: bytes) -> None:
        ips = _ips()
        if ips.os.path.lexists(path):
            ips._fsync_existing_regular_secure(
                path,
                expected_payload=expected_payload,
                maximum_bytes=ips.MAX_FSTAB_BYTES,
                expected_uid=0,
                modes=frozenset({0o600}),
                mismatch_code="fstab_backup_mismatch",
            )
            return
        ips._atomic_create(path, expected_payload, mode=0o600, uid=0, gid=0)

    def _replace_fstab(
        self,
        *,
        original: bytes,
        expected: bytes,
        original_inode: int,
    ) -> None:
        ips = _ips()
        os_mod = ips.os
        ips._assert_fstab_target_paths_safe(expected)
        current, metadata = cast(
            tuple[bytes, os.stat_result],
            ips._read_regular_secure(
                self.fstab_path,
                maximum_bytes=ips.MAX_FSTAB_BYTES,
                expected_uid=0,
                modes=frozenset({0o600, 0o644}),
            ),
        )
        if current == expected:
            ips._fsync_existing_regular_secure(
                self.fstab_path,
                expected_payload=expected,
                maximum_bytes=ips.MAX_FSTAB_BYTES,
                expected_uid=0,
                modes=frozenset({0o600, 0o644}),
                mismatch_code="fstab_changed_since_plan",
            )
            return
        if current != original or metadata.st_ino != original_inode:
            raise StorageInitializationError("fstab_changed_since_plan")
        temporary = (
            self.fstab_path.parent / f".{self.fstab_path.name}.{uuid.uuid4().hex}.tmp"
        )
        descriptor = int(
            os_mod.open(
                temporary,
                os_mod.O_WRONLY
                | os_mod.O_CREAT
                | os_mod.O_EXCL
                | getattr(os_mod, "O_CLOEXEC", 0)
                | getattr(os_mod, "O_NOFOLLOW", 0),
                stat.S_IMODE(metadata.st_mode),
            )
        )
        try:
            os_mod.fchmod(descriptor, stat.S_IMODE(metadata.st_mode))
            os_mod.fchown(descriptor, 0, 0)
            offset = 0
            while offset < len(expected):
                offset += int(os_mod.write(descriptor, expected[offset:]))
            os_mod.fsync(descriptor)
            os_mod.close(descriptor)
            self._verify_fstab_file(
                temporary,
                code="fstab_verification_failed",
            )
            reread, reread_metadata = cast(
                tuple[bytes, os.stat_result],
                ips._read_regular_secure(
                    self.fstab_path,
                    maximum_bytes=ips.MAX_FSTAB_BYTES,
                    expected_uid=0,
                    modes=frozenset({0o600, 0o644}),
                ),
            )
            if reread != original or reread_metadata.st_ino != original_inode:
                raise StorageInitializationError("fstab_changed_since_plan")
            os_mod.replace(temporary, self.fstab_path)
            ips._fsync_directory(self.fstab_path.parent)
        except BaseException:
            with suppress(OSError):
                os_mod.close(descriptor)
            temporary.unlink(missing_ok=True)
            raise

    def _ensure_mountpoints(
        self,
        observations: Mapping[Role, DeviceObservation],
    ) -> None:
        ips = _ips()
        os_mod = ips.os
        sms_root: Path = ips.SMS_STORAGE_ROOT
        data_specs: tuple[RoleSpec, ...] = ips.DATA_SPECS
        ips._create_fixed_directory(sms_root, uid=0, gid=0, mode=0o750)
        for spec in data_specs:
            try:
                record = self._findmnt_record(spec.mount_path)
            except StorageInitializationError as exc:
                if exc.code != "mount_readback_failed":
                    raise
            else:
                if record.get("target") == str(spec.mount_path):
                    self._verify_mount(
                        cast(DataRole, spec.role), observations[spec.role]
                    )
                    continue
            existed = bool(os_mod.path.lexists(spec.mount_path))
            ips._create_fixed_directory(
                spec.mount_path,
                uid=spec.mount_uid,
                gid=spec.mount_gid,
                mode=spec.mount_mode,
            )
            if existed and not ips._directory_is_empty(spec.mount_path):
                raise StorageInitializationError("mountpoint_not_empty")

    def _verify_mount(
        self,
        role: DataRole,
        observation: DeviceObservation,
    ) -> None:
        specs_by_role: Mapping[Role, RoleSpec] = _ips().SPECS_BY_ROLE
        spec = specs_by_role[role]
        record = self._findmnt_record(spec.mount_path)
        options = record.get("options")
        size = record.get("size")
        if isinstance(size, str) and re.fullmatch(r"[0-9]+", size):
            size_value = int(size)
        elif isinstance(size, int) and not isinstance(size, bool):
            size_value = size
        else:
            raise StorageInitializationError("mount_readback_invalid")
        if (
            record.get("target") != str(spec.mount_path)
            or record.get("fstype") != "xfs"
            or record.get("fsroot") != "/"
            or record.get("maj:min") != observation.major_minor
            or not isinstance(options, str)
            or not {"rw", "nodev", "nosuid"} <= set(options.split(","))
            or "ro" in set(options.split(","))
            or size_value < observation.size_bytes * 98 // 100
            or size_value > observation.size_bytes
        ):
            raise StorageInitializationError("mounted_filesystem_contract_mismatch")

    def _mount_role(self, role: DataRole, observation: DeviceObservation) -> None:
        ips = _ips()
        specs_by_role: Mapping[Role, RoleSpec] = ips.SPECS_BY_ROLE
        spec = specs_by_role[role]
        try:
            existing = self._findmnt_record(spec.mount_path)
        except StorageInitializationError as exc:
            if exc.code != "mount_readback_failed":
                raise
        else:
            if existing.get("target") == str(spec.mount_path):
                self._verify_mount(role, observation)
                return
        self._run(
            (ips.MOUNT_BINARY, "--", str(spec.mount_path)),
            code="mount_failed",
        )
        self._verify_mount(role, observation)

    def _set_mount_permissions_and_directories(
        self,
        observations: Mapping[Role, DeviceObservation],
    ) -> None:
        ips = _ips()
        os_mod = ips.os
        data_specs: tuple[RoleSpec, ...] = ips.DATA_SPECS
        for spec in data_specs:
            observation = observations[spec.role]
            self._verify_mount(cast(DataRole, spec.role), observation)
            try:
                os_mod.chown(
                    spec.mount_path,
                    spec.mount_uid,
                    spec.mount_gid,
                    follow_symlinks=False,
                )
                os_mod.chmod(spec.mount_path, spec.mount_mode, follow_symlinks=False)
                ips._fsync_directory(spec.mount_path)
            except OSError as exc:
                raise StorageInitializationError(
                    "mountpoint_permission_update_failed"
                ) from exc
            for directory in spec.directories:
                if not os_mod.path.lexists(directory.path):
                    ips._create_fixed_directory(
                        directory.path,
                        uid=directory.uid,
                        gid=directory.gid,
                        mode=directory.mode,
                    )
                else:
                    metadata = directory.path.lstat()
                    if (
                        not stat.S_ISDIR(metadata.st_mode)
                        or stat.S_ISLNK(metadata.st_mode)
                        or metadata.st_dev != spec.mount_path.lstat().st_dev
                        or not ips._directory_is_empty(directory.path)
                    ):
                        raise StorageInitializationError(
                            "existing_data_directory_unsafe"
                        )
                    try:
                        os_mod.chown(
                            directory.path,
                            directory.uid,
                            directory.gid,
                            follow_symlinks=False,
                        )
                        os_mod.chmod(
                            directory.path,
                            directory.mode,
                            follow_symlinks=False,
                        )
                        ips._fsync_directory(directory.path)
                        ips._fsync_directory(directory.path.parent)
                    except OSError as exc:
                        raise StorageInitializationError(
                            "directory_permission_update_failed"
                        ) from exc
                metadata = directory.path.lstat()
                mount_metadata = spec.mount_path.lstat()
                if metadata.st_dev != mount_metadata.st_dev:
                    raise StorageInitializationError("directory_crosses_filesystem")

    def _verify_xfs_ftype(
        self,
        path: Path,
        *,
        pass_fds: Sequence[int] = (),
    ) -> None:
        ips = _ips()
        result = self._run(
            (ips.XFS_INFO_BINARY, str(path)),
            code="xfs_info_failed",
            pass_fds=pass_fds,
        )
        try:
            output = result.stdout.decode("ascii", errors="strict")
        except UnicodeError as exc:
            raise StorageInitializationError("xfs_info_invalid") from exc
        values = re.findall(
            rb"(?:^|[,\s])ftype=([01])(?=$|[,\s])",
            result.stdout,
        )
        if values != [b"1"] or "ftype=1" not in output:
            raise StorageInitializationError("xfs_ftype_required")
