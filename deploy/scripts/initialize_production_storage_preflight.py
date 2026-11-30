"""生产宿主机环境、工具、系统服务、根盘/swap 及 fstab 只读预检逻辑。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from initialize_production_storage_contracts import (
    CANONICAL_UUID_RE,
    COMMAND_TIMEOUT_SECONDS,
    FAT_UUID_RE,
    SAFE_FSTAB_TOKEN_RE,
    XFS_UUID_RE,
    CommandResult,
    CommandRunner,
    ConfirmationReader,
    DataRole,
    DeviceObservation,
    ManifestDevice,
    Role,
    RoleSpec,
    StorageInitializationError,
    StorageManifest,
    _ips,
    _parse_any_canonical_uuid,
    _sha256,
)


class _StoragePreflightMixin:
    """封装控制路径、宿主身份、运行环境、服务静默与 fstab 预检能力。"""

    def __init__(
        self,
        *,
        runner: CommandRunner | None = None,
        confirmation_reader: ConfirmationReader | None = None,
        manifest_path: Path | None = None,
        state_path: Path | None = None,
        intent_path: Path | None = None,
        lock_path: Path | None = None,
        fstab_path: Path | None = None,
        effective_uid: int | None = None,
        expected_uid: int = 0,
        now: datetime | None = None,
        script_path: Path | None = None,
    ) -> None:
        ips = _ips()
        self.runner: CommandRunner = runner or cast(
            CommandRunner, ips.SubprocessRunner()
        )
        self.confirmation_reader: ConfirmationReader = (
            confirmation_reader or cast(ConfirmationReader, ips.TtyConfirmationReader())
        )
        self.manifest_path: Path = (
            cast(Path, ips.MANIFEST_DEFAULT) if manifest_path is None else manifest_path
        )
        self.state_path: Path = (
            cast(Path, ips.STATE_PATH) if state_path is None else state_path
        )
        self.intent_path: Path = (
            cast(Path, ips.INTENT_PATH) if intent_path is None else intent_path
        )
        self.lock_path: Path = (
            cast(Path, ips.LOCK_PATH) if lock_path is None else lock_path
        )
        self.fstab_path: Path = (
            cast(Path, ips.FSTAB_PATH) if fstab_path is None else fstab_path
        )
        self.effective_uid: int = (
            int(ips.os.geteuid()) if effective_uid is None else effective_uid
        )
        self.expected_uid: int = expected_uid
        self._fixed_now: datetime | None = now
        self.now: datetime = now or datetime.now(UTC)
        self.script_path: Path = (
            Path(cast(str, ips.__file__)) if script_path is None else script_path
        )
        self._active_lock_fd: int | None = None
        self._active_manifest: StorageManifest

    def _current_time(self) -> datetime:
        return self._fixed_now or datetime.now(UTC)

    def _run(
        self,
        argv: Sequence[str],
        *,
        code: str,
        allowed_returncodes: frozenset[int] = frozenset({0}),
        timeout_seconds: int = COMMAND_TIMEOUT_SECONDS,
        pass_fds: Sequence[int] = (),
    ) -> CommandResult:
        result = self.runner.run(
            argv,
            timeout_seconds=timeout_seconds,
            pass_fds=pass_fds,
        )
        if result.returncode not in allowed_returncodes:
            raise StorageInitializationError(code)
        return result

    def _read_manifest(
        self,
        *,
        allow_expired_recovery: bool = False,
    ) -> StorageManifest:
        ips = _ips()
        payload, _metadata = cast(
            tuple[bytes, os.stat_result],
            ips._read_regular_secure(
                self.manifest_path,
                maximum_bytes=ips.MAX_MANIFEST_BYTES,
                expected_uid=self.expected_uid,
                modes=frozenset({0o600}),
            ),
        )
        return cast(
            StorageManifest,
            ips.parse_manifest(
                payload,
                now=self._current_time(),
                allow_expired_recovery=allow_expired_recovery,
            ),
        )

    def _script_sha256(self) -> str:
        ips = _ips()
        module_dir = (
            cast(Path, ips.INSTALLED_MODULE_DIR)
            if self.script_path == cast(Path, ips.INSTALLED_ENTRYPOINT)
            else self.script_path.parent
        )
        digest = hashlib.sha256()
        submodules = cast(tuple[str, ...], ips.SUBMODULE_FILENAMES)
        targets = (
            (self.script_path, frozenset({0o755})),
            *((module_dir / name, frozenset({0o444, 0o644, 0o755})) for name in submodules),
        )
        for path, allowed_modes in targets:
            payload, metadata = cast(
                tuple[bytes, os.stat_result],
                ips._read_regular_secure(
                    path,
                    maximum_bytes=2 * 1024 * 1024,
                    expected_uid=self.expected_uid,
                    modes=allowed_modes,
                ),
            )
            if metadata.st_mode & 0o022:
                raise StorageInitializationError("script_file_unsafe")
            digest.update(f"{path.name}\0".encode("ascii"))
            digest.update(payload)
            digest.update(b"\0")
        return digest.hexdigest()

    def _host_identity(self) -> dict[str, str]:
        ips = _ips()
        machine, _ = cast(
            tuple[bytes, os.stat_result],
            ips._read_regular_secure(
                ips.MACHINE_ID_PATH,
                maximum_bytes=256,
                expected_uid=0,
                modes=frozenset({0o444, 0o644}),
            ),
        )
        boot, _ = cast(
            tuple[bytes, os.stat_result],
            ips._read_regular_secure(
                ips.BOOT_ID_PATH,
                maximum_bytes=256,
                expected_uid=0,
                modes=frozenset({0o444, 0o400}),
            ),
        )
        product, _ = cast(
            tuple[bytes, os.stat_result],
            ips._read_regular_secure(
                ips.PRODUCT_UUID_PATH,
                maximum_bytes=256,
                expected_uid=0,
                modes=frozenset({0o444, 0o400}),
            ),
        )
        values = {
            "boot_id": boot.decode("ascii", errors="strict").strip().lower(),
            "machine_id_sha256": _sha256(machine.strip()),
            "product_uuid_sha256": _sha256(product.strip().lower()),
        }
        if XFS_UUID_RE.fullmatch(values["boot_id"]) is None:
            try:
                uuid.UUID(values["boot_id"])
            except ValueError as exc:
                raise StorageInitializationError("host_identity_invalid") from exc
        return values

    def _require_control_path_contract(self) -> None:
        parent = self.state_path.parent
        if (
            not self.manifest_path.is_absolute()
            or not self.state_path.is_absolute()
            or not self.intent_path.is_absolute()
            or not self.lock_path.is_absolute()
            or parent != self.intent_path.parent
            or parent != self.manifest_path.parent
            or parent != self.lock_path.parent
        ):
            raise StorageInitializationError("control_paths_must_share_parent")

    def _require_real_vm_host(self) -> None:
        ips = _ips()
        os_mod = ips.os
        sys_mod = ips.sys
        if self.effective_uid != 0:
            raise StorageInitializationError("root_required")
        if tuple(sys_mod.version_info[:2]) != (3, 12) or os_mod.uname().machine not in {
            "amd64",
            "x86_64",
        }:
            raise StorageInitializationError("production_os_runtime_required")
        release, _ = cast(
            tuple[bytes, os.stat_result],
            ips._read_regular_secure(
                ips.OS_RELEASE_PATH,
                maximum_bytes=64 * 1024,
                expected_uid=0,
                modes=frozenset({0o444, 0o644}),
            ),
        )
        release_fields: dict[str, str] = {}
        try:
            release_text = release.decode("utf-8", errors="strict")
        except UnicodeError as exc:
            raise StorageInitializationError("production_os_runtime_required") from exc
        for raw_line in release_text.splitlines():
            if not raw_line or raw_line.lstrip().startswith("#"):
                continue
            key, separator, raw_value = raw_line.partition("=")
            if not separator or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
                raise StorageInitializationError("production_os_runtime_required")
            if key in release_fields:
                raise StorageInitializationError("production_os_runtime_required")
            value = raw_value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                value = value[1:-1]
            release_fields[key] = value
        if (
            release_fields.get("ID") != "ubuntu"
            or release_fields.get("VERSION_ID") != "24.04"
            or release_fields.get("VERSION_CODENAME") != "noble"
        ):
            raise StorageInitializationError("production_os_runtime_required")
        try:
            if os_mod.readlink(ips.PID1_MOUNT_NS) != os_mod.readlink(ips.SELF_MOUNT_NS):
                raise StorageInitializationError("private_mount_namespace_forbidden")
        except OSError as exc:
            raise StorageInitializationError("mount_namespace_unavailable") from exc
        ips._assert_same_directory_object(
            ips.HOST_ROOT_PATH,
            ips.PID1_ROOT_PATH,
            code="chroot_execution_forbidden",
        )
        pid1, _ = cast(
            tuple[bytes, os.stat_result],
            ips._read_regular_secure(
                ips.PID1_COMM_PATH,
                maximum_bytes=256,
                expected_uid=0,
                modes=frozenset({0o644, 0o444, 0o400}),
            ),
        )
        if pid1.decode("ascii", errors="strict").strip() != "systemd":
            raise StorageInitializationError("systemd_pid1_required")
        self._run(
            (ips.SYSTEMD_DETECT_VIRT_BINARY, "--quiet", "--container"),
            code="container_execution_forbidden",
            allowed_returncodes=frozenset({1}),
        )
        virtualization = self._run(
            (ips.SYSTEMD_DETECT_VIRT_BINARY, "--vm"),
            code="vmware_virtualization_required",
        )
        if virtualization.stdout.decode("ascii", errors="strict").strip() != "vmware":
            raise StorageInitializationError("vmware_virtualization_required")
        vendor, _ = cast(
            tuple[bytes, os.stat_result],
            ips._read_regular_secure(
                ips.SYS_VENDOR_PATH,
                maximum_bytes=256,
                expected_uid=0,
                modes=frozenset({0o444, 0o400}),
            ),
        )
        if vendor.decode("ascii", errors="strict").strip() != "VMware, Inc.":
            raise StorageInitializationError("vmware_host_required")
        for target, expected_fs in (
            ("/proc", "proc"),
            ("/sys", "sysfs"),
            ("/dev", "devtmpfs"),
        ):
            result = self._run(
                (
                    ips.FINDMNT_BINARY,
                    "--noheadings",
                    "--output",
                    "FSTYPE",
                    "--target",
                    target,
                ),
                code="host_mount_boundary_invalid",
            )
            if result.stdout.decode("ascii", errors="strict").strip() != expected_fs:
                raise StorageInitializationError("host_mount_boundary_invalid")

    def _require_tools(self) -> None:
        ips = _ips()
        for binary in (
            ips.LSBLK_BINARY,
            ips.FINDMNT_BINARY,
            ips.BLKID_BINARY,
            ips.WIPEFS_BINARY,
            ips.MKFS_XFS_BINARY,
            ips.XFS_INFO_BINARY,
            ips.MOUNT_BINARY,
            ips.SYSTEMCTL_BINARY,
            ips.SYSTEMD_DETECT_VIRT_BINARY,
            ips.UDEVADM_BINARY,
            ips.TIMEDATECTL_BINARY,
        ):
            try:
                metadata = Path(binary).stat()
            except OSError as exc:
                raise StorageInitializationError("required_tool_unavailable") from exc
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != 0
                or metadata.st_mode & 0o022
                or not metadata.st_mode & stat.S_IXUSR
            ):
                raise StorageInitializationError("required_tool_unsafe")
        ips._renameat2()

    def _require_time_contract(self) -> None:
        ips = _ips()
        timezone = self._run(
            (
                ips.TIMEDATECTL_BINARY,
                "show",
                "--property=Timezone",
                "--value",
            ),
            code="time_contract_unavailable",
        )
        synchronized = self._run(
            (
                ips.TIMEDATECTL_BINARY,
                "show",
                "--property=NTPSynchronized",
                "--value",
            ),
            code="time_contract_unavailable",
        )
        try:
            timezone_value = timezone.stdout.decode("ascii", errors="strict").strip()
            synchronized_value = (
                synchronized.stdout.decode("ascii", errors="strict").strip().lower()
            )
        except UnicodeError as exc:
            raise StorageInitializationError("time_contract_invalid") from exc
        if timezone_value != "Asia/Shanghai" or synchronized_value != "yes":
            raise StorageInitializationError("time_contract_invalid")

    def _require_services_stopped(self) -> None:
        ips = _ips()
        for unit in (
            "docker.service",
            "docker.socket",
            "containerd.service",
            "sms-platform.service",
        ):
            load = self._run(
                (
                    ips.SYSTEMCTL_BINARY,
                    "show",
                    "--property=LoadState",
                    "--value",
                    unit,
                ),
                code="service_state_unavailable",
            )
            load_state = load.stdout.decode("ascii", errors="strict").strip()
            if load_state not in {"masked", "not-found"}:
                raise StorageInitializationError("service_not_masked")
            active = self._run(
                (ips.SYSTEMCTL_BINARY, "is-active", unit),
                code="service_state_unavailable",
                allowed_returncodes=frozenset({0, 3, 4}),
            )
            if active.returncode == 0:
                raise StorageInitializationError("service_active")

    def _require_root_filesystem_contract(self) -> None:
        ips = _ips()
        result = self._run(
            (
                ips.FINDMNT_BINARY,
                "--noheadings",
                "--output",
                "FSTYPE",
                "--target",
                "/",
            ),
            code="root_filesystem_unavailable",
        )
        if result.stdout.decode("ascii", errors="strict").strip() != "ext4":
            raise StorageInitializationError("root_filesystem_must_be_ext4")
        try:
            root = cast(Path, ips.HOST_ROOT_PATH).lstat()
        except OSError as exc:
            raise StorageInitializationError("root_filesystem_unavailable") from exc
        capacity = self._root_filesystem_capacity()
        min_bytes: int = ips.OS_ROOT_FILESYSTEM_MINIMUM_BYTES
        if (
            not stat.S_ISDIR(root.st_mode)
            or root.st_uid != 0
            or root.st_gid != 0
            or stat.S_IMODE(root.st_mode) != 0o755
            or capacity < min_bytes
        ):
            raise StorageInitializationError("root_filesystem_contract_mismatch")
        self._require_swap_file_contract(root_device=root.st_dev)

    def _require_swap_file_contract(self, *, root_device: int) -> None:
        ips = _ips()
        os_mod = ips.os
        swap_file_path: Path = ips.SWAP_FILE_PATH
        swap_file_bytes: int = ips.SWAP_FILE_BYTES
        swap_header_max: int = ips.SWAP_ACTIVE_HEADER_MAX_BYTES
        flags = (
            os_mod.O_RDONLY
            | getattr(os_mod, "O_CLOEXEC", 0)
            | getattr(os_mod, "O_NOFOLLOW", 0)
        )
        try:
            descriptor = os_mod.open(swap_file_path, flags)
        except OSError as exc:
            raise StorageInitializationError("swap_file_unavailable") from exc
        try:
            metadata = os_mod.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_nlink != 1
                or metadata.st_uid != 0
                or metadata.st_gid != 0
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or metadata.st_dev != root_device
                or metadata.st_size != swap_file_bytes
                or metadata.st_blocks * 512 < metadata.st_size
            ):
                raise StorageInitializationError("swap_file_contract_mismatch")
        finally:
            os_mod.close(descriptor)

        swaps, _ = cast(
            tuple[bytes, os.stat_result],
            ips._read_regular_secure(
                ips.PROC_SWAPS_PATH,
                maximum_bytes=64 * 1024,
                expected_uid=0,
                modes=frozenset({0o444, 0o644}),
            ),
        )
        try:
            swap_lines = [
                line
                for line in swaps.decode("ascii", errors="strict").splitlines()
                if line.strip()
            ]
        except UnicodeError as exc:
            raise StorageInitializationError("swap_state_invalid") from exc
        if (
            not swap_lines
            or swap_lines[0].split() != ["Filename", "Type", "Size", "Used", "Priority"]
        ):
            raise StorageInitializationError("swap_state_invalid")
        if len(swap_lines) != 2:
            raise StorageInitializationError("swap_state_contract_mismatch")
        fields = swap_lines[1].split()
        if len(fields) != 5:
            raise StorageInitializationError("swap_state_contract_mismatch")
        try:
            active_size_bytes = int(fields[2]) * 1024
            used_bytes = int(fields[3]) * 1024
            priority = int(fields[4])
        except ValueError as exc:
            raise StorageInitializationError("swap_state_contract_mismatch") from exc
        if (
            fields[0] != str(swap_file_path)
            or fields[1] != "file"
            or active_size_bytes < swap_file_bytes - swap_header_max
            or active_size_bytes >= swap_file_bytes
            or used_bytes < 0
            or used_bytes > active_size_bytes
            or priority != -2
        ):
            raise StorageInitializationError("swap_state_contract_mismatch")

    def _root_filesystem_capacity(self) -> int:
        ips = _ips()
        try:
            filesystem = ips.os.statvfs("/")
        except OSError as exc:
            raise StorageInitializationError("root_filesystem_unavailable") from exc
        return int(filesystem.f_frsize * filesystem.f_blocks)

    def _assert_storage_parent_contract(self, *, allow_missing: bool) -> bool:
        ips = _ips()
        sms_root = ips.SMS_STORAGE_ROOT
        sms_root_exists = bool(
            ips._assert_path_chain(
                sms_root,
                allow_missing=allow_missing,
            )
        )
        if sms_root_exists:
            metadata = sms_root.lstat()
            if (
                metadata.st_uid != 0
                or metadata.st_gid != 0
                or stat.S_IMODE(metadata.st_mode) != 0o750
            ):
                raise StorageInitializationError("storage_parent_contract_mismatch")
        return sms_root_exists

    def _inspect_mountpoint_candidates(self) -> None:
        ips = _ips()
        data_specs: tuple[RoleSpec, ...] = ips.DATA_SPECS
        self._assert_storage_parent_contract(allow_missing=True)
        for spec in data_specs:
            exists = bool(ips._assert_path_chain(spec.mount_path, allow_missing=True))
            if not exists:
                continue
            metadata = spec.mount_path.lstat()
            if (
                metadata.st_uid != 0
                or metadata.st_gid != 0
                or stat.S_IMODE(metadata.st_mode) != spec.mount_mode
                or not ips._directory_is_empty(spec.mount_path)
            ):
                raise StorageInitializationError("mountpoint_not_empty_or_unsafe")

    def _root_filesystem_uuid(self) -> str:
        ips = _ips()
        result = self._run(
            (
                ips.FINDMNT_BINARY,
                "--noheadings",
                "--output",
                "UUID",
                "--target",
                "/",
            ),
            code="root_filesystem_uuid_unavailable",
        )
        try:
            value = result.stdout.decode("ascii", errors="strict").strip().lower()
        except UnicodeError as exc:
            raise StorageInitializationError("root_filesystem_uuid_invalid") from exc
        return _parse_any_canonical_uuid(
            value,
            code="root_filesystem_uuid_invalid",
        )

    def _findmnt_record(self, target: Path) -> dict[str, object]:
        ips = _ips()
        result = self._run(
            (
                ips.FINDMNT_BINARY,
                "--json",
                "--bytes",
                "--output",
                "SOURCE,TARGET,FSTYPE,OPTIONS,FSROOT,MAJ:MIN,SIZE",
                "--target",
                str(target),
            ),
            code="mount_readback_failed",
        )
        try:
            raw = json.loads(result.stdout)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise StorageInitializationError("mount_readback_invalid") from exc
        if not isinstance(raw, dict) or set(raw) != {"filesystems"}:
            raise StorageInitializationError("mount_readback_invalid")
        filesystems = raw["filesystems"]
        if not isinstance(filesystems, list) or len(filesystems) != 1:
            raise StorageInitializationError("mount_readback_invalid")
        item = filesystems[0]
        if not isinstance(item, dict):
            raise StorageInitializationError("mount_readback_invalid")
        return cast(dict[str, object], item)

    def _verify_current_fstab_semantics(self) -> None:
        self._verify_fstab_file(
            self.fstab_path,
            code="fstab_current_verification_failed",
        )

    def _verify_fstab_file(self, path: Path, *, code: str) -> None:
        ips = _ips()
        result = self._run(
            (
                ips.FINDMNT_BINARY,
                "--verify",
                "--tab-file",
                str(path),
            ),
            code=code,
        )
        if not ips._findmnt_verify_output_is_accepted(result.stdout, result.stderr):
            raise StorageInitializationError(code)

    def _inspect_fstab(self) -> tuple[bytes, os.stat_result, str]:
        ips = _ips()
        data_specs: tuple[RoleSpec, ...] = ips.DATA_SPECS
        payload, metadata = cast(
            tuple[bytes, os.stat_result],
            ips._read_regular_secure(
                self.fstab_path,
                maximum_bytes=ips.MAX_FSTAB_BYTES,
                expected_uid=0,
                modes=frozenset({0o600, 0o644}),
            ),
        )
        dummy_devices: dict[Role, ManifestDevice] = {
            "os": ManifestDevice(Path("/dev/disk/by-id/dummy-os"), "dummy-os", None)
        }
        for index, spec in enumerate(data_specs, start=1):
            dummy_devices[spec.role] = ManifestDevice(
                Path(f"/dev/disk/by-id/dummy-{spec.role}"),
                f"dummy-{spec.role}",
                f"00000000-0000-4000-8000-{index:012d}",
            )
        dummy = StorageManifest(
            "CHK-DUMMY",
            "reviewer",
            self.now,
            dummy_devices,
            "0" * 64,
        )
        ips.render_fstab(payload, dummy, "0" * 64)
        ips._assert_fstab_target_paths_safe(payload)
        try:
            text = payload.decode("utf-8", errors="strict")
        except UnicodeError as exc:
            raise StorageInitializationError("fstab_encoding_invalid") from exc
        required: dict[str, tuple[str, str, str, str, str, str]] = {}
        for raw_line in text.splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            fields = stripped.split()
            if len(fields) != 6:
                raise StorageInitializationError("fstab_malformed")
            target = fields[1]
            if target in required:
                raise StorageInitializationError("fstab_target_reused")
            required[target] = cast(tuple[str, str, str, str, str, str], tuple(fields))
        if set(required) != {"/", "/boot", "/boot/efi", "none"}:
            raise StorageInitializationError("fstab_os_contract_invalid")
        root_fields = required["/"]
        boot_fields = required["/boot"]
        efi_fields = required["/boot/efi"]
        swap_fields = required["none"]
        boot_source = Path(boot_fields[0])
        efi_source = Path(efi_fields[0])
        if (
            not ips._is_root_lvm_fstab_source(root_fields[0])
            or root_fields[2:] != ("ext4", "defaults", "0", "1")
            or boot_source.parent != Path("/dev/disk/by-uuid")
            or CANONICAL_UUID_RE.fullmatch(boot_source.name) is None
            or boot_fields[2:] != ("ext4", "defaults", "0", "1")
            or efi_source.parent != Path("/dev/disk/by-uuid")
            or FAT_UUID_RE.fullmatch(efi_source.name) is None
            or efi_fields[2:] != ("vfat", "defaults", "0", "1")
            or not ips._is_exact_swap_fstab_fields(list(swap_fields))
        ):
            raise StorageInitializationError("fstab_os_contract_invalid")
        for target_path, entry_fields in (
            (Path("/"), root_fields),
            (Path("/boot"), boot_fields),
            (Path("/boot/efi"), efi_fields),
        ):
            source_major_minor = self._fstab_source_major_minor(
                entry_fields[0], entry_fields[2]
            )
            mounted = self._findmnt_record(target_path)
            if source_major_minor != mounted.get("maj:min"):
                raise StorageInitializationError("fstab_mount_identity_mismatch")
        root_uuid = self._root_filesystem_uuid()
        self._verify_current_fstab_semantics()
        return payload, metadata, root_uuid

    def _fstab_source_major_minor(self, source: str, fs_type: str) -> str | None:
        ips = _ips()
        os_mod = ips.os
        if fs_type == "swap" and source == str(ips.SWAP_FILE_PATH):
            return None
        path: Path | None = None
        if source.startswith("/dev/"):
            path = Path(source)
        elif source.startswith("UUID=") or source.startswith("LABEL="):
            key, value = source.split("=", 1)
            if SAFE_FSTAB_TOKEN_RE.fullmatch(value) is None:
                raise StorageInitializationError("fstab_source_invalid")
            option = "-U" if key == "UUID" else "-L"
            resolved = self._run(
                (ips.BLKID_BINARY, option, value),
                code="fstab_source_unresolvable",
            )
            try:
                decoded = resolved.stdout.decode("ascii", errors="strict").strip()
            except UnicodeError as exc:
                raise StorageInitializationError("fstab_source_unresolvable") from exc
            if "\n" in decoded or not decoded.startswith("/dev/"):
                raise StorageInitializationError("fstab_source_unresolvable")
            path = Path(decoded)
        elif source.startswith("PARTUUID=") or source.startswith("PARTLABEL="):
            key, value = source.split("=", 1)
            if SAFE_FSTAB_TOKEN_RE.fullmatch(value) is None:
                raise StorageInitializationError("fstab_source_invalid")
            directory = "by-partuuid" if key == "PARTUUID" else "by-partlabel"
            path = Path("/dev/disk") / directory / value
        elif fs_type in ips.PSEUDO_FSTAB_TYPES:
            return None
        else:
            raise StorageInitializationError("fstab_source_unsupported")
        try:
            metadata = path.stat()
        except OSError as exc:
            raise StorageInitializationError("fstab_source_unresolvable") from exc
        if not stat.S_ISBLK(metadata.st_mode):
            raise StorageInitializationError("fstab_source_not_block_device")
        return f"{os_mod.major(metadata.st_rdev)}:{os_mod.minor(metadata.st_rdev)}"

    def _assert_fstab_sources_disjoint_from_data(
        self,
        payload: bytes,
        observations: Mapping[Role, DeviceObservation],
    ) -> None:
        data_roles: tuple[DataRole, ...] = _ips().DATA_ROLES
        try:
            text = payload.decode("utf-8", errors="strict")
        except UnicodeError as exc:
            raise StorageInitializationError("fstab_encoding_invalid") from exc
        protected = {observations[role].major_minor for role in data_roles}
        for raw_line in text.splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            fields = stripped.split()
            if len(fields) != 6:
                raise StorageInitializationError("fstab_malformed")
            major_minor = self._fstab_source_major_minor(fields[0], fields[2])
            if major_minor in protected:
                raise StorageInitializationError("fstab_references_data_device")

    def _assert_fstab_matches_plan(self, plan: Mapping[str, object]) -> None:
        ips = _ips()
        expected = plan.get("fstab")
        if not isinstance(expected, dict) or set(expected) != {"inode", "mode", "sha256"}:
            raise StorageInitializationError("stored_plan_invalid")
        payload, metadata = cast(
            tuple[bytes, os.stat_result],
            ips._read_regular_secure(
                self.fstab_path,
                maximum_bytes=ips.MAX_FSTAB_BYTES,
                expected_uid=0,
                modes=frozenset({0o600, 0o644}),
            ),
        )
        if (
            expected.get("inode") != metadata.st_ino
            or expected.get("mode") != f"{stat.S_IMODE(metadata.st_mode):04o}"
            or expected.get("sha256") != _sha256(payload)
        ):
            raise StorageInitializationError("fstab_changed_since_plan")
        ips._assert_fstab_target_paths_safe(payload)
        self._verify_current_fstab_semantics()
