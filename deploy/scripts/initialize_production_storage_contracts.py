"""生产存储初始化的常量、规格契约、数据结构与纯解析函数。"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol, cast

GIB = 1024**3
SCHEMA_VERSION = 1
PLAN_SCHEMA_VERSION = 1
STATE_SCHEMA_VERSION = 1
INTENT_SCHEMA_VERSION = 1
COMMAND_TIMEOUT_SECONDS = 30
MKFS_TIMEOUT_SECONDS = 300
MAX_COMMAND_OUTPUT_BYTES = 2 * 1024 * 1024
MAX_MANIFEST_BYTES = 128 * 1024
MAX_CONTROL_FILE_BYTES = 512 * 1024
MAX_FSTAB_BYTES = 1024 * 1024
SAMPLE_BYTES = 1024 * 1024
SAMPLE_COUNT = 10
BLKGETSIZE64 = 0x80081272
AT_FDCWD = -100
RENAME_NOREPLACE = 1

MANIFEST_DEFAULT = Path("/etc/sms-platform/production-storage-manifest.json")
STATE_PATH = Path("/etc/sms-platform/production-storage-state.json")
INTENT_PATH = Path("/etc/sms-platform/production-storage-intent.json")
LOCK_PATH = Path("/etc/sms-platform/.production-storage-init.lock")
FSTAB_PATH = Path("/etc/fstab")
SMS_STORAGE_ROOT = Path("/var/lib/sms-platform")
MACHINE_ID_PATH = Path("/etc/machine-id")
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
PID1_MOUNT_NS = Path("/proc/1/ns/mnt")
SELF_MOUNT_NS = Path("/proc/self/ns/mnt")
HOST_ROOT_PATH = Path("/")
PID1_ROOT_PATH = Path("/proc/1/root")
PID1_COMM_PATH = Path("/proc/1/comm")
SYS_VENDOR_PATH = Path("/sys/class/dmi/id/sys_vendor")
PRODUCT_UUID_PATH = Path("/sys/class/dmi/id/product_uuid")
OS_RELEASE_PATH = Path("/usr/lib/os-release")
PROC_SWAPS_PATH = Path("/proc/swaps")
SWAP_FILE_PATH = Path("/swap.img")

LSBLK_BINARY = "/usr/bin/lsblk"
FINDMNT_BINARY = "/usr/bin/findmnt"
BLKID_BINARY = "/usr/sbin/blkid"
WIPEFS_BINARY = "/usr/sbin/wipefs"
MKFS_XFS_BINARY = "/usr/sbin/mkfs.xfs"
XFS_INFO_BINARY = "/usr/sbin/xfs_info"
MOUNT_BINARY = "/usr/bin/mount"
SYSTEMCTL_BINARY = "/usr/bin/systemctl"
SYSTEMD_DETECT_VIRT_BINARY = "/usr/bin/systemd-detect-virt"
UDEVADM_BINARY = "/usr/bin/udevadm"
TIMEDATECTL_BINARY = "/usr/bin/timedatectl"

SAFE_CHANGE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{2,63}")
SAFE_REVIEWER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{1,63}")
SAFE_IDENTITY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+ /-]{0,127}")
MAJOR_MINOR_RE = re.compile(r"(?:0|[1-9][0-9]*):(?:0|[1-9][0-9]*)")
BY_ID_BASENAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+-]{2,255}")
DM_LVM_BY_ID_BASENAME_RE = re.compile(r"dm-uuid-LVM-[A-Za-z0-9]{64}")
CANONICAL_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)
FAT_UUID_RE = re.compile(r"[0-9A-F]{4}-[0-9A-F]{4}")
XFS_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
LVM_IDENTIFIER_RE = re.compile(
    r"[A-Za-z0-9]{6}(?:-[A-Za-z0-9]{4}){5}-[A-Za-z0-9]{6}"
)
SAFE_FSTAB_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+-]{0,127}")
EFI_SYSTEM_PARTITION_GUID = "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
LINUX_FILESYSTEM_PARTITION_GUID = "0fc63daf-8483-4772-8e79-3d69d8477de4"
OS_LOGICAL_SECTOR_BYTES = 512
OS_EFI_PARTITION_NUMBER = 1
OS_EFI_PARTITION_START_SECTOR = 2_048
OS_EFI_PARTITION_BYTES = 1_127_219_200
OS_BOOT_PARTITION_NUMBER = 2
OS_BOOT_PARTITION_START_SECTOR = 2_203_648
OS_BOOT_PARTITION_BYTES = 2 * GIB
OS_LVM_PARTITION_NUMBER = 3
OS_LVM_PARTITION_START_SECTOR = 6_397_952
OS_LVM_PARTITION_BASELINE_BYTES = 104_097_382_400
OS_ROOT_LV_BASELINE_BYTES = 104_094_236_672
OS_LAYOUT_TAIL_TOLERANCE_BYTES = 8 * 1024**2
OS_ROOT_FILESYSTEM_MINIMUM_BYTES = 94 * GIB
OS_ROOT_FILESYSTEM_MINIMUM_LV_PERCENT = 97
OS_ROOT_LV_PATH = Path("/dev/mapper/ubuntu--vg-ubuntu--lv")
SWAP_FILE_BYTES = 8 * GIB
SWAP_ACTIVE_HEADER_MAX_BYTES = 64 * 1024
EXPECTED_FINDMNT_SWAP_WARNING_STDOUT = (
    b"none\n"
    b"   [W] non-bind mount source /swap.img is a directory or regular file\n"
)
EXPECTED_FINDMNT_SWAP_WARNING_STDERR = (
    b"\n0 parse errors, 0 errors, 1 warning\n"
)
EXPECTED_FINDMNT_CLEAN_SUMMARY = b"Success, no errors or warnings detected"
INSTALLED_ENTRYPOINT = Path("/usr/local/sbin/sms-production-storage-init")
INSTALLED_MODULE_DIR = Path("/usr/local/libexec/sms-platform/storage-init")
SUBMODULE_FILENAMES: tuple[str, ...] = (
    "initialize_production_storage_contracts.py",
    "initialize_production_storage_execution.py",
    "initialize_production_storage_io.py",
    "initialize_production_storage_preflight.py",
    "initialize_production_storage_state.py",
)
PSEUDO_FSTAB_TYPES = frozenset(
    {
        "cgroup",
        "cgroup2",
        "devpts",
        "proc",
        "securityfs",
        "sysfs",
        "tmpfs",
    }
)

Role = Literal["os", "docker", "postgres", "redis", "runtime"]
DataRole = Literal["docker", "postgres", "redis", "runtime"]
Phase = Literal[
    "prepared",
    "formatting",
    "formatted",
    "fstab_prepared",
    "fstab_written",
    "mounting",
    "directories",
    "verifying",
]


def _ips() -> Any:
    """动态读取主入口模块，使针对 initialize_production_storage 的 monkeypatch 透传生效。"""

    module = sys.modules.get("initialize_production_storage")
    if module is not None:
        return module
    import initialize_production_storage

    return initialize_production_storage


class StorageInitializationError(RuntimeError):
    """A bounded production-storage failure with a safe machine-readable code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _findmnt_verify_output_is_accepted(stdout: bytes, stderr: bytes) -> bool:
    """Accept a clean result or Noble's sole known swapfile warning."""

    clean = not stderr and stdout.strip() in {b"", EXPECTED_FINDMNT_CLEAN_SUMMARY}
    known_swap_warning = (
        stdout == EXPECTED_FINDMNT_SWAP_WARNING_STDOUT
        and stderr == EXPECTED_FINDMNT_SWAP_WARNING_STDERR
    )
    return clean or known_swap_warning


