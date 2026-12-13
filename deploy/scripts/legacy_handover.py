#!/usr/bin/python3 -IB
"""旧版宿主的独立只读核对和临时启动保护。没有切换、迁移或签发许可的入口。"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

if __name__ == "__main__":
    if not sys.flags.isolated or not sys.dont_write_bytecode or os.geteuid() != 0:
        raise SystemExit("legacy handover requires the isolated production entry")
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from harbor_registry import verify_pair
from harbor_release import HarborRelease, _service_role
from release_contract import (
    DIGEST,
    HASH,
    HEX40_RE,
    RELEASE_ID_RE,
    REVISION,
    ROLES,
    ReleaseError,
    check_image,
    control_digest,
    harbor_project,
    private_file,
    unique_keys,
)
from release_manager import DEFAULT_RELEASE_ROOT, IMAGE_DIGEST_RE, MANAGED_SERVICES, ReleaseManager
from run_with_lifecycle_lock import (
    LifecycleLockError,
    _ensure_private_directory,
    _validate_private_directory,
    _verify_held_lock,
    _wait_for_locked_child,
)

ROOT = Path("/opt/sms-platform")
ETC = Path("/etc/sms-platform")
STORE = DEFAULT_RELEASE_ROOT
RUNTIME = Path("/run/sms-platform/secrets")
ENTRY = Path("/usr/local/sbin/sms-compose")
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LC_ALL": "C"}
# 只转交旧版 systemd 原有的固定动作。检查入口不转交任何命令。
UNITS = {
    ("up", "-d", "--remove-orphans"): "sms-platform",
    ("down", "--remove-orphans"): "sms-platform",
    ("host-lifecycle", "backup"): "sms-backup",
    ("host-lifecycle", "backup-status"): "sms-lifecycle-status",
    ("partition-maintenance",): "sms-partition-maintenance",
    ("security-report",): "security-report-collector",
}
MOUNTS = {
    "pgdata": ("postgres/pgdata", "/var/lib/postgresql/data", ("postgres",)),
    "redisdata": ("redis/broker", "/data", ("redis",)),
    "redisauthdata": ("redis/auth", "/data", ("redis-auth",)),
    "rediscontroldata": ("redis/control", "/data", ("redis-control",)),
    "importdata": ("runtime/imports", "/var/lib/sms/imports", ("api", "worker-bulk")),
    "exportdata": ("runtime/exports", "/var/lib/sms/exports", ("api", "worker-bulk")),
    "rawspill": (
        "runtime/raw-spill",
        "/var/lib/sms/raw-spill",
        ("worker-realtime", "worker-report"),
    ),
    "beatdata": ("", "/var/lib/sms/beat", ("beat",)),
}
PROJECT = "sms-platform"
Doc = dict[str, Any]


class Blocked(RuntimeError):
    """仅使用代码内固定的原因，禁止回显输入、数据库或子进程输出。"""


def require(ok: bool, reason: str) -> None:
    if not ok:
        raise Blocked(reason)


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def document(raw: bytes) -> Doc:
    obj = json.loads(raw, object_pairs_hook=unique_keys)
    require(isinstance(obj, dict), "invalid_record")
    return dict(obj)


def absent(path: Path) -> None:
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise Blocked("handover_interrupted")


@contextmanager
def locked(*, inspect: bool) -> Iterator[int]:
    """只读检查不创建、不改权限。开机转交允许按原约定重建 /run 下的锁。"""
    lock = Path(f"{RUNTIME}.lifecycle.lock")
    if inspect:
        _validate_private_directory(lock.parent)
        flags = os.O_RDONLY
    else:
        _ensure_private_directory(lock.parent)
        flags = os.O_RDWR | os.O_CREAT
    fd = os.open(lock, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        meta = os.fstat(fd)
        require(stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1, "unsafe_lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _verify_held_lock(RUNTIME, fd)
        yield fd
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Baseline:
    binding: str
    refs: dict[str, str]
    ids: dict[str, str]
    revision: str
    commit: str
    version: str


def baseline(*, stopping: bool = False, in_handover: bool = False) -> Baseline:
    """用独立核准的原始字节摘要绑定旧指针、配置、控制文件及已验签报告。"""
    proof = ETC / "handover"
    for directory in (ROOT, STORE, ETC, proof):
        meta = directory.lstat()
        require(
            directory.resolve(strict=True) == directory
            and stat.S_ISDIR(meta.st_mode)
            and meta.st_uid == os.geteuid()
            and not meta.st_mode & 0o022,
            "unsafe_directory",
        )
    _validate_private_directory(proof)
    if not stopping:
        absent(proof / "hold")
    absent(STORE / "pending.json")
    if not in_handover:
        absent(STORE / "handover.json")
    raw = private_file(proof / "baseline.json")
    current = private_file(STORE / "current.json")
    gate = private_file(proof / "release-gate.json")
    env = ETC / "platform.env"
    require(
        document(raw)
        == {
            "current_sha256": digest(current),
            "environment_sha256": digest(private_file(env)),
            "control_sha256": control_digest(ROOT),
            "gate_sha256": digest(gate),
        },
        "baseline_mismatch",
    )
    record = document(current)
    release = record["release_id"]
    require(
        record.get("state") == "succeeded"
        and record.get("mode") == "production"
        and "digest" not in record
        and "schema_version" not in record
        and isinstance(release, str)
        and ".." not in release
        and bool(RELEASE_ID_RE.fullmatch(release))
        and isinstance(record.get("succeeded_at"), str)
        and bool(record["succeeded_at"]),
        "not_legacy_success",
    )
    version = STORE / "versions" / release
    require(
        version.resolve(strict=True) == version and private_file(version / "state.json") == current,
        "version_state_mismatch",
    )
    refs = record["images"]
    require(
        isinstance(refs, dict)
        and set(refs) == set(ROLES)
        and all(isinstance(v, str) and IMAGE_DIGEST_RE.fullmatch(v) for v in refs.values()),
        "invalid_image_references",
    )
    host = HarborRelease(
        ReleaseManager(platform_root=ROOT, environment_file=env, release_root=STORE)
    )
    host._match_env(record)
    report = document(gate)
    source = report["source"]
    commit, revision = record["git_sha"], source["schema_revision"]
    require(
        type(report["schema_version"]) is int
        and report["schema_version"] == 1
        and report["gate_type"] == "release"
        and report["passed"] is True
        and report["candidate_commit"] == commit
        and bool(HEX40_RE.fullmatch(commit))
        and bool(REVISION.fullmatch(revision))
        and isinstance(report["images"], dict)
        and isinstance(source["app_version"], str)
        and bool(source["app_version"])
        and set(report["images"]) == set(ROLES),
        "legacy_gate_mismatch",
    )
    ids = {}
    for role, image in report["images"].items():
        require(
            image["scan_passed"] is True and bool(DIGEST.fullmatch(image["image_id"])),
            "unverified_image",
        )
        ids[role] = image["image_id"]
    require(len(set(ids.values())) == len(ROLES), "duplicate_image")
    return Baseline(digest(raw), refs, ids, revision, commit, source["app_version"])


def docker(*args: str) -> str:
    """只调用本机套接字上的固定诊断命令，不继承远端上下文或交互输入。"""
    return subprocess.run(
        ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock", *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
        env=ENV,
    ).stdout


def images(old: Baseline) -> None:
    """只提取镜像身份字段。旧版四镜像均使用同一提交标签。"""
    fmt = (
        '{"Id":{{json .Id}},"RepoDigests":{{json .RepoDigests}},'
        '"Os":{{json .Os}},"Architecture":{{json .Architecture}},'
        '"Config":{"Labels":{{json .Config.Labels}}}}'
    )
    source = {
        "git_sha": old.commit,
        "schema_revision": old.revision,
        "app_version": old.version,
        "data_revisions": {},
    }
    for role, ref in old.refs.items():
        info = document(docker("image", "inspect", "--format", fmt, ref).encode())
        check_image(info, role=role, ref=ref, image_id=old.ids[role], source=source)


def runtime(
    old: Baseline, services: tuple[str, ...] = MANAGED_SERVICES
) -> tuple[dict[str, str], dict[str, str]]:
    """锁内固定服务、实际配置 ID、卷归属和挂载点。拒绝多副本与自动重启。"""
    ids = docker(
        "ps", "--no-trunc", "--quiet", "--filter", f"label=com.docker.compose.project={PROJECT}"
    ).split()
    require(
        len(ids) == len(set(ids)) == len(services) and all(HASH.fullmatch(v) for v in ids),
        "container_count",
    )
    fmt = (
        '{{index .Config.Labels "com.docker.compose.service"}}|{{.Id}}|{{.Image}}|'
        "{{.Config.Image}}|{{.State.Running}}|{{.HostConfig.RestartPolicy.Name}}|"
        '{{with (index .State "Health")}}{{.Status}}{{else}}none{{end}}|'
        '{{range .Mounts}}{{if eq .Type "volume"}}{{.Name}}:{{.Destination}}:{{.RW}},'
        "{{end}}{{end}}"
    )
    running: dict[str, str] = {}
    for row in docker("inspect", "--type", "container", "--format", fmt, *ids).splitlines():
        name, cid, image, ref, active, restart, health, mounts = row.split("|")
        role = _service_role(name)
        require(
            name in services
            and name not in running
            and cid in ids
            and active == "true"
            and restart == "no"
            and health in ("healthy", "none")
            and old.ids[role] == image
            and old.refs[role] == ref,
            "container_mismatch",
        )
        expected = [
            f"{PROJECT}_{key}:{target}:true"
            for key, (_, target, services) in MOUNTS.items()
            if name in services
        ]
        require(sorted(x for x in mounts.split(",") if x) == sorted(expected), "mount_mismatch")
        running[name] = cid
    require(
        set(running) == set(services) and set(running.values()) == set(ids),
        "missing_service",
    )
    fmt = (
        '{{.Name}}|{{.Driver}}|{{index .Labels "com.docker.compose.project"}}|'
        '{{index .Labels "com.docker.compose.volume"}}|{{json .Options}}|{{.CreatedAt}}'
    )
    volumes: dict[str, str] = {}
    names = [f"{PROJECT}_{key}" for key in MOUNTS]
    for row in docker("volume", "inspect", "--format", fmt, *names).splitlines():
        vol, driver, project, key, options, created = row.split("|")
        require(
            key in MOUNTS
            and key not in volumes
            and driver == "local"
            and project == PROJECT
            and vol == f"{PROJECT}_{key}"
            and bool(created),
            "volume_mismatch",
        )
        path = MOUNTS[key][0]
        opts = json.loads(options, object_pairs_hook=unique_keys)
        if path:
            require(
                opts == {"type": "none", "o": "bind", "device": f"/var/lib/sms-platform/{path}"},
                "volume_source_mismatch",
            )
        else:
            require(opts is None or opts == {}, "volume_source_mismatch")
        volumes[key] = created
    require(set(volumes) == set(MOUNTS), "missing_volume")
    return running, volumes


def revision(container: str, expected: str, *, drained: bool = False) -> None:
    """按已核对的容器 ID 执行一条固定只读查询。空行、NULL 和重复行均不可接受。"""
    require(bool(HASH.fullmatch(container)), "invalid_container")
    check = (
        "SELECT COALESCE(pg_catalog.json_agg(version_num), '[]'::json) FROM "
        "(SELECT version_num FROM public.alembic_version LIMIT 2) AS live"
    )
    if drained:
        # 只返回版本或空结果，绝不返回业务内容。已提交给厂商的历史行不能重放。
        check += (
            " WHERE NOT EXISTS (SELECT 1 FROM public.sms_batch "
            "WHERE status IN ('scheduled','queued','sending','balance_blocked'))"
            " AND NOT EXISTS (SELECT 1 FROM public.sms_chunk "
            "WHERE status NOT IN ('failed','submitted','unknown_terminal'))"
            " AND NOT EXISTS (SELECT 1 FROM public.outbox_event "
            "WHERE state NOT IN ('completed','dead'))"
            " AND NOT EXISTS (SELECT 1 FROM public.callback_task "
            "WHERE status IN ('pending','retrying'))"
        )
    raw = docker(
        "exec",
        container,
        "psql",
        "-X",
        "-w",
        "-qAt",
        "-v",
        "ON_ERROR_STOP=1",
        "-h",
        "/var/run/postgresql",
        "-p",
        "5432",
        "-U",
        "sms_owner",
        "-d",
        "sms",
        "-c",
        "BEGIN READ ONLY",
        "-c",
        "SET LOCAL statement_timeout = '5s'",
        "-c",
        check,
        "-c",
        "COMMIT",
    )
    rows = json.loads(raw)
    if drained:
        require(rows != [], "database_not_drained_or_unversioned")
    require(rows == [expected], "database_revision_mismatch")


def inspect_legacy(target: str | None, fd: int) -> Doc:
    """仅返回旧基线和核对结果。目标可选，未验证恢复、业务或上线授权。"""
    old = baseline()
    if target is not None:
        proof = ETC / "handover"
        candidate = verify_pair(
            harbor_project(ETC / "harbor-project"),
            target,
            private_file(proof / "descriptor.json"),
            private_file(proof / "manifest.json"),
        )
        require(
            candidate["schema_revision"] == old.revision
            and old.revision in candidate["migration_revisions"],
            "candidate_revision_mismatch",
        )
    images(old)
    before = runtime(old)
    revision(before[0]["postgres"], old.revision)
    require(runtime(old) == before and baseline() == old, "baseline_changed")
    _verify_held_lock(RUNTIME, fd)
    return {
        "status": "legacy_verified",
        "activation_allowed": False,
        "revision": old.revision,
        "baseline_sha256": old.binding,
        "candidate_digest": target,
        "runtime_sha256": digest(json.dumps(before, sort_keys=True).encode()),
    }


def guarded(args: tuple[str, ...], fd: int) -> int:
    """持锁检查许可并转交原包装器，不提供可绕过检查的通用子命令。"""
    unit = UNITS[args]
    journal = STORE / "handover.json"
    if args == ("host-lifecycle", "backup") and journal.is_file():
        from release_handover import backup_service

        try:
            return backup_service(fd)
        except (RuntimeError, OverflowError) as exc:
            raise Blocked("handover_backup_unavailable") from exc
    old = baseline(stopping=args[0] == "down")
    if args[0] != "down":
        permit = ETC / "handover" / "start-permit"
        require(private_file(permit) == (old.binding + "\n").encode(), "no_start_permit")
        if args[0] == "up":
            images(old)
        require(
            baseline() == old and private_file(permit) == (old.binding + "\n").encode(),
            "permit_changed",
        )
    env = {**ENV, "SMS_LIFECYCLE_LOCKED": "1", "SMS_LIFECYCLE_LOCK_FD": str(fd)}
    if "SMS_STORAGE_HOST_MOUNTINFO_CREDENTIAL" in os.environ:
        directory = f"/run/credentials/{unit}.service"
        require(
            os.environ["SMS_STORAGE_HOST_MOUNTINFO_CREDENTIAL"] == "1"
            and os.environ.get("CREDENTIALS_DIRECTORY") == directory,
            "invalid_credential_path",
        )
        env.update(SMS_STORAGE_HOST_MOUNTINFO_CREDENTIAL="1", CREDENTIALS_DIRECTORY=directory)
    _verify_held_lock(RUNTIME, fd)
    absent(STORE / "pending.json")
    absent(STORE / "handover.json")
    if args[0] != "down":
        absent(ETC / "handover" / "hold")
    return _wait_for_locked_child([str(ROOT / "deploy/sms-compose"), *args], env, fd)


def main(args: tuple[str, ...]) -> int:
    """独立核查只接受摘要。仅经另行安装的受管入口转交原有单元动作。"""
    inspect = args == ("inspect",) or (
        len(args) == 3 and args[:2] == ("inspect", "--digest") and bool(DIGEST.fullmatch(args[2]))
    )
    if not inspect and args not in UNITS:
        return 2
    try:
        if not inspect:
            require(
                Path(sys.argv[0]) == ENTRY
                and ENTRY.resolve(strict=True) == Path(__file__).resolve()
                and ROOT not in ENTRY.resolve().parents,
                "guard_not_installed",
            )
        with locked(inspect=inspect) as fd:
            if not inspect:
                return guarded(args, fd)
            result = inspect_legacy(args[2] if len(args) == 3 else None, fd)
    except Blocked as exc:
        reason = str(exc)
    except (LifecycleLockError, BlockingIOError):
        reason = "lock_unavailable"
    except (
        OSError,
        ValueError,
        TypeError,
        LookupError,
        ReleaseError,
        subprocess.SubprocessError,
        RecursionError,
        AttributeError,
    ):
        reason = "invalid_or_unavailable_evidence"
    else:
        print(json.dumps(result))
        return 0
    print(json.dumps({"status": "blocked", "reason": reason, "activation_allowed": False}))
    return 1


if __name__ == "__main__":
    credentials = {
        key: os.environ[key]
        for key in ("SMS_STORAGE_HOST_MOUNTINFO_CREDENTIAL", "CREDENTIALS_DIRECTORY")
        if key in os.environ
    }
    os.environ.clear()
    os.environ.update(ENV, **credentials)
    raise SystemExit(main(tuple(sys.argv[1:])))
