"""受控宿主发布。下载与切换分离，切换期间保留独立的持久化中断记录。"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import re
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from compatible_rolling import DockerRuntime, Instance, Pair, Rolling, complete_foundation
from harbor_registry import fetch, sha, verify_pair
from release_contract import (
    DIGEST,
    HASH,
    NOTIFY,
    PRE_NOTIFY,
    REVISION,
    ROLES,
    ROLLING,
    ReleaseError,
    check_image,
    control_digest,
    harbor_project,
    private_file,
    require_rolling_pair,
    unique_keys,
)
from release_manager import (
    IMAGE_ENV_MAP,
    MANAGED_SERVICES,
    _atomic_write,
    _atomic_write_json,
    _sanitized_child_env,
    services_for,
)
from run_with_lifecycle_lock import _verify_held_lock

if TYPE_CHECKING:
    from release_manager import ReleaseManager

DATA_SERVICES = ("postgres", "redis", "redis-auth", "redis-control")
APP_SERVICES = tuple(s for s in MANAGED_SERVICES if s not in DATA_SERVICES)
Document = dict[str, Any]


def app_services(doc: Document) -> tuple[str, ...]:
    return tuple(s for s in services_for(doc["schema_revision"]) if s not in DATA_SERVICES)


def _run(*cmd: str, timeout: int = 60) -> str:
    """子进程只继承受控参数和已持有的生命周期锁，不记录命令原始输出。"""
    fd = os.environ.get("SMS_LIFECYCLE_LOCK_FD", "")
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
            timeout=timeout,
            env=_sanitized_child_env(),
            pass_fds=(int(fd),) if fd.isdigit() else (),
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReleaseError(f"failed to run {Path(cmd[0]).name} {cmd[1]}") from exc


def _read(path: Path) -> Document:
    value = json.loads(private_file(path), object_pairs_hook=unique_keys)
    if not isinstance(value, dict):
        raise ReleaseError("expected JSON object")
    return value


def _entry_url(url: str) -> tuple[str, int]:
    target = urlsplit(url)
    if (
        target.scheme != "https"
        or not target.hostname
        or target.username is not None
        or target.path != "/readyz"
        or target.query
        or target.fragment
    ):
        raise ReleaseError("expected a fixed HTTPS /readyz URL")
    return target.hostname, target.port or 443


def verify_entry(url: str) -> None:
    """使用系统信任链直连已配置的 HTTPS 入口，不跟随重定向。"""
    host, port = _entry_url(url)
    conn = http.client.HTTPSConnection(host, port, timeout=10)
    try:
        conn.request("GET", "/readyz")
        if conn.getresponse().status != 200:
            raise ReleaseError("external HTTPS readiness failed")
    finally:
        conn.close()
    conn = http.client.HTTPSConnection(host, port, timeout=10)
    try:
        conn.request("GET", "/login")
        response = conn.getresponse()
        if (
            response.status != 200
            or response.getheader("Content-Type", "").split(";")[0] != "text/html"
        ):
            raise ReleaseError("external login page unavailable")
    finally:
        conn.close()


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _service_role(name: str) -> str:
    if name.startswith("redis"):
        return "redis"
    return name if name in ("web", "postgres") else "api"


class HarborRelease:
    """只操作当前宿主固定项目的摘要及本地已批准的状态。"""

    def __init__(self, manager: ReleaseManager) -> None:
        self.m = manager
        self.root = manager.release_root
        self.etc = manager.environment_file.parent
        self.pending = self.root / "pending.json"
        self.wrapper = str(manager.platform_root / "deploy/sms-compose")
        self.upstream = Path("/usr/local/share/sms-platform/runtime-upstreams")

    @property
    def project(self) -> str:
        return harbor_project(self.etc / "harbor-project")

    def _cache(self, digest: str) -> Path:
        if not DIGEST.fullmatch(digest):
            raise ReleaseError("invalid release digest")
        return self.root / "cache" / digest[7:]

    def _load(self, digest: str, *, legacy_control: str | None = None) -> Document:
        cache = self._cache(digest)
        result = verify_pair(
            self.project,
            digest,
            private_file(cache / "descriptor.json"),
            private_file(cache / "manifest.json"),
        )
        if result["control_sha256"] != (legacy_control or control_digest(self.m.platform_root)):
            raise ReleaseError("host control files differ from release")
        return result

    def _check_images(self, doc: Document, *, pull: bool = False) -> None:
        for role in ROLES:
            ref = doc["images"][role]
            if pull:
                _run("docker", "pull", "--platform", "linux/amd64", ref, timeout=1200)
            info = json.loads(_run("docker", "image", "inspect", ref))
            if not isinstance(info, list) or len(info) != 1:
                raise ReleaseError("expected exactly one local image")
            check_image(info[0], role=role, ref=ref, image_id=doc["image_ids"][role], source=doc)

    def _approval(self, digest: str, base: str | None, actions: tuple[str, ...]) -> Document:
        record = _read(self.etc / "release-approval.json")
        if (
            set(record)
            != {
                "digest",
                "from_digest",
                "operation",
                "expires_at",
                "evidence_sha256",
                "rollback_compatible",
            }
            or record["operation"] not in actions
            or record["digest"] != digest
            or record["from_digest"] != base
            or not HASH.fullmatch(record["evidence_sha256"])
            or type(record["rollback_compatible"]) is not bool
            or datetime.fromisoformat(record["expires_at"]) <= datetime.now(UTC)
        ):
            raise ReleaseError("missing, stale or mismatched change approval")
        return record

    def _current(self) -> Document | None:
        if not self.m.current_path.exists():
            return None
        current = _read(self.m.current_path)
        if (
            current.get("state") != "succeeded"
            or not current.get("digest")
            or current.get("mode") != "production"
        ):
            raise ReleaseError("existing release requires a separate verified handover")
        return current

    def verify_candidate(self, digest: str) -> Document:
        """隔离预生产用独立只读身份拉取，校验后返回机器核验结果。"""
        if self.m.mode != "development" or os.environ.get("SMS_DOCKER_ACCESS") != "authenticated":
            raise ReleaseError("verification requires an authenticated staging session")
        project = self.project
        header, data = fetch(project, digest)
        doc = verify_pair(project, digest, header, data)
        if doc["control_sha256"] != control_digest(self.m.platform_root):
            raise ReleaseError("staging host control mismatch")
        self._check_images(doc, pull=True)
        return {**doc, "state": "images_verified"}

    def prefetch(self, digest: str) -> Document:
        """锁外下载。禁止发布锁被长下载占用，缓存从不覆盖现役配置。"""
        cache = self._cache(digest)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        cache.parent.mkdir(mode=0o700, exist_ok=True)
        cache.mkdir(mode=0o700, exist_ok=True)
        with (cache.parent / "download.lock").open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if self.pending.exists():
                raise ReleaseError("interrupted release requires recovery")
            base = self._current()
            self._approval(
                digest,
                base["digest"] if base else None,
                ("upgrade", "maintenance", ROLLING) if base else ("bootstrap",),
            )
            project = self.project
            descriptor, data = fetch(project, digest)
            doc = verify_pair(project, digest, descriptor, data)
            if doc["control_sha256"] != control_digest(self.m.platform_root):
                raise ReleaseError("host controls require separate installation")
            self._check_images(doc, pull=True)
            _atomic_write(cache / "descriptor.json", descriptor)
            _atomic_write(cache / "manifest.json", data)
            _sync(cache)
            return {"state": "downloaded", "release_id": doc["release_id"], "digest": digest}

    def _revision(self) -> str:
        rev = _run(self.wrapper, "db-lifecycle", "release-revision")
        if not REVISION.fullmatch(rev):
            raise ReleaseError("unavailable or ambiguous live database revision")
        return rev

    def _running(self, doc: Document) -> dict[str, str]:
        """按 Compose 项目与服务标签核对实际容器配置 ID，拒绝缺服务与重复实例。"""
        ids = _run(
            "docker",
            "ps",
            "--no-trunc",
            "--quiet",
            "--filter",
            "label=com.docker.compose.project=sms-platform",
        ).split()
        if not ids or not all(HASH.fullmatch(value) for value in ids):
            raise ReleaseError("cannot identify production containers")
        rows = _run(
            "docker",
            "inspect",
            "--type",
            "container",
            "--format",
            '{{index .Config.Labels "com.docker.compose.service"}} '
            "{{.Id}} {{.Image}} {{.State.Running}}",
            *ids,
        )
        expected = services_for(doc["schema_revision"])
        running: dict[str, str] = {}
        for line in rows.splitlines():
            name, container, image, active = line.split()
            if name == "worker-channel" and name not in expected:
                raise ReleaseError("channel worker on pre-notify database")
            if name not in expected:
                continue
            if (
                name in running
                or active != "true"
                or container not in ids
                or doc["image_ids"][_service_role(name)] != image
            ):
                raise ReleaseError("running service image or replica mismatch")
            running[name] = container
        if set(running) != set(expected):
            raise ReleaseError("missing managed service")
        return running

    def _match_env(self, doc: Document) -> None:
        env = private_file(self.m.environment_file).decode().splitlines()
        for role, key in IMAGE_ENV_MAP.items():
            lines = [s for s in env if re.match(rf"^\s*(?:export\s+)?{key}\s*=", s)]
            if lines != [f"{key}={doc['images'][role]}"]:
                raise ReleaseError("active environment image reference mismatch")

    def _windows(self, base: Document | None, doc: Document, approval: Document) -> Document | None:
        """仅热切可承认独立 W/R 变更。批准摘要绑定旧控制面、目标及两份验收。"""
        if approval["operation"] != ROLLING or not base:
            return base
        if base.get("windows", {}).get("digest") == doc["digest"]:
            return base
        if (
            all(base["images"][role] == doc["images"][role] for role in ("web", "redis"))
            and base["control_sha256"] == doc["control_sha256"]
        ):
            return base
        raw = private_file(self.etc / "release-windows.json")
        if hashlib.sha256(raw).hexdigest() != approval["evidence_sha256"]:
            raise ReleaseError("W/R evidence digest mismatch")
        windows = json.loads(raw, object_pairs_hook=unique_keys)
        if not isinstance(windows, dict) or windows.get("digest") != doc["digest"]:
            raise ReleaseError("unexpected W/R target")
        return {**base, "windows": windows}

    def _known(self, state: Document) -> Document:
        windows = state.get("windows")
        prior = state.get("control_sha256") if windows else None
        doc = self._load(state["digest"], legacy_control=prior)
        if any(doc[k] != state.get(k) for k in ("release_id", "images", "git_sha")):
            raise ReleaseError("release state does not match cached artifact")
        self._check_images(doc)
        if not windows:
            return doc
        target = self._load(windows["digest"])
        self._check_images(target)
        expected = {
            "from_digest": doc["digest"],
            "digest": target["digest"],
            "previous_control": doc["control_sha256"],
            "control_sha256": target["control_sha256"],
            "web_image_id": target["image_ids"]["web"],
            "redis_image_id": target["image_ids"]["redis"],
            "upstream": "api",
            "sockets": "0600",
            "aof": "verified",
            "W": windows.get("W"),
            "R": windows.get("R"),
        }
        if windows != expected or not all(
            isinstance(windows.get(k), str) and HASH.fullmatch(windows[k]) for k in ("W", "R")
        ):
            raise ReleaseError("unverified W/R evidence")
        # 不改写任何一个原始清单。随后仍逐个证明实际运行的容器和环境引用。
        composite = dict(doc)
        for key in ("images", "image_ids"):
            composite[key] = {**doc[key], "web": target[key]["web"], "redis": target[key]["redis"]}
        return composite

    def _baseline(self, base: Document | None) -> Document:
        binding: Document = {
            "env_sha256": sha(private_file(self.m.environment_file)),
            "from_digest": None,
        }
        if base is None:
            # 既有数据不得被误判成首次安装，空目录权限由宿主存储预检校验。
            if _run(
                "docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=sms-platform"
            ):
                raise ReleaseError("bootstrap found an existing project")
            if self.m.previous_path.exists() or _run(
                "docker",
                "volume",
                "ls",
                "-q",
                "--filter",
                "label=com.docker.compose.project=sms-platform",
            ):
                raise ReleaseError("bootstrap found previous state or volumes")
            for leaf in (
                "postgres/pgdata",
                "redis/broker",
                "redis/auth",
                "redis/control",
                "runtime/imports",
                "runtime/exports",
                "runtime/raw-spill",
                "runtime/backups",
            ):
                if any((self.root.parent / leaf).iterdir()):
                    raise ReleaseError("bootstrap found persistent data")
            return binding
        doc = self._known(base)
        self._match_env(doc)
        rev = self._revision()
        if rev != doc["schema_revision"]:
            raise ReleaseError("current database does not match last success")
        binding.update(from_digest=doc["digest"], revision=rev, containers=self._running(doc))
        if base.get("windows"):
            binding["windows"] = base["windows"]
        return binding

    def _state(self, doc: Document, state: str, **extra: Any) -> Document:
        now = datetime.now(UTC).isoformat()
        record = {
            key: doc[key]
            for key in (
                "release_id",
                "git_sha",
                "images",
                "image_ids",
                "digest",
                "manifest_sha256",
                "control_sha256",
                "schema_revision",
                "gate_sha256",
            )
        }
        record.update(state=state, mode="production", updated_at=now, **extra)
        if state == "succeeded":
            record["succeeded_at"] = now
        directory = self.m._version_dir(doc["release_id"])
        _atomic_write_json(directory / "state.json", record)
        return record

    def prepare(self, digest: str, *, bootstrap: bool = False) -> Document:
        """只登记通过校验的候选，锁内固定现役指针、数据库、容器及环境。"""
        doc = self._load(digest)
        base = self._current()
        if bootstrap != (base is None):
            raise ReleaseError("use bootstrap only on a verified empty host")
        previous = self.m._version_dir(doc["release_id"])
        prior = self.m._read_json(previous / "state.json")
        if prior and (prior.get("digest") != digest or prior.get("state") != "prepared"):
            raise ReleaseError("release ID is already in use")
        approval = self._approval(
            digest,
            base["digest"] if base else None,
            ("bootstrap",) if bootstrap else ("upgrade", "maintenance", ROLLING),
        )
        base = self._windows(base, doc, approval)
        binding = self._baseline(base)
        self._policy(doc, self._known(base) if base and base.get("windows") else base, approval)
        self._check_images(doc)
        if base:
            self._backup(base, approval)
        _atomic_write_json(previous / "manifest.json", doc)
        return self._state(doc, "prepared", binding=binding, operation=approval["operation"])

    def _backup(self, base: Document, approval: Document) -> str:
        # 复用已持锁的只读状态入口，禁止在锁内等待另一个备份服务。
        result = json.loads(_run(self.wrapper, "host-lifecycle", "backup-status", timeout=600))
        latest = result.get("latest_backup") or {}
        if (
            result.get("status") != "healthy"
            or latest.get("integrity_verified") is not True
            or not latest.get("snapshot_id")
        ):
            raise ReleaseError("verified backup is unavailable")
        if (
            approval["operation"] == "maintenance"
            and latest.get("release_digest") != base["digest"]
        ):
            raise ReleaseError("maintenance requires a backup of the active release")
        return str(latest["snapshot_id"])

    @staticmethod
    def _policy(doc: Document, base: Document | None, approval: Document) -> bool:
        if approval.get("operation") == ROLLING:
            require_rolling_pair(base, doc, approval)
            return False
        if not base:
            return True
        if base["schema_revision"] == NOTIFY and doc["schema_revision"] != NOTIFY:
            raise ReleaseError("the notification foundation cannot be downgraded")
        if base["schema_revision"] == PRE_NOTIFY and doc["schema_revision"] == NOTIFY:
            raise ReleaseError("first notification upgrade requires compatible rolling")
        if base["schema_revision"] not in doc["migration_revisions"]:
            raise ReleaseError("live database revision is outside the candidate migration graph")
        maintenance = doc["schema_revision"] != base["schema_revision"] or any(
            doc["images"][role] != base["images"][role] for role in ("postgres", "redis")
        )
        if maintenance and approval["operation"] != "maintenance":
            raise ReleaseError("data image or schema change requires a maintenance window")
        return maintenance

    def _journal(self, record: Document, phase: str) -> None:
        record["phase"] = phase
        _atomic_write_json(self.pending, record)
        _sync(self.root)

    def _clear(self) -> None:
        self.pending.unlink()
        _sync(self.root)

    def _verify(self, doc: Document, before: Mapping[str, str]) -> None:
        self.m._verify_runtime_health()
        self._match_env(doc)
        if self._revision() != doc["schema_revision"]:
            raise ReleaseError("unexpected database revision after switch")
        running = self._running(doc)
        if before and any(before[key] != running[key] for key in DATA_SERVICES):
            raise ReleaseError("unexpected data container replacement")
        verify_entry(private_file(self.etc / "release-entry").decode("ascii").strip())

    def _apply(self, doc: Document, record: Document, *, migrate: bool) -> None:
        if record.get("operation") == ROLLING:
            raise ReleaseError("rolling cannot enter the stop-and-replace path")
        self._journal(record, "stopping_applications")
        if record["from_digest"]:
            self.m._compose("db-lifecycle", "release-stop")
        self._journal(record, "updating_environment")
        self.m._update_env_images(doc["images"])
        self._match_env(doc)
        if migrate:
            self._journal(record, "migrating")
            self.m._compose("run", "--rm", "migrate")
            if self._revision() != doc["schema_revision"]:
                raise ReleaseError("migration did not reach approved head")
            self._journal(record, "starting_data")
            self.m._compose("up", "-d", "--no-deps", *DATA_SERVICES)
        self._journal(record, "starting_applications")
        self.m._compose("up", "-d", "--no-deps", *app_services(doc))
        self._journal(record, "verifying")
        self._verify(doc, record["unchanged_data"])

    def _rolling(self, doc: Document, base: Document, record: Document) -> Document:
        """兼容路径单独收敛。旧端回切或中断时不得进入停服式兜底。"""
        prior = self._known(base)
        require_rolling_pair(prior, doc, {"rollback_compatible": record["rollback_compatible"]})
        advancing = (prior["schema_revision"], doc["schema_revision"]) == (PRE_NOTIFY, NOTIFY)
        state = dict(record.get("rolling", {}))
        if (
            record["from_digest"] != prior["digest"]
            or record["digest"] != doc["digest"]
            or self._revision() not in (
                {PRE_NOTIFY, NOTIFY} if advancing and state.get("stage") == "complete"
                else {prior["schema_revision"]}
            )
        ):
            raise ReleaseError("rolling baseline changed")
        ids = record["unchanged_data"]
        pair = Pair(
            doc["digest"],
            Instance(ids["api"], prior["image_ids"]["api"]),
            doc["image_ids"]["api"],
            Instance(ids["web"], prior["image_ids"]["web"]),
        )
        refs = {item["image_ids"]["api"]: item["images"]["api"] for item in (prior, doc)}
        runtime = DockerRuntime(
            "sms-platform",
            _run,
            lambda: self.m._compose("rolling-api-next", refs[pair.target], pair.operation),
            lambda image: self.m._roll_primary(refs[image]),
        )

        def save(state: dict[str, str]) -> None:
            record["rolling"] = state
            self._journal(record, "unit_a_" + state["stage"])

        unit = Rolling(self.upstream, runtime, pair, state, save)
        if advancing and self._revision() == NOTIFY and (
                state.get("stage") != "complete"
                or state.get("rollback") == "yes"
                or runtime.current("api-next") is not None
                or runtime.current("api") != Instance(state.get("primary", ""), pair.target)
        ):
            raise ReleaseError("cannot reinstate pre-notify API on migrated database")
        try:
            unit.run()
        except ReleaseError:
            if state.get("stage") == "rolled_back":
                self.m._update_env_images(prior["images"])
                self._verify(prior, ids)
                self._state(doc, "rolled_back", snapshot_id=record.get("snapshot_id"))
                self._clear()
            raise
        if advancing:
            def checkpoint(step: dict[str, str]) -> None:
                record["unit_b"] = step
                phase = step.get("inflight") or step["last"] + "_ok"
                self._journal(record, "unit_b_" + phase)

            complete_foundation(
                dict(record.get("unit_b", {})),
                revision=self._revision,
                invoke=lambda step: self.m._compose("release-unit-b", step),
                save=checkpoint,
            )
        else:
            for service in app_services(doc):
                if service not in ("api", "web"):
                    self._journal(record, "handoff_" + service)
                    if doc["schema_revision"] == NOTIFY:
                        self.m._compose("release-unit-b", service)
                    else:
                        self.m._compose("up", "-d", "--no-deps", service)
        self._journal(record, "rolling_verify")
        self._verify(doc, ids)
        return self._finish(doc, base, record)

    def _finish(self, doc: Document, base: Document | None, record: Document) -> Document:
        self._journal(record, "committing")
        if base and base["digest"] != doc["digest"]:
            _atomic_write_json(self.m.previous_path, base)
        success = self._state(
            doc,
            "succeeded",
            snapshot_id=record.get("snapshot_id"),
            evidence_sha256=record["evidence_sha256"],
        )
        _atomic_write_json(self.m.current_path, success)
        self._clear()
        return success

    def switch(self, release_id: str, *, action: str) -> Document:
        """所有检查先于配置改写。仅同库同基座且明确兼容时允许自动退回。"""
        target = _read(self.m._version_dir(release_id) / "state.json")
        expected = "succeeded" if action == "rollback" else "prepared"
        if target.get("state") != expected or target.get("release_id") != release_id:
            raise ReleaseError("not a prepared or previously successful target")
        doc = self._known(target)
        base = self._current()
        if (action == "bootstrap") != (base is None) or (base and base["digest"] == doc["digest"]):
            raise ReleaseError("invalid current release for this operation")
        actions = ("upgrade", "maintenance", ROLLING) if action == "upgrade" else (action,)
        approval = self._approval(doc["digest"], base["digest"] if base else None, actions)
        base = self._windows(base, doc, approval)
        binding = self._baseline(base)
        if action != "rollback" and binding != target["binding"]:
            raise ReleaseError("active baseline drifted after preparation")
        if action != "rollback" and (
            (target.get("operation") == ROLLING) != (approval["operation"] == ROLLING)
        ):
            raise ReleaseError("rolling approval changed since preparation")
        effective = self._known(base) if base and base.get("windows") else base
        maintenance = self._policy(doc, effective, approval)
        if action == "rollback" and not approval["rollback_compatible"]:
            raise ReleaseError("rollback compatibility is unconfirmed")
        snapshot = self._backup(base, approval) if base else None
        record = {
            "from_digest": binding["from_digest"],
            "digest": doc["digest"],
            "release_id": release_id,
            "operation": approval["operation"],
            "rollback_compatible": approval["rollback_compatible"],
            "evidence_sha256": approval["evidence_sha256"],
            "snapshot_id": snapshot,
            "unchanged_data": {} if maintenance else binding["containers"],
        }
        # 入口文件必须存在，格式也必须在触碰现役服务前通过。
        _entry_url(private_file(self.etc / "release-entry").decode("ascii").strip())
        if approval != self._approval(doc["digest"], binding["from_digest"], actions):
            raise ReleaseError("approval changed during preflight")
        if sha(private_file(self.m.environment_file)) != binding["env_sha256"]:
            raise ReleaseError("active settings changed during preflight")
        if base and base.get("windows") and approval["operation"] == ROLLING:
            _atomic_write_json(self.m.current_path, base)
        self._journal(record, "starting")
        if action != "rollback":
            self._state(doc, "activating")
        if record["operation"] == ROLLING:
            if not base:
                raise ReleaseError("previous release required")
            return self._rolling(doc, base, record)
        prior = private_file(self.m.environment_file)
        try:
            self._apply(doc, record, migrate=maintenance)
        except Exception as exc:
            if (
                not base
                or maintenance
                or not approval["rollback_compatible"]
                or record["phase"] == "stopping_applications"
            ):
                raise ReleaseError("switch interrupted; inspect release recover") from exc
            old = self._known(base)
            if self._revision() != old["schema_revision"]:
                raise ReleaseError("database changed; automatic rollback blocked") from exc
            self._journal(record, "restoring_previous")
            self.m._compose("db-lifecycle", "release-stop")
            _atomic_write(self.m.environment_file, prior)
            self.m._compose("up", "-d", "--no-deps", *app_services(old))
            self._verify(old, record["unchanged_data"])
            if action != "rollback":
                self._state(doc, "rolled_back", snapshot_id=snapshot)
            self._clear()
            raise ReleaseError("activation failed; restored previous verified release") from exc
        return self._finish(doc, base, record)

    def recover(self, release_id: str | None) -> Document:
        """先读回现场。显式恢复只接纳已在现场的数据库版本，不重跑迁移。"""
        pending = _read(self.pending)
        if release_id is None:
            try:
                revision = self._revision()
            except ReleaseError:
                return {
                    "pending": pending,
                    "status": "database_unavailable",
                    "database_revision": None,
                }
            return {"pending": pending, "database_revision": revision, "status": "interrupted"}
        rev = self._revision()
        base = self._current()
        state = _read(self.m._version_dir(release_id) / "state.json")
        if (
            state["digest"] not in (pending["digest"], pending["from_digest"])
            or state["release_id"] != release_id
        ):
            raise ReleaseError("recovery target is not part of interrupted operation")
        doc = self._known(state)
        approval = self._approval(doc["digest"], base["digest"] if base else None, ("recover",))
        pending_upgrade = (
            pending["operation"] == ROLLING and base is not None
            and base["schema_revision"] == rev == PRE_NOTIFY
            and doc["schema_revision"] == NOTIFY and doc["digest"] == pending["digest"]
        )
        if (
            (rev != doc["schema_revision"] and not pending_upgrade)
            or not approval["rollback_compatible"]
            or pending["operation"] in {"maintenance", "bootstrap"}
            and doc["digest"] != pending["digest"]
        ):
            raise ReleaseError("incompatible recovery requires a separate data recovery decision")
        pending["evidence_sha256"] = approval["evidence_sha256"]
        if pending["operation"] == ROLLING:
            if not base or doc["digest"] != pending["digest"]:
                raise ReleaseError("resume the exact rolling candidate")
            if base["digest"] == doc["digest"] and pending["phase"] == "committing":
                self._verify(doc, pending["unchanged_data"])
                self._clear()
                return base
            return self._rolling(doc, base, pending)
        # 只恢复应用。数据服务尚未就绪时留在维护状态，不自动替换数据引擎。
        self._apply(doc, pending, migrate=False)
        if doc["digest"] == pending["from_digest"] and pending["operation"] != "rollback":
            failed = self._load(pending["digest"])
            self._state(failed, "rolled_back")
        return self._finish(doc, base, pending)

    def dispatch(self, args: argparse.Namespace) -> tuple[int, Document]:
        command = args.subcommand
        if command != "verify":
            try:
                (self.root / "handover.json").lstat()
            except FileNotFoundError:
                pass
            else:
                raise ReleaseError("host handover in progress")
        if command == "verify":
            if os.environ.get("SMS_DOCKER_PUBLIC_SESSION") == "1":
                raise ReleaseError("public Docker sessions cannot pull private candidates")
            return 0, self.verify_candidate(args.digest)
        if command == "status":
            code, out = self.m.status(args.release_id)
            if self.pending.exists():
                return 1, {**out, "pending": _read(self.pending), "status": "interrupted"}
            state = out.get("current")
            if isinstance(state, dict) and state.get("digest"):
                try:
                    doc = self._known(state)
                    self._match_env(doc)
                    self._running(doc)
                except (ValueError, OSError, RuntimeError, LookupError, TypeError):
                    return 1, {**out, "status": "runtime_mismatch"}
                out["runtime_verified"] = True
            return code, out
        if command == "recover":
            return 0, self.recover(args.release_id)
        if self.pending.exists():
            raise ReleaseError("unfinished switch; inspect release recover")
        if command == "start-gate":
            code, out = self.m.start_gate()
            if code == 0:
                state = _read(self.m.current_path)
                if not state.get("digest"):
                    raise ReleaseError("legacy state requires verified handover")
                doc = self._known(state)
                self._match_env(doc)
                revision = getattr(args, "database_revision", None)
                if revision is not None and revision != doc["schema_revision"]:
                    raise ReleaseError("startup database does not match last success")
            return code, out
        if command == "prefetch":
            return 0, self.prefetch(args.digest)
        if command in ("prepare", "upgrade", "bootstrap"):
            if not args.digest or (command == "bootstrap" and not args.confirm_empty_host):
                raise ReleaseError("production requires an approved digest and explicit bootstrap")
            target = self.prepare(args.digest, bootstrap=command == "bootstrap")
            if command == "prepare":
                return 0, target
            return 0, self.switch(target["release_id"], action=command)
        if command == "activate":
            return 0, self.switch(args.release_id, action="upgrade")
        if command == "rollback":
            target_id = args.release_id or _read(self.m.previous_path)["release_id"]
            return 0, self.switch(target_id, action="rollback")
        raise ReleaseError("unsupported release command")


def execute(manager: ReleaseManager, args: argparse.Namespace) -> tuple[int, Document]:
    """生产切换必须在受控入口持锁运行，状态查询和预拉取不占用切换锁。"""
    if args.subcommand not in {"prefetch", "status", "start-gate", "verify"}:
        _verify_held_lock(
            Path(os.environ["SMS_RUNTIME_ROOT"]), int(os.environ["SMS_LIFECYCLE_LOCK_FD"])
        )
    return HarborRelease(manager).dispatch(args)


def snapshot_identity(environment: Path, platform: Path, release_root: Path) -> Document:
    """备份同时记录应用与宿主来源，并保留可离线重验的清单原文。"""
    from release_manager import ReleaseManager

    host = HarborRelease(
        ReleaseManager(
            platform_root=platform,
            environment_file=environment,
            release_root=release_root,
        )
    )
    state = host._current()
    if not state or host.pending.exists():
        raise ReleaseError("no stable Harbor release for backup")
    doc = host._known(state)
    host._match_env(doc)
    if host._revision() != doc["schema_revision"]:
        raise ReleaseError("backup database revision does not match release")
    folder = host._cache(doc["digest"])
    return {
        "digest": doc["digest"],
        "git_sha": doc["git_sha"],
        "schema_revision": doc["schema_revision"],
        "project": host.project,
        "descriptor": private_file(folder / "descriptor.json").decode(),
        "manifest": private_file(folder / "manifest.json").decode(),
    }