@dataclass(frozen=True, slots=True)
class CommandResult:
    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""


class CommandRunner(Protocol):
    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_seconds: int,
        pass_fds: Sequence[int] = (),
    ) -> CommandResult: ...


class ConfirmationReader(Protocol):
    def confirm(self, plan: LivePlan) -> None: ...


@dataclass(frozen=True, slots=True)
class DirectorySpec:
    path: Path
    uid: int
    gid: int
    mode: int


@dataclass(frozen=True, slots=True)
class RoleSpec:
    role: Role
    nominal_gib: int
    mount_path: Path
    mount_uid: int
    mount_gid: int
    mount_mode: int
    label: str | None
    directories: tuple[DirectorySpec, ...] = ()

    @property
    def nominal_bytes(self) -> int:
        return self.nominal_gib * GIB


@dataclass(frozen=True, slots=True)
class DockerBindMountSpec:
    role: DataRole
    source_path: Path
    target_path: Path

    @property
    def filesystem_root(self) -> Path:
        specs_by_role: Mapping[Role, RoleSpec] = _ips().SPECS_BY_ROLE
        return Path("/") / self.source_path.relative_to(
            specs_by_role[self.role].mount_path
        )


ROLE_SPECS: tuple[RoleSpec, ...] = (
    RoleSpec("os", 100, Path("/"), 0, 0, 0o755, None),
    RoleSpec("docker", 250, Path("/var/lib/docker"), 0, 0, 0o710, "sms_docker"),
    RoleSpec(
        "postgres",
        400,
        Path("/var/lib/sms-platform/postgres"),
        0,
        0,
        0o750,
        "sms_pg",
        (DirectorySpec(Path("/var/lib/sms-platform/postgres/pgdata"), 70, 70, 0o700),),
    ),
    RoleSpec(
        "redis",
        100,
        Path("/var/lib/sms-platform/redis"),
        0,
        0,
        0o750,
        "sms_redis",
        (
            DirectorySpec(Path("/var/lib/sms-platform/redis/broker"), 999, 1000, 0o700),
            DirectorySpec(Path("/var/lib/sms-platform/redis/auth"), 999, 1000, 0o700),
            DirectorySpec(Path("/var/lib/sms-platform/redis/control"), 999, 1000, 0o700),
        ),
    ),
    RoleSpec(
        "runtime",
        200,
        Path("/var/lib/sms-platform/runtime"),
        0,
        0,
        0o750,
        "sms_runtime",
        (
            DirectorySpec(
                Path("/var/lib/sms-platform/runtime/imports"), 10001, 10001, 0o700
            ),
            DirectorySpec(
                Path("/var/lib/sms-platform/runtime/exports"), 10001, 10001, 0o700
            ),
            DirectorySpec(
                Path("/var/lib/sms-platform/runtime/raw-spill"), 10001, 10001, 0o700
            ),
            DirectorySpec(Path("/var/lib/sms-platform/runtime/backups"), 0, 0, 0o700),
        ),
    ),
)
SPECS_BY_ROLE = {spec.role: spec for spec in ROLE_SPECS}
DATA_SPECS = ROLE_SPECS[1:]
DATA_ROLES = cast(tuple[DataRole, ...], tuple(spec.role for spec in DATA_SPECS))
DOCKER_VOLUME_ROOT = Path("/var/lib/docker/volumes")
DOCKER_BIND_MOUNT_SPECS = (
    DockerBindMountSpec(
        "postgres",
        Path("/var/lib/sms-platform/postgres/pgdata"),
        DOCKER_VOLUME_ROOT / "sms-platform_pgdata" / "_data",
    ),
    DockerBindMountSpec(
        "redis",
        Path("/var/lib/sms-platform/redis/broker"),
        DOCKER_VOLUME_ROOT / "sms-platform_redisdata" / "_data",
    ),
    DockerBindMountSpec(
        "redis",
        Path("/var/lib/sms-platform/redis/auth"),
        DOCKER_VOLUME_ROOT / "sms-platform_redisauthdata" / "_data",
    ),
    DockerBindMountSpec(
        "redis",
        Path("/var/lib/sms-platform/redis/control"),
        DOCKER_VOLUME_ROOT / "sms-platform_rediscontroldata" / "_data",
    ),
    DockerBindMountSpec(
        "runtime",
        Path("/var/lib/sms-platform/runtime/imports"),
        DOCKER_VOLUME_ROOT / "sms-platform_importdata" / "_data",
    ),
    DockerBindMountSpec(
        "runtime",
        Path("/var/lib/sms-platform/runtime/exports"),
        DOCKER_VOLUME_ROOT / "sms-platform_exportdata" / "_data",
    ),
    DockerBindMountSpec(
        "runtime",
        Path("/var/lib/sms-platform/runtime/raw-spill"),
        DOCKER_VOLUME_ROOT / "sms-platform_rawspill" / "_data",
    ),
)


