"""生产宿主资产安装器的契约常量、资产规格与底层文件原语。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

SOURCE_ROOT = Path("/opt/sms-platform")
ETC_ROOT = Path("/etc/sms-platform")
SYSTEMD_ROOT = Path("/etc/systemd/system")
LOCAL_SBIN_ROOT = Path("/usr/local/sbin")
DOCKER_ROOT = Path("/var/lib/docker")
STATE_PATH = ETC_ROOT / "production-host-assets.json"
INTENT_NAME = "production-host-assets.intent.json"
UPGRADE_INTENT_NAME = "production-host-assets.upgrade.intent.json"
LOCK_NAME = ".host-assets.lock"
INTENT_SCHEMA_VERSION = 1
GIT_BINARY = "/usr/bin/git"
PYTHON_BINARY = "/usr/bin/python3"
SYSTEMCTL_BINARY = "/usr/bin/systemctl"
FINDMNT_BINARY = "/usr/bin/findmnt"
COMMAND_TIMEOUT_SECONDS = 30
MAX_COMMAND_OUTPUT_BYTES = 2 * 1024 * 1024
COMMAND_OUTPUT_LIMIT_RETURN_CODE = 125
MAX_ASSET_BYTES = 2 * 1024 * 1024
MAX_INLINE_PREFLIGHT_BYTES = 128 * 1024
MAX_STATE_BYTES = 128 * 1024
MAX_INTENT_BYTES = 128 * 1024
MAX_UID = 2**32 - 2
STATE_SCHEMA_VERSION = 1
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
DECIMAL_UID_RE = re.compile(r"(?:0|[1-9][0-9]*)")
AssetKind = Literal["regular", "symlink"]


class HostAssetInstallError(RuntimeError):
    """生产宿主资产未满足失败关闭安装合同。"""


def _validated_git_sudo_uid(
    *,
    source_owner_uid: int,
    effective_uid: int,
    raw_sudo_uid: str | None,
) -> str | None:
    """仅为 root 读取匹配 sudo 操作者所有权的 checkout 保留 SUDO_UID。"""

    if source_owner_uid == effective_uid:
        return None
    if effective_uid != 0 or raw_sudo_uid is None:
        raise HostAssetInstallError("source checkout ownership is not trusted")
    if DECIMAL_UID_RE.fullmatch(raw_sudo_uid) is None:
        raise HostAssetInstallError("source checkout ownership is not trusted")
    parsed_uid = int(raw_sudo_uid, 10)
    if parsed_uid > MAX_UID or parsed_uid != source_owner_uid:
        raise HostAssetInstallError("source checkout ownership is not trusted")
    return str(parsed_uid)


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Bounded result from one read-only host command."""

    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""


class CommandRunner(Protocol):
    def run(
        self,
        argv: Sequence[str],
        *,
        git_sudo_uid: str | None = None,
    ) -> CommandResult: ...


def _is_fixed_read_only_git_command(argv: Sequence[str]) -> bool:
    if (
        len(argv) < 8
        or argv[0] != GIT_BINARY
        or argv[1] != "-C"
        or not Path(argv[2]).is_absolute()
        or tuple(argv[3:7])
        != (
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.untrackedCache=false",
        )
    ):
        return False
    arguments = tuple(argv[7:])
    return (
        arguments == ("rev-parse", "--verify", "HEAD^{commit}")
        or (
            len(arguments) == 3
            and arguments[:2] == ("cat-file", "-t")
            and COMMIT_RE.fullmatch(arguments[2]) is not None
        )
        or arguments == ("status", "--porcelain=v1", "--untracked-files=all")
        or (
            len(arguments) == 5
            and arguments[0:2] == ("ls-tree", "-z")
            and COMMIT_RE.fullmatch(arguments[2]) is not None
            and arguments[3] == "--"
        )
        or (
            len(arguments) == 3
            and arguments[:2] == ("cat-file", "blob")
            and COMMIT_RE.fullmatch(arguments[2].split(":", 1)[0]) is not None
            and ":" in arguments[2]
        )
    )


