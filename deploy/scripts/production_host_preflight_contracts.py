"""生产主机只读预检的固定契约常量、探针接口与输出结构。"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

OS_RELEASE_PATH = Path("/etc/os-release")
MEMINFO_PATH = Path("/proc/meminfo")
SYSTEMD_RUNTIME_PATH = Path("/run/systemd/system")
COMMAND_TIMEOUT_SECONDS = 5
MAX_OS_RELEASE_BYTES = 64 * 1024
MAX_MEMINFO_BYTES = 64 * 1024
MAX_COMMAND_OUTPUT_CHARS = 64 * 1024

EXPECTED_OS_ID = "ubuntu"
EXPECTED_OS_VERSION = "24.04"
EXPECTED_ARCHITECTURES = frozenset({"amd64", "x86_64"})
EXPECTED_VCPU_COUNT = 12
MINIMUM_MEMORY_KIB = 47 * 1024 * 1024

PYTHON_BINARY = "/usr/bin/python3"
SYSTEMCTL_BINARY = "/usr/bin/systemctl"
TIMEDATECTL_BINARY = "/usr/bin/timedatectl"
DOCKER_BINARY = "/usr/bin/docker"
OPENSSL_BINARY = "/usr/bin/openssl"
RSYNC_BINARY = "/usr/bin/rsync"
SSH_BINARY = "/usr/bin/ssh"
PSQL_BINARY = "/usr/bin/psql"
FINDMNT_BINARY = "/usr/bin/findmnt"
LSBLK_BINARY = "/usr/bin/lsblk"
BLKID_BINARY = "/usr/sbin/blkid"
XFS_INFO_BINARY = "/usr/sbin/xfs_info"
VMWARE_TOOLBOX_BINARY = "/usr/bin/vmware-toolbox-cmd"
DOCKER_ROOT_PATH = "/var/lib/docker"
DOCKER_ROOT_INFO_COMMAND = (
    DOCKER_BINARY,
    "info",
    "--format",
    "{{json .DockerRootDir}}",
)
DOCKER_DRIVER_INFO_COMMAND = (
    DOCKER_BINARY,
    "info",
    "--format",
    "{{json .Driver}}",
)
DOCKER_DRIVER_STATUS_COMMAND = (
    DOCKER_BINARY,
    "info",
    "--format",
    "{{json .DriverStatus}}",
)
DOCKER_LOGGING_DRIVER_COMMAND = (
    DOCKER_BINARY,
    "info",
    "--format",
    "{{json .LoggingDriver}}",
)
DOCKER_CGROUP_VERSION_COMMAND = (
    DOCKER_BINARY,
    "info",
    "--format",
    "{{json .CgroupVersion}}",
)
DOCKER_CGROUP_DRIVER_COMMAND = (
    DOCKER_BINARY,
    "info",
    "--format",
    "{{json .CgroupDriver}}",
)
DOCKER_FILESYSTEM_COMMAND = (
    FINDMNT_BINARY,
    "--noheadings",
    "--output",
    "FSTYPE",
    "--target",
    DOCKER_ROOT_PATH,
)
XFS_LAYOUT_COMMAND = (XFS_INFO_BINARY, DOCKER_ROOT_PATH)
OPEN_VM_TOOLS_SERVICE_COMMAND = (
    SYSTEMCTL_BINARY,
    "is-active",
    "--quiet",
    "open-vm-tools.service",
)

RESULT_EVENT = "production_host_preflight_result"
HostProfile = Literal["base", "runtime"]
HOST_PROFILES: tuple[HostProfile, ...] = ("base", "runtime")
BASE_CHECK_NAMES = (
    "operating_system",
    "architecture",
    "ga_kernel",
    "guest_vcpu",
    "guest_memory",
    "host_python",
    "systemd",
    "time_synchronized",
    "host_timezone",
    "open_vm_tools",
    "docker_client",
    "docker_compose",
    "openssl",
    "rsync",
    "ssh",
    "psql",
    "findmnt",
    "lsblk",
    "blkid",
    "xfs_info",
    "docker_storage_filesystem",
)
RUNTIME_CHECK_NAMES = (
    *BASE_CHECK_NAMES,
    "docker_root_dir",
    "docker_storage_backend",
    "docker_logging_driver",
    "docker_cgroup_version",
    "docker_cgroup_driver",
)
FAILURE_REASONS = frozenset(
    {
        "operating_system_mismatch",
        "architecture_mismatch",
        "ga_kernel_6_8_required",
        "guest_vcpu_12_required",
        "guest_memory_47_gib_minimum",
        "host_python_3_12_required",
        "systemd_unavailable",
        "systemd_255_required",
        "time_not_synchronized",
        "host_timezone_must_be_asia_shanghai",
        "open_vm_tools_unavailable",
        "open_vm_tools_service_inactive",
        "docker_client_unavailable",
        "docker_compose_v2_required",
        "docker_daemon_unavailable",
        "docker_root_dir_mismatch",
        "containerd_image_store_unapproved",
        "docker_storage_backend_unrecognized",
        "docker_logging_driver_mismatch",
        "docker_cgroup_version_mismatch",
        "docker_cgroup_driver_mismatch",
        "openssl_unavailable",
        "rsync_unavailable",
        "ssh_unavailable",
        "psql_16_required",
        "findmnt_unavailable",
        "lsblk_unavailable",
        "blkid_unavailable",
        "xfs_info_unavailable",
        "docker_filesystem_unavailable",
        "docker_filesystem_unsupported",
        "xfs_ftype_required",
    }
)


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Bounded command outcome used by the injectable host probe."""

    returncode: int
    stdout: str = ""
    stderr: str = ""