@dataclass(frozen=True, slots=True)
class ManifestDevice:
    by_id: Path
    expected_serial: str
    filesystem_uuid: str | None


@dataclass(frozen=True, slots=True)
class StorageManifest:
    change_id: str
    reviewer: str
    not_after: datetime
    devices: Mapping[Role, ManifestDevice]
    sha256: str


@dataclass(frozen=True, slots=True)
class BlockNode:
    path: Path
    device_type: str
    size_bytes: int
    serial: str
    wwn: str
    read_only: bool
    removable: bool
    major_minor: str
    filesystem: str
    label: str
    filesystem_uuid: str
    mountpoints: tuple[str, ...]
    children: tuple[BlockNode, ...]
    partition_table_type: str = ""
    partition_type: str = ""
    partition_uuid: str = ""
    partition_number: int = 0
    start_sector: int = 0
    logical_sector_size: int = 0


@dataclass(frozen=True, slots=True)
class DeviceObservation:
    role: Role
    by_id: Path
    resolved_path: Path
    size_bytes: int
    serial: str
    wwn: str
    major_minor: str
    filesystem: str
    label: str
    filesystem_uuid: str
    mountpoints: tuple[str, ...]
    identity_sha256: str

    def plan_payload(self) -> dict[str, object]:
        specs_by_role: Mapping[Role, RoleSpec] = _ips().SPECS_BY_ROLE
        spec = specs_by_role[self.role]
        payload: dict[str, object] = {
            "by_id": str(self.by_id),
            "identity_sha256": self.identity_sha256,
            "major_minor": self.major_minor,
            "mount_path": str(spec.mount_path),
            "nominal_size_bytes": spec.nominal_bytes,
            "role": self.role,
            "serial": self.serial,
        }
        if self.role != "os":
            payload.update(
                {
                    "filesystem": "xfs",
                    "label": spec.label,
                    "mount_options": "defaults,nodev,nosuid",
                }
            )
        return payload