class SubprocessRunner:
    """Run fixed, non-shell commands with a minimal environment."""

    def run(
        self,
        argv: Sequence[str],
        *,
        git_sudo_uid: str | None = None,
    ) -> CommandResult:
        environment = {
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_OPTIONAL_LOCKS": "0",
            "LC_ALL": "C",
            "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
            "PYTHONNOUSERSITE": "1",
        }
        if git_sudo_uid is not None:
            if DECIMAL_UID_RE.fullmatch(
                git_sudo_uid
            ) is None or not _is_fixed_read_only_git_command(argv):
                return CommandResult(returncode=126)
            environment["SUDO_UID"] = git_sudo_uid
        try:
            completed = subprocess.run(
                list(argv),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
                shell=False,
                timeout=COMMAND_TIMEOUT_SECONDS,
                env=environment,
            )
        except FileNotFoundError:
            return CommandResult(returncode=127)
        except subprocess.TimeoutExpired:
            return CommandResult(returncode=124)
        except OSError:
            return CommandResult(returncode=126)
        if (
            len(completed.stdout) > MAX_COMMAND_OUTPUT_BYTES
            or len(completed.stderr) > MAX_COMMAND_OUTPUT_BYTES
            or len(completed.stdout) + len(completed.stderr) > MAX_COMMAND_OUTPUT_BYTES
        ):
            return CommandResult(returncode=COMMAND_OUTPUT_LIMIT_RETURN_CODE)
        return CommandResult(
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )


@dataclass(frozen=True, slots=True)
class AssetSpec:
    """One source-bound host asset and its fixed destination contract."""

    name: str
    source_relative: Path
    destination: Path
    mode: int
    git_mode: str
    kind: AssetKind = "regular"
    symlink_target: Path | None = None

    def __post_init__(self) -> None:
        if self.kind == "symlink" and self.symlink_target is None:
            raise ValueError("symlink asset requires a fixed target")
        if self.kind == "regular" and self.symlink_target is not None:
            raise ValueError("regular asset cannot have a symlink target")


@dataclass(frozen=True, slots=True)
class AssetSnapshot:
    """Bytes proven to match one path in the expected commit."""

    spec: AssetSpec
    payload: bytes
    sha256: str


@dataclass(frozen=True, slots=True)
class InstalledState:
    """A structurally valid state manifest, before destination verification."""

    commit: str
    assets_by_name: Mapping[str, Mapping[str, object]]


def build_asset_specs(
    *,
    source_root: Path,
    etc_root: Path,
    systemd_root: Path,
    local_sbin_root: Path,
) -> tuple[AssetSpec, ...]:
    """Return the exact 16 regular files and one fixed wrapper symlink."""

    regular = (
        (
            "compose-env",
            "deploy/systemd/compose.env.example",
            etc_root / "compose.env",
            0o600,
            "100644",
        ),
        (
            "storage-preflight",
            "deploy/scripts/storage_preflight.py",
            local_sbin_root / "sms-storage-preflight",
            0o755,
            "100755",
        ),
        (
            "storage-unit",
            "deploy/systemd/sms-storage-preflight.service",
            systemd_root / "sms-storage-preflight.service",
            0o644,
            "100644",
        ),
        (
            "docker-storage-dropin",
            "deploy/systemd/docker.service.d/10-sms-platform-storage.conf",
            systemd_root / "docker.service.d/10-sms-platform-storage.conf",
            0o644,
            "100644",
        ),
        (
            "platform-storage-dropin",
            "deploy/systemd/sms-platform.service.d/10-storage-preflight.conf",
            systemd_root / "sms-platform.service.d/10-storage-preflight.conf",
            0o644,
            "100644",
        ),
        (
            "platform-unit",
            "deploy/systemd/sms-platform.service",
            systemd_root / "sms-platform.service",
            0o644,
            "100644",
        ),
        (
            "lifecycle-config",
            "deploy/lifecycle.server.example.json",
            etc_root / "lifecycle.json",
            0o600,
            "100644",
        ),
        (
            "lifecycle-env",
            "deploy/systemd/lifecycle.env.example",
            etc_root / "lifecycle.env",
            0o600,
            "100644",
        ),
        (
            "partition-service",
            "deploy/systemd/sms-partition-maintenance.service",
            systemd_root / "sms-partition-maintenance.service",
            0o644,
            "100644",
        ),
        (
            "partition-timer",
            "deploy/systemd/sms-partition-maintenance.timer",
            systemd_root / "sms-partition-maintenance.timer",
            0o644,
            "100644",
        ),
        (
            "backup-service",
            "deploy/systemd/sms-backup.service",
            systemd_root / "sms-backup.service",
            0o644,
            "100644",
        ),
        (
            "backup-timer",
            "deploy/systemd/sms-backup.timer",
            systemd_root / "sms-backup.timer",
            0o644,
            "100644",
        ),
        (
            "restore-drill-service",
            "deploy/systemd/sms-restore-drill.service",
            systemd_root / "sms-restore-drill.service",
            0o644,
            "100644",
        ),
        (
            "restore-drill-timer",
            "deploy/systemd/sms-restore-drill.timer",
            systemd_root / "sms-restore-drill.timer",
            0o644,
            "100644",
        ),
        (
            "lifecycle-status-service",
            "deploy/systemd/sms-lifecycle-status.service",
            systemd_root / "sms-lifecycle-status.service",
            0o644,
            "100644",
        ),
        (
            "lifecycle-status-timer",
            "deploy/systemd/sms-lifecycle-status.timer",
            systemd_root / "sms-lifecycle-status.timer",
            0o644,
            "100644",
        ),
    )
    specs = tuple(
        AssetSpec(
            name=name,
            source_relative=Path(source),
            destination=destination,
            mode=mode,
            git_mode=git_mode,
        )
        for name, source, destination, mode, git_mode in regular
    )
    wrapper = AssetSpec(
        name="compose-wrapper",
        source_relative=Path("deploy/sms-compose"),
        destination=local_sbin_root / "sms-compose",
        mode=0o755,
        git_mode="100755",
        kind="symlink",
        symlink_target=source_root / "deploy/sms-compose",
    )
    return (*specs, wrapper)