class HostProbe(Protocol):
    """Read-only observations required by the production host preflight."""

    def read_text(self, path: Path, maximum_bytes: int) -> str: ...

    def machine(self) -> str: ...

    def kernel_release(self) -> str: ...

    def cpu_count(self) -> int | None: ...

    def is_directory(self, path: Path) -> bool: ...

    def run(self, argv: Sequence[str]) -> CommandResult: ...


@dataclass(frozen=True, slots=True)
class CheckResult:
    """One bounded check result suitable for safe JSON output."""

    name: str
    passed: bool
    version: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.passed == (self.reason is not None):
            raise ValueError("a failed check requires exactly one fixed reason")
        if self.reason is not None and self.reason not in FAILURE_REASONS:
            raise ValueError("the failure reason is outside the fixed contract")

    def payload(self) -> dict[str, object]:
        result: dict[str, object] = {"passed": self.passed}
        if self.version is not None:
            result["version"] = self.version
        if self.reason is not None:
            result["reason"] = self.reason
        return result


@dataclass(frozen=True, slots=True)
class HostPreflightReport:
    """Complete production host baseline result."""

    profile: HostProfile
    checks: tuple[CheckResult, ...]

    @property
    def passed(self) -> bool:
        expected = BASE_CHECK_NAMES if self.profile == "base" else RUNTIME_CHECK_NAMES
        return tuple(check.name for check in self.checks) == expected and all(
            check.passed for check in self.checks
        )

    def payload(self) -> dict[str, object]:
        return {
            "checks": {check.name: check.payload() for check in self.checks},
            "event": RESULT_EVENT,
            "profile": self.profile,
            "status": "passed" if self.passed else "failed",
        }


def _parse_os_release(value: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for raw_line in value.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        candidate = raw_value.strip()
        if (
            len(candidate) >= 2
            and candidate[0] in {"'", '"'}
            and candidate[-1] == candidate[0]
        ):
            candidate = candidate[1:-1]
        fields[key.strip()] = candidate
    return fields


def _combined_output(result: CommandResult) -> str:
    return "\n".join((result.stdout, result.stderr))


def _matched_version(result: CommandResult, pattern: re.Pattern[str]) -> str | None:
    if result.returncode != 0:
        return None
    match = pattern.search(_combined_output(result))
    return match.group(1) if match is not None else None


def _version_check(
    probe: HostProbe,
    *,
    name: str,
    argv: Sequence[str],
    pattern: re.Pattern[str],
    failure_reason: str,
    required_prefix: tuple[int, ...] | None = None,
) -> CheckResult:
    result = probe.run(argv)
    version = _matched_version(result, pattern)
    passed = version is not None
    if version is not None and required_prefix is not None:
        numeric_prefix = tuple(
            int(part) for part in version.split(".")[: len(required_prefix)]
        )
        passed = numeric_prefix == required_prefix
    return CheckResult(
        name=name,
        passed=passed,
        version=version,
        reason=None if passed else failure_reason,
    )


def _json_string(result: CommandResult) -> str | None:
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        decoded: object = json.loads(result.stdout)
    except (json.JSONDecodeError, UnicodeError):
        return None
    return decoded if isinstance(decoded, str) else None


def _driver_status(result: CommandResult) -> tuple[tuple[str, str], ...] | None:
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        decoded: object = json.loads(result.stdout)
    except (json.JSONDecodeError, UnicodeError):
        return None
    if decoded is None:
        return ()
    if not isinstance(decoded, list):
        return None
    normalized: list[tuple[str, str]] = []
    for item in decoded:
        if (
            not isinstance(item, list)
            or len(item) != 2
            or not all(isinstance(value, str) for value in item)
        ):
            return None
        normalized.append((item[0].strip().lower(), item[1].strip().lower()))
    return tuple(normalized)