@dataclass(frozen=True, slots=True)
class LivePlan:
    canonical: Mapping[str, object]
    sha256: str
    observations: Mapping[Role, DeviceObservation]
    confirmation_token: str

    def public_payload(self) -> dict[str, object]:
        return {
            "action": "plan",
            **self.canonical,
            "confirmation_token": self.confirmation_token,
            "plan_sha256": self.sha256,
            "status": "ready",
        }


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _parse_canonical_uuid(value: object) -> str:
    if not isinstance(value, str) or XFS_UUID_RE.fullmatch(value) is None:
        raise StorageInitializationError("manifest_filesystem_uuid_invalid")
    try:
        parsed = uuid.UUID(value)
    except ValueError as exc:
        raise StorageInitializationError("manifest_filesystem_uuid_invalid") from exc
    if str(parsed) != value or parsed.version != 4:
        raise StorageInitializationError("manifest_filesystem_uuid_invalid")
    return value


def _parse_any_canonical_uuid(value: object, *, code: str) -> str:
    if not isinstance(value, str) or CANONICAL_UUID_RE.fullmatch(value) is None:
        raise StorageInitializationError(code)
    try:
        parsed = uuid.UUID(value)
    except ValueError as exc:
        raise StorageInitializationError(code) from exc
    if str(parsed) != value:
        raise StorageInitializationError(code)
    return value