def _read_regular_no_follow(
    path: Path, maximum_bytes: int
) -> tuple[bytes, os.stat_result]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise HostAssetInstallError("required regular file is unavailable") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise HostAssetInstallError("required regular file is unsafe")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            payload = stream.read(maximum_bytes + 1)
        if len(payload) > maximum_bytes:
            raise HostAssetInstallError("required regular file exceeds its size limit")
        return payload, metadata
    finally:
        os.close(descriptor)


def _lexists(path: Path) -> bool:
    return os.path.lexists(path)


def _validate_existing_directory(
    path: Path,
    *,
    expected_uid: int,
    expected_gid: int,
    exact_mode: int | None = None,
) -> None:
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise HostAssetInstallError("required host directory is unavailable") from exc
    mode = stat.S_IMODE(metadata.st_mode)
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != expected_uid
        or metadata.st_gid != expected_gid
        or mode & 0o022
        or (exact_mode is not None and mode != exact_mode)
    ):
        raise HostAssetInstallError("required host directory is unsafe")


def _validate_empty_docker_root(
    path: Path,
    *,
    filesystem: str,
    expected_uid: int,
    expected_gid: int,
    exact_mode: int,
) -> None:
    """固定 Docker 挂载根只允许空目录或 ext4 固有的安全 lost+found。"""

    _assert_existing_path_chain_no_symlinks(path)
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
    except OSError as exc:
        raise HostAssetInstallError("Docker root is unavailable") from exc
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != expected_uid
            or metadata.st_gid != expected_gid
            or stat.S_IMODE(metadata.st_mode) != exact_mode
        ):
            raise HostAssetInstallError("Docker root is unsafe")
        observed_lost_found = False
        with os.scandir(descriptor) as entries:
            for entry in entries:
                if (
                    filesystem != "ext4"
                    or observed_lost_found
                    or entry.name != "lost+found"
                ):
                    raise HostAssetInstallError("Docker root is not empty")
                entry_metadata = entry.stat(follow_symlinks=False)
                if (
                    not stat.S_ISDIR(entry_metadata.st_mode)
                    or stat.S_ISLNK(entry_metadata.st_mode)
                    or entry_metadata.st_uid != expected_uid
                    or entry_metadata.st_gid != expected_gid
                    or stat.S_IMODE(entry_metadata.st_mode) != 0o700
                    or entry_metadata.st_dev != metadata.st_dev
                ):
                    raise HostAssetInstallError("Docker root lost+found is unsafe")
                lost_found_descriptor: int | None = None
                try:
                    lost_found_descriptor = os.open(
                        entry.name,
                        os.O_RDONLY
                        | getattr(os, "O_DIRECTORY", 0)
                        | getattr(os, "O_NOFOLLOW", 0),
                        dir_fd=descriptor,
                    )
                    with os.scandir(lost_found_descriptor) as recovered_entries:
                        if next(recovered_entries, None) is not None:
                            raise HostAssetInstallError(
                                "Docker root lost+found is not empty"
                            )
                except OSError as exc:
                    raise HostAssetInstallError(
                        "Docker root lost+found could not be inspected"
                    ) from exc
                finally:
                    if lost_found_descriptor is not None:
                        os.close(lost_found_descriptor)
                observed_lost_found = True
    except OSError as exc:
        raise HostAssetInstallError("Docker root could not be inspected") from exc
    finally:
        os.close(descriptor)


def _assert_existing_path_chain_no_symlinks(path: Path) -> None:
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            metadata = current.lstat()
        except OSError as exc:
            raise HostAssetInstallError("host path chain is unavailable") from exc
        if stat.S_ISLNK(metadata.st_mode):
            raise HostAssetInstallError("host path chain contains a symlink")


