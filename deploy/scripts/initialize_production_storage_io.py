"""安全 FD 操作、目录权限链校验、原子文件发布、TTY 确认与 fstab 原语。"""

from __future__ import annotations

import errno
import os
import stat
import uuid
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import cast

from initialize_production_storage_contracts import (
    AT_FDCWD,
    RENAME_NOREPLACE,
    CommandResult,
    DataRole,
    LivePlan,
    RoleSpec,
    StorageInitializationError,
    StorageManifest,
    _canonical_json,
    _ips,
)


class SubprocessRunner:
    """Run fixed absolute argv without inheriting operator-controlled settings."""

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_seconds: int,
        pass_fds: Sequence[int] = (),
    ) -> CommandResult:
        if not argv or not Path(argv[0]).is_absolute():
            return CommandResult(126)
        inherited_fds = tuple(pass_fds)
        if (
            any(not isinstance(descriptor, int) or descriptor < 0 for descriptor in inherited_fds)
            or len(set(inherited_fds)) != len(inherited_fds)
        ):
            return CommandResult(126)
        ips = _ips()
        subprocess_mod = ips.subprocess
        max_output_bytes: int = ips.MAX_COMMAND_OUTPUT_BYTES
        try:
            completed = subprocess_mod.run(
                list(argv),
                stdin=subprocess_mod.DEVNULL,
                capture_output=True,
                check=False,
                shell=False,
                timeout=timeout_seconds,
                pass_fds=inherited_fds,
                env={
                    "LANG": "C",
                    "LC_ALL": "C",
                    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                    "PYTHONNOUSERSITE": "1",
                },
            )
        except FileNotFoundError:
            return CommandResult(127)
        except subprocess_mod.TimeoutExpired:
            return CommandResult(124)
        except OSError:
            return CommandResult(126)
        stdout: bytes = completed.stdout
        stderr: bytes = completed.stderr
        if (
            len(stdout) > max_output_bytes
            or len(stderr) > max_output_bytes
            or len(stdout) + len(stderr) > max_output_bytes
        ):
            return CommandResult(125)
        return CommandResult(int(completed.returncode), stdout, stderr)


class TtyConfirmationReader:
    """Require confirmations from the controlling TTY, never argv or stdin."""

    def confirm(self, plan: LivePlan) -> None:
        ips = _ips()
        os_mod = ips.os
        data_roles: tuple[DataRole, ...] = ips.DATA_ROLES
        try:
            descriptor = os_mod.open(
                "/dev/tty",
                os_mod.O_RDWR
                | getattr(os_mod, "O_CLOEXEC", 0)
                | getattr(os_mod, "O_NOCTTY", 0),
            )
        except OSError as exc:
            raise StorageInitializationError("controlling_tty_required") from exc
        try:
            if not os_mod.isatty(descriptor):
                raise StorageInitializationError("controlling_tty_required")
            with (
                os_mod.fdopen(os_mod.dup(descriptor), "r", encoding="utf-8") as tty_input,
                os_mod.fdopen(os_mod.dup(descriptor), "w", encoding="utf-8") as tty_output,
            ):
                for role in data_roles:
                    observation = plan.observations[role]
                    tty_output.write(
                        f"确认 {role} 数据盘，输入完整序列号 {observation.serial}: "
                    )
                    tty_output.flush()
                    if tty_input.readline(512).rstrip("\r\n") != observation.serial:
                        raise StorageInitializationError("interactive_confirmation_failed")
                tty_output.write(f"最终确认，输入 {plan.confirmation_token}: ")
                tty_output.flush()
                if tty_input.readline(512).rstrip("\r\n") != plan.confirmation_token:
                    raise StorageInitializationError("interactive_confirmation_failed")
        finally:
            os_mod.close(descriptor)