def _parse_not_after(
    value: object,
    *,
    now: datetime,
    allow_expired_recovery: bool,
) -> datetime:
    if not isinstance(value, str) or len(value) > 64:
        raise StorageInitializationError("manifest_expiry_invalid")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise StorageInitializationError("manifest_expiry_invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise StorageInitializationError("manifest_expiry_invalid")
    normalized_now = now.astimezone(UTC)
    normalized_expiry = parsed.astimezone(UTC)
    if not allow_expired_recovery:
        if normalized_expiry <= normalized_now:
            raise StorageInitializationError("manifest_expired")
        if (normalized_expiry - normalized_now).total_seconds() > 24 * 60 * 60:
            raise StorageInitializationError("manifest_expiry_too_far")
    return parsed


def _safe_by_id(value: object) -> Path:
    if not isinstance(value, str) or "\x00" in value or "\n" in value:
        raise StorageInitializationError("manifest_by_id_invalid")
    path = Path(value)
    if (
        path.parent != Path("/dev/disk/by-id")
        or path.name in {"", ".", ".."}
        or BY_ID_BASENAME_RE.fullmatch(path.name) is None
        or re.search(r"-part[0-9]+$", path.name, re.IGNORECASE) is not None
    ):
        raise StorageInitializationError("manifest_by_id_invalid")
    return path


def parse_manifest(
    payload: bytes,
    *,
    now: datetime,
    allow_expired_recovery: bool = False,
) -> StorageManifest:
    """Parse the closed manifest schema used by plan/apply and exact-intent recovery.

    The recovery exception only relaxes the time window.  ``resume`` separately
    requires the unchanged raw manifest SHA-256 already sealed into durable intent.
    """

    ips = _ips()
    if len(payload) > ips.MAX_MANIFEST_BYTES:
        raise StorageInitializationError("manifest_too_large")
    try:
        raw = json.loads(payload)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise StorageInitializationError("manifest_json_invalid") from exc
    if not isinstance(raw, dict) or set(raw) != {
        "change_id",
        "devices",
        "not_after",
        "reviewer",
        "schema_version",
    }:
        raise StorageInitializationError("manifest_schema_invalid")
    if raw["schema_version"] != ips.SCHEMA_VERSION:
        raise StorageInitializationError("manifest_schema_invalid")
    change_id = raw["change_id"]
    reviewer = raw["reviewer"]
    if (
        not isinstance(change_id, str)
        or SAFE_CHANGE_ID_RE.fullmatch(change_id) is None
        or ".." in change_id
    ):
        raise StorageInitializationError("manifest_change_id_invalid")
    if not isinstance(reviewer, str) or SAFE_REVIEWER_RE.fullmatch(reviewer) is None:
        raise StorageInitializationError("manifest_reviewer_invalid")
    raw_devices = raw["devices"]
    role_specs: tuple[RoleSpec, ...] = ips.ROLE_SPECS
    specs_by_role: Mapping[Role, RoleSpec] = ips.SPECS_BY_ROLE
    if not isinstance(raw_devices, dict) or set(raw_devices) != set(specs_by_role):
        raise StorageInitializationError("manifest_devices_invalid")
    devices: dict[Role, ManifestDevice] = {}
    filesystem_uuids: set[str] = set()
    by_ids: set[Path] = set()
    serials: set[str] = set()
    for spec in role_specs:
        raw_device = raw_devices.get(spec.role)
        expected_keys = {"by_id", "expected_serial"}
        if spec.role != "os":
            expected_keys.add("filesystem_uuid")
        if not isinstance(raw_device, dict) or set(raw_device) != expected_keys:
            raise StorageInitializationError("manifest_device_schema_invalid")
        by_id = _safe_by_id(raw_device["by_id"])
        serial = raw_device["expected_serial"]
        if (
            not isinstance(serial, str)
            or SAFE_IDENTITY_RE.fullmatch(serial) is None
            or serial != serial.strip()
        ):
            raise StorageInitializationError("manifest_serial_invalid")
        filesystem_uuid = (
            _parse_canonical_uuid(raw_device["filesystem_uuid"])
            if spec.role != "os"
            else None
        )
        if by_id in by_ids or serial in serials:
            raise StorageInitializationError("manifest_device_identity_reused")
        by_ids.add(by_id)
        serials.add(serial)
        if filesystem_uuid is not None:
            if filesystem_uuid in filesystem_uuids:
                raise StorageInitializationError("manifest_filesystem_uuid_reused")
            filesystem_uuids.add(filesystem_uuid)
        devices[spec.role] = ManifestDevice(by_id, serial, filesystem_uuid)
    return StorageManifest(
        change_id=change_id,
        reviewer=reviewer,
        not_after=_parse_not_after(
            raw["not_after"],
            now=now,
            allow_expired_recovery=allow_expired_recovery,
        ),
        devices=devices,
        sha256=_sha256(payload),
    )


def _parse_bool(value: object, *, code: str) -> bool:
    if value is True or value in {1, "1"}:
        return True
    if value is False or value in {0, "0", None, ""}:
        return False
    raise StorageInitializationError(code)


def _parse_nonnegative_int(value: object, *, code: str) -> int:
    if isinstance(value, bool):
        raise StorageInitializationError(code)
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"(?:0|[1-9][0-9]*)", value):
        return int(value)
    raise StorageInitializationError(code)


def _parse_optional_nonnegative_int(value: object, *, code: str) -> int:
    if value is None or value == "":
        return 0
    return _parse_nonnegative_int(value, code=code)