def _create_fixed_directory(
    path: Path,
    *,
    mode: int,
    expected_uid: int,
    expected_gid: int,
) -> None:
    if _lexists(path):
        _validate_existing_directory(
            path,
            expected_uid=expected_uid,
            expected_gid=expected_gid,
            exact_mode=mode,
        )
        return
    _assert_existing_path_chain_no_symlinks(path.parent)
    try:
        os.mkdir(path, mode)
        os.chown(path, expected_uid, expected_gid, follow_symlinks=False)
        os.chmod(path, mode, follow_symlinks=False)
    except OSError as exc:
        raise HostAssetInstallError(
            "fixed host directory could not be created"
        ) from exc
    _validate_existing_directory(
        path,
        expected_uid=expected_uid,
        expected_gid=expected_gid,
        exact_mode=mode,
    )


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(
        path,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _stage_regular(
    destination: Path,
    payload: bytes,
    *,
    mode: int,
    expected_uid: int,
    expected_gid: int,
) -> Path:
    temporary = destination.parent / f".{destination.name}.{uuid.uuid4().hex}.tmp"
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        mode,
    )
    try:
        os.fchmod(descriptor, mode)
        os.fchown(descriptor, expected_uid, expected_gid)
        with os.fdopen(descriptor, "wb", closefd=False) as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        os.close(descriptor)
        temporary.unlink(missing_ok=True)
        raise
    os.close(descriptor)
    return temporary


def _commit_regular_no_replace(temporary: Path, destination: Path) -> None:
    """Publish a staged file without following or overwriting the destination."""

    try:
        os.link(
            temporary,
            destination,
            src_dir_fd=None,
            dst_dir_fd=None,
            follow_symlinks=False,
        )
        temporary.unlink()
        _fsync_directory(destination.parent)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise HostAssetInstallError(
            "host asset destination already exists or is unsafe"
        ) from exc


def _commit_regular_replace(temporary: Path, destination: Path) -> None:
    """Replace an installer-owned control file after a durable stage."""

    try:
        os.replace(temporary, destination)
        _fsync_directory(destination.parent)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise HostAssetInstallError(
            "installer control file could not be persisted"
        ) from exc


def _commit_symlink_no_replace(
    spec: AssetSpec, *, expected_uid: int, expected_gid: int
) -> None:
    assert spec.symlink_target is not None
    try:
        os.symlink(spec.symlink_target, spec.destination)
        os.chown(
            spec.destination,
            expected_uid,
            expected_gid,
            follow_symlinks=False,
        )
        _fsync_directory(spec.destination.parent)
    except OSError as exc:
        raise HostAssetInstallError(
            "host asset symlink could not be installed"
        ) from exc


def _validate_wrapper_target(spec: AssetSpec, expected_sha256: str) -> None:
    if spec.kind != "symlink" or spec.symlink_target is None:
        raise HostAssetInstallError("wrapper contract is invalid")
    _assert_existing_path_chain_no_symlinks(spec.symlink_target.parent)
    payload, metadata = _read_regular_no_follow(spec.symlink_target, MAX_ASSET_BYTES)
    if (
        stat.S_IMODE(metadata.st_mode) != spec.mode
        or hashlib.sha256(payload).hexdigest() != expected_sha256
    ):
        raise HostAssetInstallError("wrapper target has drifted")


def _validate_installed_wrapper(
    spec: AssetSpec,
    expected_sha256: str,
    *,
    expected_uid: int,
    expected_gid: int,
) -> None:
    try:
        metadata = spec.destination.lstat()
    except OSError as exc:
        raise HostAssetInstallError("installed wrapper is unavailable") from exc
    if (
        not stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != expected_uid
        or metadata.st_gid != expected_gid
        or os.readlink(spec.destination) != str(spec.symlink_target)
    ):
        raise HostAssetInstallError("installed wrapper has drifted")
    _validate_wrapper_target(spec, expected_sha256)


def _state_payload(expected_commit: str, snapshots: Sequence[AssetSnapshot]) -> bytes:
    assets: list[dict[str, object]] = []
    for snapshot in snapshots:
        item: dict[str, object] = {
            "destination": str(snapshot.spec.destination),
            "kind": snapshot.spec.kind,
            "mode": f"{snapshot.spec.mode:04o}",
            "name": snapshot.spec.name,
            "sha256": snapshot.sha256,
        }
        if snapshot.spec.symlink_target is not None:
            item["target"] = str(snapshot.spec.symlink_target)
        assets.append(item)
    return (
        json.dumps(
            {
                "assets": assets,
                "schema_version": STATE_SCHEMA_VERSION,
                "source_commit": expected_commit,
            },
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        )
        + "\n"
    ).encode("ascii")