def _read_regular_secure(
    path: Path,
    *,
    maximum_bytes: int,
    expected_uid: int,
    modes: frozenset[int],
) -> tuple[bytes, os.stat_result]:
    os_mod = _ips().os
    flags = (
        os_mod.O_RDONLY
        | getattr(os_mod, "O_CLOEXEC", 0)
        | getattr(os_mod, "O_NOFOLLOW", 0)
    )
    try:
        descriptor = os_mod.open(path, flags)
    except OSError as exc:
        raise StorageInitializationError("secure_file_unavailable") from exc
    try:
        metadata = cast(os.stat_result, os_mod.fstat(descriptor))
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or metadata.st_uid != expected_uid
            or metadata.st_gid != 0
            or stat.S_IMODE(metadata.st_mode) not in modes
        ):
            raise StorageInitializationError("secure_file_unsafe")
        chunks: list[bytes] = []
        remaining = maximum_bytes + 1
        while remaining:
            chunk = cast(bytes, os_mod.read(descriptor, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        payload = b"".join(chunks)
        if len(payload) > maximum_bytes:
            raise StorageInitializationError("secure_file_too_large")
        return payload, metadata
    finally:
        os_mod.close(descriptor)


def _fsync_existing_regular_secure(
    path: Path,
    *,
    expected_payload: bytes,
    maximum_bytes: int,
    expected_uid: int,
    modes: frozenset[int],
    mismatch_code: str,
) -> None:
    """Revalidate and durably sync one already-published control file.

    This closes the recovery case where a previous process made a link or rename
    visible but died before the containing directory was durably committed.
    """

    ips = _ips()
    os_mod = ips.os
    flags = (
        os_mod.O_RDONLY
        | getattr(os_mod, "O_CLOEXEC", 0)
        | getattr(os_mod, "O_NOFOLLOW", 0)
    )
    try:
        descriptor = os_mod.open(path, flags)
    except OSError as exc:
        raise StorageInitializationError("secure_file_unavailable") from exc
    try:
        metadata = cast(os.stat_result, os_mod.fstat(descriptor))
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or metadata.st_uid != expected_uid
            or metadata.st_gid != 0
            or stat.S_IMODE(metadata.st_mode) not in modes
        ):
            raise StorageInitializationError("secure_file_unsafe")
        chunks: list[bytes] = []
        remaining = maximum_bytes + 1
        while remaining:
            chunk = cast(bytes, os_mod.read(descriptor, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        payload = b"".join(chunks)
        if len(payload) > maximum_bytes:
            raise StorageInitializationError("secure_file_too_large")
        if payload != expected_payload:
            raise StorageInitializationError(mismatch_code)
        os_mod.fsync(descriptor)
        linked = path.lstat()
        if (linked.st_dev, linked.st_ino) != (metadata.st_dev, metadata.st_ino):
            raise StorageInitializationError(mismatch_code)
    except OSError as exc:
        raise StorageInitializationError("secure_file_sync_failed") from exc
    finally:
        os_mod.close(descriptor)
    try:
        ips._fsync_directory(path.parent)
        linked = path.lstat()
    except OSError as exc:
        raise StorageInitializationError("secure_file_sync_failed") from exc
    if (linked.st_dev, linked.st_ino) != (metadata.st_dev, metadata.st_ino):
        raise StorageInitializationError(mismatch_code)


def _fsync_directory(path: Path) -> None:
    os_mod = _ips().os
    descriptor = os_mod.open(
        path,
        os_mod.O_RDONLY
        | getattr(os_mod, "O_DIRECTORY", 0)
        | getattr(os_mod, "O_NOFOLLOW", 0),
    )
    try:
        os_mod.fsync(descriptor)
    finally:
        os_mod.close(descriptor)


def _atomic_write(
    path: Path,
    payload: bytes,
    *,
    mode: int,
    uid: int,
    gid: int,
) -> None:
    ips = _ips()
    os_mod = ips.os
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    descriptor = os_mod.open(
        temporary,
        os_mod.O_WRONLY
        | os_mod.O_CREAT
        | os_mod.O_EXCL
        | getattr(os_mod, "O_CLOEXEC", 0)
        | getattr(os_mod, "O_NOFOLLOW", 0),
        mode,
    )
    try:
        os_mod.fchmod(descriptor, mode)
        os_mod.fchown(descriptor, uid, gid)
        offset = 0
        while offset < len(payload):
            offset += int(os_mod.write(descriptor, payload[offset:]))
        os_mod.fsync(descriptor)
    except BaseException:
        os_mod.close(descriptor)
        temporary.unlink(missing_ok=True)
        raise
    os_mod.close(descriptor)
    try:
        os_mod.replace(temporary, path)
        ips._fsync_directory(path.parent)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _atomic_create(
    path: Path,
    payload: bytes,
    *,
    mode: int,
    uid: int,
    gid: int,
) -> None:
    """Durably publish a new regular file without replacing any existing path."""

    ips = _ips()
    os_mod = ips.os
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    descriptor = os_mod.open(
        temporary,
        os_mod.O_WRONLY
        | os_mod.O_CREAT
        | os_mod.O_EXCL
        | getattr(os_mod, "O_CLOEXEC", 0)
        | getattr(os_mod, "O_NOFOLLOW", 0),
        mode,
    )
    try:
        os_mod.fchmod(descriptor, mode)
        os_mod.fchown(descriptor, uid, gid)
        offset = 0
        while offset < len(payload):
            offset += int(os_mod.write(descriptor, payload[offset:]))
        os_mod.fsync(descriptor)
        os_mod.close(descriptor)
        ips._rename_noreplace(temporary, path)
        ips._fsync_directory(path.parent)
    except FileExistsError as exc:
        with suppress(OSError):
            os_mod.close(descriptor)
        temporary.unlink(missing_ok=True)
        raise StorageInitializationError("atomic_target_exists") from exc
    except OSError as exc:
        with suppress(OSError):
            os_mod.close(descriptor)
        temporary.unlink(missing_ok=True)
        raise StorageInitializationError("atomic_publish_failed") from exc
    except BaseException:
        with suppress(OSError):
            os_mod.close(descriptor)
        temporary.unlink(missing_ok=True)
        raise


def _renameat2() -> object:
    """Return libc renameat2 or fail before any destructive storage action."""

    ctypes_mod = _ips().ctypes
    try:
        function = ctypes_mod.CDLL(None, use_errno=True).renameat2
    except (AttributeError, OSError) as exc:
        raise StorageInitializationError("rename_noreplace_unavailable") from exc
    function.argtypes = (
        ctypes_mod.c_int,
        ctypes_mod.c_char_p,
        ctypes_mod.c_int,
        ctypes_mod.c_char_p,
        ctypes_mod.c_uint,
    )
    function.restype = ctypes_mod.c_int
    return cast(object, function)


def _rename_noreplace(source: Path, target: Path) -> None:
    """Atomically publish exactly one name without replacing an existing file."""

    ips = _ips()
    os_mod = ips.os
    ctypes_mod = ips.ctypes
    function = ips._renameat2()
    result = int(
        function(
            AT_FDCWD,
            os_mod.fsencode(source),
            AT_FDCWD,
            os_mod.fsencode(target),
            RENAME_NOREPLACE,
        )
    )
    if result == 0:
        return
    error_number = int(ctypes_mod.get_errno())
    if error_number == errno.EEXIST:
        raise FileExistsError(error_number, os_mod.strerror(error_number), target)
    raise OSError(error_number, os_mod.strerror(error_number), target)


def _control_payload(value: Mapping[str, object]) -> bytes:
    max_bytes: int = _ips().MAX_CONTROL_FILE_BYTES
    payload = _canonical_json(value) + b"\n"
    if len(payload) > max_bytes:
        raise StorageInitializationError("control_file_too_large")
    return payload


def _create_fixed_directory(path: Path, *, uid: int, gid: int, mode: int) -> None:
    ips = _ips()
    os_mod = ips.os
    if os_mod.path.lexists(path):
        metadata = path.lstat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or stat.S_ISLNK(metadata.st_mode)
            or metadata.st_uid != uid
            or metadata.st_gid != gid
            or stat.S_IMODE(metadata.st_mode) != mode
        ):
            raise StorageInitializationError("directory_contract_mismatch")
        try:
            ips._fsync_directory(path)
            ips._fsync_directory(path.parent)
            current = path.lstat()
        except OSError as exc:
            raise StorageInitializationError("directory_sync_failed") from exc
        if (
            (current.st_dev, current.st_ino) != (metadata.st_dev, metadata.st_ino)
            or current.st_uid != uid
            or current.st_gid != gid
            or stat.S_IMODE(current.st_mode) != mode
        ):
            raise StorageInitializationError("directory_contract_mismatch")
        return
    parent = path.parent
    if not parent.is_dir() or parent.is_symlink():
        raise StorageInitializationError("directory_parent_unsafe")
    try:
        previous_umask = os_mod.umask(0)
        try:
            os_mod.mkdir(path, mode)
        finally:
            os_mod.umask(previous_umask)
        os_mod.chown(path, uid, gid, follow_symlinks=False)
        os_mod.chmod(path, mode, follow_symlinks=False)
        ips._fsync_directory(path)
        ips._fsync_directory(parent)
    except OSError as exc:
        raise StorageInitializationError("directory_creation_failed") from exc
    ips._create_fixed_directory(path, uid=uid, gid=gid, mode=mode)


def _assert_path_chain(path: Path, *, allow_missing: bool) -> bool:
    os_mod = _ips().os
    current = Path(path.anchor)
    missing = False
    for part in path.parts[1:]:
        current /= part
        if missing or not os_mod.path.lexists(current):
            if not allow_missing:
                raise StorageInitializationError("path_unavailable")
            missing = True
            continue
        metadata = current.lstat()
        if stat.S_ISLNK(metadata.st_mode):
            raise StorageInitializationError("path_chain_symlink")
        if not stat.S_ISDIR(metadata.st_mode):
            raise StorageInitializationError("path_chain_not_directory")
        if metadata.st_uid != 0 or metadata.st_gid != 0 or metadata.st_mode & 0o022:
            raise StorageInitializationError("path_chain_permissions_unsafe")
    return not missing


def _directory_identity_without_symlinks(path: Path) -> tuple[int, int]:
    """Resolve an existing absolute directory without accepting symlink aliases."""

    if not path.is_absolute() or path.as_posix().startswith("//"):
        raise StorageInitializationError("fstab_target_not_canonical")
    current = Path(path.anchor)
    try:
        metadata = current.lstat()
        if stat.S_ISLNK(metadata.st_mode):
            raise StorageInitializationError("fstab_target_symlink")
        if not stat.S_ISDIR(metadata.st_mode):
            raise StorageInitializationError("fstab_target_not_directory")
        if metadata.st_uid != 0 or metadata.st_gid != 0:
            raise StorageInitializationError("fstab_target_permissions_unsafe")
        if len(path.parts) > 1 and metadata.st_mode & 0o022:
            raise StorageInitializationError("fstab_target_permissions_unsafe")
        for index, part in enumerate(path.parts[1:], start=1):
            current /= part
            metadata = current.lstat()
            if stat.S_ISLNK(metadata.st_mode):
                raise StorageInitializationError("fstab_target_symlink")
            if not stat.S_ISDIR(metadata.st_mode):
                raise StorageInitializationError("fstab_target_not_directory")
            if metadata.st_uid != 0 or metadata.st_gid != 0:
                raise StorageInitializationError("fstab_target_permissions_unsafe")
            if index < len(path.parts) - 1 and metadata.st_mode & 0o022:
                raise StorageInitializationError("fstab_target_permissions_unsafe")
    except FileNotFoundError as exc:
        raise StorageInitializationError("fstab_target_unavailable") from exc
    except OSError as exc:
        raise StorageInitializationError("fstab_target_inspection_failed") from exc
    return metadata.st_dev, metadata.st_ino


def _is_exact_swap_fstab_fields(fields: Sequence[str]) -> bool:
    swap_file_path: Path = _ips().SWAP_FILE_PATH
    return list(fields) == [str(swap_file_path), "none", "swap", "sw", "0", "0"]


def _is_root_lvm_fstab_source(source: str) -> bool:
    dm_re = _ips().DM_LVM_BY_ID_BASENAME_RE
    path = Path(source)
    return (
        path.parent == Path("/dev/disk/by-id")
        and dm_re.fullmatch(path.name) is not None
    )


def _assert_fstab_target_paths_safe(payload: bytes) -> None:
    """Reject non-existent, symlinked, or filesystem-identity-aliased targets."""

    ips = _ips()
    os_mod = ips.os
    data_specs: tuple[RoleSpec, ...] = ips.DATA_SPECS
    try:
        text = payload.decode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise StorageInitializationError("fstab_encoding_invalid") from exc
    identities: dict[tuple[int, int], str] = {}
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        fields = stripped.split()
        if len(fields) != 6:
            raise StorageInitializationError("fstab_malformed")
        if fields[2] == "swap" or fields[1] == "none":
            if not ips._is_exact_swap_fstab_fields(fields):
                raise StorageInitializationError("fstab_swap_contract_invalid")
            continue
        target = fields[1]
        target_path = Path(target)
        if (
            not target.startswith("/")
            or target.startswith("//")
            or ".." in target_path.parts
            or target_path.as_posix() != target
        ):
            raise StorageInitializationError("fstab_target_not_canonical")
        identity = cast(
            tuple[int, int], ips._directory_identity_without_symlinks(target_path)
        )
        previous = identities.get(identity)
        if previous is not None and previous != target:
            raise StorageInitializationError("fstab_target_alias")
        identities[identity] = target

    # Before the managed block exists, also prove that no existing fstab target
    # is a bind-mounted alias of a fixed future target.
    for spec in data_specs:
        target = str(spec.mount_path)
        if not os_mod.path.lexists(spec.mount_path):
            continue
        identity = cast(
            tuple[int, int], ips._directory_identity_without_symlinks(spec.mount_path)
        )
        previous = identities.get(identity)
        if previous is not None and previous != target:
            raise StorageInitializationError("fstab_target_alias")
        identities[identity] = target


def _assert_same_directory_object(left: Path, right: Path, *, code: str) -> None:
    """Require two paths to name the same live directory inode and device."""

    try:
        left_status = left.stat()
        right_status = right.stat()
    except OSError as exc:
        raise StorageInitializationError(code) from exc
    if (
        not stat.S_ISDIR(left_status.st_mode)
        or not stat.S_ISDIR(right_status.st_mode)
        or (left_status.st_dev, left_status.st_ino)
        != (right_status.st_dev, right_status.st_ino)
    ):
        raise StorageInitializationError(code)


def _directory_is_empty(path: Path) -> bool:
    os_mod = _ips().os
    descriptor = os_mod.open(
        path,
        os_mod.O_RDONLY
        | getattr(os_mod, "O_DIRECTORY", 0)
        | getattr(os_mod, "O_NOFOLLOW", 0),
    )
    try:
        with os_mod.scandir(descriptor) as entries:
            return next(entries, None) is None
    finally:
        os_mod.close(descriptor)


def render_fstab(original: bytes, manifest: StorageManifest, plan_sha256: str) -> bytes:
    """Append one exact managed block without changing any existing byte."""

    ips = _ips()
    data_specs: tuple[RoleSpec, ...] = ips.DATA_SPECS
    try:
        text = original.decode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise StorageInitializationError("fstab_encoding_invalid") from exc
    if "\x00" in text:
        raise StorageInitializationError("fstab_encoding_invalid")
    begin_prefix = "# BEGIN sms-platform production storage"
    end_marker = "# END sms-platform production storage"
    if begin_prefix in text or end_marker in text:
        raise StorageInitializationError("fstab_managed_block_exists")
    existing_targets: set[str] = set()
    existing_sources: set[str] = set()
    root_entries = 0
    forbidden_internal: Path = ips.DOCKER_VOLUME_ROOT
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        fields = stripped.split()
        if len(fields) != 6:
            raise StorageInitializationError("fstab_malformed")
        source, target, fs_type, options, dump, pass_number = fields
        if fs_type == "swap" or target == "none":
            if not ips._is_exact_swap_fstab_fields(fields):
                raise StorageInitializationError("fstab_swap_contract_invalid")
            if source.casefold() in existing_sources or target in existing_targets:
                raise StorageInitializationError("fstab_swap_contract_invalid")
            existing_sources.add(source.casefold())
            existing_targets.add(target)
            continue
        target_path = Path(target)
        source_path = Path(source) if source.startswith("/") else None
        if (
            not target.startswith("/")
            or target.startswith("//")
            or ".." in target_path.parts
            or target_path.as_posix() != target
        ):
            raise StorageInitializationError("fstab_target_not_canonical")
        if source_path is not None and (
            source.startswith("//")
            or ".." in source_path.parts
            or source_path.as_posix() != source
        ):
            raise StorageInitializationError("fstab_source_not_canonical")
        if (
            target_path == forbidden_internal
            or forbidden_internal in target_path.parents
            or (
                source_path is not None
                and (
                    source_path == forbidden_internal
                    or forbidden_internal in source_path.parents
                )
            )
        ):
            raise StorageInitializationError("fstab_docker_internal_path")
        if target in existing_targets:
            raise StorageInitializationError("fstab_target_reused")
        if source.casefold() in existing_sources:
            raise StorageInitializationError("fstab_source_reused")
        existing_targets.add(target)
        existing_sources.add(source.casefold())
        if target == "/":
            root_entries += 1
            if (
                not ips._is_root_lvm_fstab_source(source)
                or fs_type != "ext4"
                or set(options.split(",")) != {"defaults"}
                or dump != "0"
                or pass_number != "1"
            ):
                raise StorageInitializationError("fstab_root_contract_invalid")
    if root_entries != 1:
        raise StorageInitializationError("fstab_root_contract_invalid")
    lines = [f"{begin_prefix} {plan_sha256[:16]}"]
    for spec in data_specs:
        device = manifest.devices[spec.role]
        assert device.filesystem_uuid is not None
        if str(spec.mount_path) in existing_targets:
            raise StorageInitializationError("fstab_target_conflict")
        source = f"UUID={device.filesystem_uuid}"
        if source.casefold() in existing_sources:
            raise StorageInitializationError("fstab_uuid_conflict")
        lines.append(
            f"{source} {spec.mount_path} xfs defaults,nodev,nosuid 0 2"
        )
    lines.append(end_marker)
    separator = b"" if original.endswith(b"\n") else b"\n"
    return original + separator + ("\n".join(lines) + "\n").encode("ascii")