def _parse_mountpoints(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    raw_values = value if isinstance(value, list) else [value]
    result: list[str] = []
    for item in raw_values:
        if item is None or item == "":
            continue
        if not isinstance(item, str) or "\x00" in item or "\n" in item:
            raise StorageInitializationError("lsblk_mountpoints_invalid")
        result.append(item)
    return tuple(result)


def _parse_block_node(value: object) -> BlockNode:
    if not isinstance(value, dict):
        raise StorageInitializationError("lsblk_shape_invalid")
    try:
        path_value = value["path"]
        device_type = value["type"]
        major_minor = value["maj:min"]
    except KeyError as exc:
        raise StorageInitializationError("lsblk_shape_invalid") from exc
    if (
        not isinstance(path_value, str)
        or not path_value.startswith("/dev/")
        or "\x00" in path_value
        or not isinstance(device_type, str)
        or MAJOR_MINOR_RE.fullmatch(str(major_minor)) is None
    ):
        raise StorageInitializationError("lsblk_shape_invalid")
    children_value = value.get("children", [])
    if children_value is None:
        children_value = []
    if not isinstance(children_value, list):
        raise StorageInitializationError("lsblk_shape_invalid")
    string_fields: dict[str, str] = {}
    for field in (
        "serial",
        "wwn",
        "fstype",
        "label",
        "uuid",
        "pttype",
        "parttype",
        "partuuid",
    ):
        item = value.get(field)
        if item is None:
            string_fields[field] = ""
        elif not isinstance(item, str) or "\x00" in item or "\n" in item:
            raise StorageInitializationError("lsblk_shape_invalid")
        else:
            string_fields[field] = item
    return BlockNode(
        path=Path(path_value),
        device_type=device_type,
        size_bytes=_parse_nonnegative_int(value.get("size"), code="lsblk_size_invalid"),
        serial=string_fields["serial"],
        wwn=string_fields["wwn"],
        read_only=_parse_bool(value.get("ro"), code="lsblk_read_only_invalid"),
        removable=_parse_bool(value.get("rm"), code="lsblk_removable_invalid"),
        major_minor=str(major_minor),
        filesystem=string_fields["fstype"],
        label=string_fields["label"],
        filesystem_uuid=string_fields["uuid"].lower(),
        mountpoints=_parse_mountpoints(value.get("mountpoints")),
        children=tuple(_parse_block_node(child) for child in children_value),
        partition_table_type=string_fields["pttype"].lower(),
        partition_type=string_fields["parttype"].lower(),
        partition_uuid=string_fields["partuuid"].lower(),
        partition_number=_parse_optional_nonnegative_int(
            value.get("partn"),
            code="lsblk_partition_number_invalid",
        ),
        start_sector=_parse_optional_nonnegative_int(
            value.get("start"),
            code="lsblk_partition_start_invalid",
        ),
        logical_sector_size=_parse_optional_nonnegative_int(
            value.get("log-sec"),
            code="lsblk_sector_size_invalid",
        ),
    )


def parse_lsblk(payload: bytes) -> tuple[BlockNode, ...]:
    """Parse one bounded lsblk JSON snapshot without accepting partial records."""

    try:
        raw = json.loads(payload)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise StorageInitializationError("lsblk_json_invalid") from exc
    if not isinstance(raw, dict) or set(raw) != {"blockdevices"}:
        raise StorageInitializationError("lsblk_shape_invalid")
    devices = raw["blockdevices"]
    if not isinstance(devices, list) or not devices:
        raise StorageInitializationError("lsblk_shape_invalid")
    return tuple(_parse_block_node(item) for item in devices)


def _flatten_nodes(
    roots: Sequence[BlockNode],
) -> tuple[dict[str, BlockNode], dict[str, str | None]]:
    by_device: dict[str, BlockNode] = {}
    parents: dict[str, str | None] = {}

    def visit(node: BlockNode, parent: str | None) -> None:
        if node.major_minor in by_device:
            raise StorageInitializationError("lsblk_device_identity_reused")
        by_device[node.major_minor] = node
        parents[node.major_minor] = parent
        for child in node.children:
            visit(child, node.major_minor)

    for root in roots:
        visit(root, None)
    return by_device, parents


def _ancestor_chain(device: str, parents: Mapping[str, str | None]) -> frozenset[str]:
    result: set[str] = set()
    current: str | None = device
    while current is not None:
        if current in result or current not in parents:
            raise StorageInitializationError("block_topology_invalid")
        result.add(current)
        current = parents[current]
    return frozenset(result)


def _safe_identity_digest(
    *,
    by_id: Path,
    node: BlockNode,
) -> str:
    def topology(current: BlockNode) -> dict[str, object]:
        return {
            "children": [topology(child) for child in current.children],
            "filesystem": current.filesystem,
            "filesystem_uuid": current.filesystem_uuid,
            "label": current.label,
            "logical_sector_size": current.logical_sector_size,
            "mountpoints": list(current.mountpoints),
            "partition_number": current.partition_number,
            "partition_table_type": current.partition_table_type,
            "partition_type": current.partition_type,
            "partition_uuid": current.partition_uuid,
            "start_sector": current.start_sector,
            "type": current.device_type,
        }

    identity: dict[str, object] = {
        "by_id": str(by_id),
        "serial": node.serial,
        "wwn": node.wwn,
    }
    if node.children:
        identity["topology"] = topology(node)
    return _sha256(_canonical_json(identity))
