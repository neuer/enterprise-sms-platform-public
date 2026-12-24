#!/usr/bin/env python3
"""单机四镜像原子发布管理器：支持 bootstrap / prepare / activate / rollback / status。"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import stat
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

RELEASE_ID_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]{0,62}[A-Za-z0-9])?$")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
IMAGE_DIGEST_RE = re.compile(r"^[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}$")
DEFAULT_RELEASE_ROOT = Path("/var/lib/sms-platform/releases")
DEFAULT_READYZ_URL = "http://127.0.0.1:8000/readyz"
COMPOSE_WEB_READYZ_URL = "compose://web/readyz"
COMPOSE_PROBE_TIMEOUT_S = 10.0
IMAGE_ENV_MAP = {
    "api": "SMS_API_IMAGE", "web": "SMS_WEB_IMAGE",
    "postgres": "SMS_POSTGRES_IMAGE", "redis": "SMS_REDIS_IMAGE",
}
MANAGED_SERVICES: tuple[str, ...] = (
    "postgres", "redis", "redis-auth", "redis-control", "api",
    "worker-realtime", "worker-report", "worker-bulk", "worker-callback",
    "outbox-dispatcher", "beat", "web",
)


def services_for(revision: str) -> tuple[str, ...]:
    """既有发布逐一核对旧服务。新头额外核对唯一通道消费者。"""
    if revision == "0004_qingluan_v2_foundation":
        return (*MANAGED_SERVICES, "worker-channel")
    return MANAGED_SERVICES


class ReleaseState(StrEnum):
    PREPARED = "prepared"
    ACTIVATING = "activating"
    SUCCEEDED = "succeeded"
    ROLLING_BACK = "rolling_back"
    ROLLED_BACK = "rolled_back"
    FAILED = "failed"


ALLOWED_TRANSITIONS: dict[ReleaseState, frozenset[ReleaseState]] = {
    ReleaseState.PREPARED: frozenset({ReleaseState.ACTIVATING}),
    ReleaseState.ACTIVATING: frozenset(
        {ReleaseState.SUCCEEDED, ReleaseState.ROLLING_BACK, ReleaseState.FAILED}
    ),
    ReleaseState.ROLLING_BACK: frozenset({ReleaseState.ROLLED_BACK, ReleaseState.FAILED}),
    ReleaseState.SUCCEEDED: frozenset({ReleaseState.ACTIVATING}),
    ReleaseState.ROLLED_BACK: frozenset({ReleaseState.ACTIVATING}),
    ReleaseState.FAILED: frozenset(),
}


class ReleaseError(RuntimeError):
    """单机发布契约校验、切换或回滚异常。"""


def transition_release_state(
    current: ReleaseState,
    target: ReleaseState,
    *,
    allow_empty_host_retry: bool = False,
) -> ReleaseState:
    if (
        allow_empty_host_retry
        and current == ReleaseState.FAILED
        and target in {ReleaseState.PREPARED, ReleaseState.ACTIVATING}
    ):
        return target
    if target not in ALLOWED_TRANSITIONS[current]:
        raise ReleaseError(f"illegal release state transition: {current} -> {target}")
    return target


def _atomic_write(path: Path, raw: bytes, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    tmp = path.parent / f".tmp-{path.name}-{secrets.token_hex(8)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(raw)
        os.fchmod(fd, mode)
        os.fsync(fd)
    except Exception:
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
    os.close(fd)
    os.replace(tmp, path)
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _atomic_write_json(path: Path, payload: Mapping[str, object]) -> None:
    raw = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    _atomic_write(path, raw.encode())


def validate_manifest(manifest_path: Path) -> dict[str, object]:
    try:
        st = os.lstat(manifest_path)
    except OSError as exc:
        raise ReleaseError("manifest file is missing") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ReleaseError("manifest must be a regular non-symlink file")
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ReleaseError("manifest must be a JSON object")
    rel_id, git_sha = raw.get("release_id"), raw.get("git_sha")
    if not isinstance(rel_id, str) or ".." in rel_id or not RELEASE_ID_RE.fullmatch(rel_id):
        raise ReleaseError("manifest release_id is invalid")
    if not isinstance(git_sha, str) or not HEX40_RE.fullmatch(git_sha):
        raise ReleaseError("manifest git_sha must be 40 lowercase hex chars")
    images_raw = raw.get("images")
    if not isinstance(images_raw, dict) or set(images_raw) != set(IMAGE_ENV_MAP):
        raise ReleaseError("manifest images must declare exact api, web, postgres, redis entries")
    normalized: dict[str, str] = {}
    for role in IMAGE_ENV_MAP:
        entry = images_raw[role]
        ref = entry.get("ref") if isinstance(entry, dict) else entry
        if not isinstance(ref, str) or not IMAGE_DIGEST_RE.fullmatch(ref):
            raise ReleaseError(f"manifest image {role} must be pinned with @sha256:<64-hex>")
        normalized[role] = ref
    return {
        "app_version": str(raw.get("app_version", "")), "git_sha": git_sha,
        "images": normalized,
        "managed_services": list(services_for(str(raw.get("schema_revision", "")))),
        "release_id": rel_id, "schema_revision": str(raw.get("schema_revision", "")),
    }


def _default_probe(url: str, timeout_s: float = 3.0) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(url, method="GET"), timeout=timeout_s) as resp:  # noqa: S310
            return int(resp.status) == 200
    except (OSError, urllib.error.URLError, ValueError):
        return False


_WRAPPER_PRIVATE_ENV_VARS: tuple[str, ...] = (
    "SMS_INTERNAL_PLATFORM_ENV_FILE",
    "SMS_AUTH_POLICY_DIR",
    "SMS_SECURITY_REPORT_CONTROL_DIR",
    "SMS_SECURITY_REPORT_CONFIG_DIR",
    "SMS_SECURITY_REPORT_NGINX_DIR",
    "SMS_RELEASE_READYZ_URL",
)


def _sanitized_child_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _WRAPPER_PRIVATE_ENV_VARS}


def _default_compose_runner(cmd: Sequence[str]) -> None:
    lock_fd = os.environ.get("SMS_LIFECYCLE_LOCK_FD", "")
    pass_fds = (int(lock_fd),) if lock_fd.isdigit() else ()
    probe_timeout = COMPOSE_PROBE_TIMEOUT_S if (cmd and cmd[-1] == "probe-web-readyz") else None
    try:
        proc = subprocess.run(
            list(cmd),
            check=False,
            capture_output=True,
            text=True,
            env=_sanitized_child_env(),
            pass_fds=pass_fds,
            timeout=probe_timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise ReleaseError(f"compose timed out after {probe_timeout}s: {' '.join(cmd)}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise ReleaseError(f"compose failed ({proc.returncode}): {detail}")


class ReleaseManager:
    """维护单机版本目录与 current.json 指针，执行迁移、切换、就绪探针与自动回退。"""

    def __init__(
        self, *, platform_root: Path, environment_file: Path,
        release_root: Path = DEFAULT_RELEASE_ROOT, mode: str = "production",
        readyz_url: str = DEFAULT_READYZ_URL,
        readyz_attempts: int = 45, readyz_interval_s: float = 1.0,
        probe_workers: bool | None = None,
        compose_runner: Callable[[Sequence[str]], None] | None = None,
        probe_fn: Callable[[str], bool] | None = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.platform_root, self.environment_file = platform_root, environment_file
        self.release_root, self.mode, self.readyz_url = release_root, mode, readyz_url
        self.readyz_attempts = max(1, readyz_attempts)
        self.readyz_interval_s = max(0.0, readyz_interval_s)
        self.probe_workers = (mode == "production") if probe_workers is None else probe_workers
        self.compose_runner = compose_runner or _default_compose_runner
        self._custom_probe = probe_fn is not None
        self.probe_fn = probe_fn or _default_probe
        self.sleeper = sleeper
        self.versions_dir = release_root / "versions"
        self.current_path = release_root / "current.json"
        self.previous_path = release_root / "previous.json"

    def _version_dir(self, release_id: str) -> Path:
        if ".." in release_id or not RELEASE_ID_RE.fullmatch(release_id):
            raise ReleaseError("invalid release_id")
        return self.versions_dir / release_id

    def _read_json(self, path: Path) -> dict[str, object] | None:
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ReleaseError(f"corrupted release metadata: {path.name}")
        return data

    def _write_state(
        self, release_id: str, manifest: Mapping[str, object], state: ReleaseState, note: str = ""
    ) -> dict[str, object]:
        vdir = self._version_dir(release_id)
        existing = self._read_json(vdir / "state.json")
        if existing is not None and existing.get("state") != state.value:
            transition_release_state(
                ReleaseState(str(existing["state"])),
                state,
                allow_empty_host_retry=not self.current_path.exists(),
            )
        now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        record: dict[str, object] = {
            "git_sha": manifest["git_sha"], "images": manifest["images"], "mode": self.mode,
            "note": note, "release_id": release_id, "state": state.value,
            "updated_at": now_iso,
        }
        if state == ReleaseState.SUCCEEDED:
            record["succeeded_at"] = now_iso
        elif existing is not None and isinstance(existing.get("succeeded_at"), str):
            record["succeeded_at"] = existing["succeeded_at"]
        _atomic_write_json(vdir / "state.json", record)
        return record

    def _update_env_images(self, images: Mapping[str, str]) -> bytes | None:
        prev = self.environment_file.read_bytes() if self.environment_file.exists() else None
        lines = prev.decode("utf-8").splitlines() if prev else []
        targets = {IMAGE_ENV_MAP[r]: ref for r, ref in images.items()}
        seen, out = set[str](), list[str]()
        for line in lines:
            key, sep, _ = line.partition("=")
            k = key.strip()
            if sep and k in targets:
                if k not in seen:
                    out.append(f"{k}={targets[k]}")
                    seen.add(k)
            else:
                out.append(line)
        out.extend(f"{k}={ref}" for k, ref in targets.items() if k not in seen)
        _atomic_write(self.environment_file, ("\n".join(out) + "\n").encode("utf-8"))
        return prev

    def _roll_primary(self, ref: str) -> None:
        """只替换已从 Nginx 排空的 API。失败保留当前候选，交发布日志恢复。"""
        if self.mode != "production" or not re.fullmatch(
            r"[a-z0-9._:/-]+@sha256:[a-f0-9]{64}", ref
        ):
            raise ReleaseError("invalid rolling image")
        self._update_env_images({"api": ref})
        self._compose("up", "-d", "--no-deps", "api")

    def _compose(self, *args: str) -> None:
        self.compose_runner([str(self.platform_root / "deploy" / "sms-compose"), *args])

    def _probe_readyz_once(self) -> bool:
        if self.readyz_url == COMPOSE_WEB_READYZ_URL and not self._custom_probe:
            try:
                self._compose("probe-web-readyz")
            except (ReleaseError, subprocess.TimeoutExpired):
                return False
            return True
        return self.probe_fn(self.readyz_url)

    def _wait_readyz(self) -> None:
        for attempt in range(self.readyz_attempts):
            if self._probe_readyz_once():
                return
            if attempt + 1 < self.readyz_attempts:
                self.sleeper(self.readyz_interval_s)
        raise ReleaseError(f"readyz probe failed after {self.readyz_attempts} attempts")

    def _verify_runtime_health(self) -> None:
        self._wait_readyz()
        if self.probe_workers:
            self._compose("probe-workers")

    def prepare(self, manifest_path: Path) -> dict[str, object]:
        manifest = validate_manifest(manifest_path)
        rel_id = str(manifest["release_id"])
        vdir = self._version_dir(rel_id)
        existing = self._read_json(vdir / "state.json")
        if existing is not None:
            same = self._read_json(vdir / "manifest.json") == manifest
            existing_state = existing.get("state")
            if same and existing_state == ReleaseState.PREPARED.value:
                return existing
            if (
                same
                and existing_state == ReleaseState.FAILED.value
                and not self.current_path.exists()
            ):
                return self._write_state(rel_id, manifest, ReleaseState.PREPARED)
            raise ReleaseError(f"release {rel_id} already exists and cannot be overwritten")
        _atomic_write_json(vdir / "manifest.json", manifest)
        return self._write_state(rel_id, manifest, ReleaseState.PREPARED)

    def activate(self, release_id: str) -> dict[str, object]:
        vdir = self._version_dir(release_id)
        manifest = self._read_json(vdir / "manifest.json")
        images_obj = None if manifest is None else manifest.get("images")
        if manifest is None or not isinstance(images_obj, dict):
            raise ReleaseError(f"release {release_id} is not prepared")
        current = self._read_json(self.current_path)
        self._write_state(release_id, manifest, ReleaseState.ACTIVATING)
        prior_env = self._update_env_images({str(k): str(v) for k, v in images_obj.items()})
        try:
            self._compose("run", "--rm", "migrate")
            self._compose("up", "-d", "--remove-orphans")
            self._verify_runtime_health()
        except Exception as err:
            current_images = None if current is None else current.get("images")
            if current is not None and isinstance(current_images, dict):
                self._write_state(release_id, manifest, ReleaseState.ROLLING_BACK, str(err))
                try:
                    if prior_env is not None:
                        _atomic_write(self.environment_file, prior_env)
                    else:
                        prev_imgs = {str(k): str(v) for k, v in current_images.items()}
                        self._update_env_images(prev_imgs)
                    self._compose("up", "-d", "--remove-orphans")
                    self._verify_runtime_health()
                    prev_id = str(current["release_id"])
                    _atomic_write_json(self.current_path, current)
                    if prev_id == release_id:
                        _atomic_write_json(self._version_dir(prev_id) / "state.json", current)
                    else:
                        self._write_state(release_id, manifest, ReleaseState.ROLLED_BACK, str(err))
                except Exception as rb_err:
                    self._write_state(release_id, manifest, ReleaseState.FAILED, str(rb_err))
                    msg = f"activation failed ({err}) and rollback failed ({rb_err})"
                    raise ReleaseError(msg) from rb_err
                raise ReleaseError(f"activation failed; rolled back to {prev_id}: {err}") from err
            if prior_env is not None:
                _atomic_write(self.environment_file, prior_env)
            self._write_state(release_id, manifest, ReleaseState.FAILED, str(err))
            raise ReleaseError(f"activation failed with no previous release: {err}") from err

        if current is not None and current.get("release_id") != release_id:
            _atomic_write_json(self.previous_path, current)
        succeeded = self._write_state(release_id, manifest, ReleaseState.SUCCEEDED)
        _atomic_write_json(self.current_path, succeeded)
        return succeeded

    def bootstrap(self, manifest_path: Path, *, confirm_empty_host: bool) -> dict[str, object]:
        if not confirm_empty_host:
            raise ReleaseError("bootstrap requires --confirm-empty-host")
        if self.current_path.exists():
            raise ReleaseError("bootstrap refused: current release already exists")
        return self.activate(str(self.prepare(manifest_path)["release_id"]))

    def _is_known_good_rollback_target(
        self, target_id: str, prev: Mapping[str, object] | None
    ) -> bool:
        if (
            prev is not None
            and prev.get("release_id") == target_id
            and prev.get("state") == ReleaseState.SUCCEEDED.value
        ):
            return True
        t_state = self._read_json(self._version_dir(target_id) / "state.json")
        if t_state is None or t_state.get("state") == ReleaseState.FAILED.value:
            return False
        return (
            t_state.get("state") == ReleaseState.SUCCEEDED.value
            or isinstance(t_state.get("succeeded_at"), str)
        )

    def rollback(self, release_id: str | None = None) -> dict[str, object]:
        current = self._read_json(self.current_path)
        if current is None:
            raise ReleaseError("cannot rollback without an active current release")
        prev = self._read_json(self.previous_path)
        target_id = release_id or (str(prev["release_id"]) if prev else "")
        if not target_id or target_id == current.get("release_id"):
            raise ReleaseError("no distinct previous known-good release for rollback")
        t_manifest = self._read_json(self._version_dir(target_id) / "manifest.json")
        target_images = None if t_manifest is None else t_manifest.get("images")
        if t_manifest is None or not isinstance(target_images, dict):
            raise ReleaseError(f"rollback target {target_id} manifest is unavailable")
        if not self._is_known_good_rollback_target(target_id, prev):
            raise ReleaseError(f"rollback target {target_id} has never succeeded")

        prior_env = self._update_env_images({str(k): str(v) for k, v in target_images.items()})
        try:
            self._compose("up", "-d", "--remove-orphans")
            self._verify_runtime_health()
        except Exception as err:
            cur_id = current.get("release_id")
            try:
                if prior_env is not None:
                    _atomic_write(self.environment_file, prior_env)
                else:
                    cur_imgs = current.get("images")
                    if isinstance(cur_imgs, dict):
                        self._update_env_images({str(k): str(v) for k, v in cur_imgs.items()})
                self._compose("up", "-d", "--remove-orphans")
                self._verify_runtime_health()
            except Exception as restore_err:
                msg = (
                    f"rollback to {target_id} failed ({err}) and restoring "
                    f"{cur_id} failed ({restore_err})"
                )
                raise ReleaseError(msg) from restore_err
            raise ReleaseError(f"rollback to {target_id} failed; restored {cur_id}: {err}") from err
        now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        restored: dict[str, object] = {
            "git_sha": t_manifest["git_sha"], "images": t_manifest["images"], "mode": self.mode,
            "note": f"rolled_back_from:{current['release_id']}", "release_id": target_id,
            "state": ReleaseState.SUCCEEDED.value,
            "succeeded_at": now_iso,
            "updated_at": now_iso,
        }
        _atomic_write_json(self._version_dir(target_id) / "state.json", restored)
        _atomic_write_json(self.previous_path, current)
        _atomic_write_json(self.current_path, restored)
        return restored

    def status(self, release_id: str | None = None) -> tuple[int, dict[str, object]]:
        current, previous = self._read_json(self.current_path), self._read_json(self.previous_path)
        if release_id is not None:
            target = self._read_json(self._version_dir(release_id) / "state.json")
            if target is None:
                return 1, {
                    "current": current, "error": "release_not_found", "release_id": release_id
                }
            ok = target.get("state") in {ReleaseState.PREPARED.value, ReleaseState.SUCCEEDED.value}
            return (0 if ok else 1), {"current": current, "previous": previous, "target": target}
        if current is None:
            return 1, {"current": None, "previous": previous, "status": "uninitialized"}
        ok = current.get("state") == ReleaseState.SUCCEEDED.value
        return (0 if ok else 1), {"current": current, "previous": previous, "status": "active"}

    def start_gate(self) -> tuple[int, dict[str, object]]:
        current = self._read_json(self.current_path)
        if current is None or current.get("state") != ReleaseState.SUCCEEDED.value:
            return 1, {"reason": "no_succeeded_current_release", "status": "blocked"}
        return 0, {"release_id": current.get("release_id"), "status": "passed"}


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    root_def = Path(__file__).resolve().parents[2]
    p.add_argument("--root", "--platform-root", dest="platform_root", type=Path, default=root_def)
    p.add_argument("--environment-file", type=Path, default=None)
    p.add_argument("--release-root", type=Path, default=DEFAULT_RELEASE_ROOT)
    p.add_argument("--mode", choices=("development", "production"), default="production")
    url_def = os.environ.get("SMS_RELEASE_READYZ_URL", DEFAULT_READYZ_URL)
    p.add_argument("--readyz-url", default=url_def)
    sub = p.add_subparsers(dest="subcommand", required=True)
    p_boot = sub.add_parser("bootstrap")
    for command in (p_boot, sub.add_parser("prepare")):
        source = command.add_mutually_exclusive_group(required=True)
        source.add_argument("--manifest", type=Path)
        source.add_argument("--digest")
    p_boot.add_argument("--confirm-empty-host", action="store_true")
    for action in ("prefetch", "upgrade", "verify"):
        sub.add_parser(action).add_argument("--digest", required=True)
    sub.add_parser("recover").add_argument("--release-id")
    sub.add_parser("activate").add_argument("--release-id", required=True)
    sub.add_parser("rollback").add_argument("--release-id", default=None)
    sub.add_parser("status").add_argument("--release-id", default=None)
    sub.add_parser("start-gate").add_argument("--database-revision")

    args = p.parse_args(argv)
    mgr = ReleaseManager(
        platform_root=args.platform_root,
        environment_file=args.environment_file or (args.platform_root / ".env"),
        release_root=args.release_root, mode=args.mode, readyz_url=args.readyz_url,
    )
    smoke = False
    try:
        # 旧格式只用于开发和非生产路径的隔离 smoke。正式主机没有降级开关。
        smoke = (os.environ.get("SMS_PRODUCTION_SMOKE") == "1"
                 and args.platform_root.resolve() != Path("/opt/sms-platform")
                 and not (mgr.environment_file.parent / "harbor-project").exists())
        if (args.mode == "production" and not smoke) or args.subcommand == "verify":
            from harbor_release import execute

            code, out = execute(mgr, args)
        elif args.subcommand == "bootstrap":
            code, out = 0, mgr.bootstrap(args.manifest, confirm_empty_host=args.confirm_empty_host)
        elif args.subcommand == "prepare":
            code, out = 0, mgr.prepare(args.manifest)
        elif args.subcommand == "activate":
            code, out = 0, mgr.activate(args.release_id)
        elif args.subcommand == "rollback":
            code, out = 0, mgr.rollback(args.release_id)
        elif args.subcommand == "status":
            code, out = mgr.status(args.release_id)
        elif args.subcommand == "start-gate":
            code, out = mgr.start_gate()
        else:
            raise ReleaseError("Harbor operation requires the controlled production entry")
    except Exception as exc:
        # 不将外部进程原文、解析异常中的输入或凭据写入日志。
        safe = str(exc) if isinstance(exc, ReleaseError) else type(exc).__name__
        if (args.mode == "production" and not smoke) or args.subcommand == "verify":
            from release_contract import ReleaseError as ContractError

            safe = str(exc) if isinstance(exc, ContractError) else type(exc).__name__
        err = {"error": safe, "status": "failed"}
        print(json.dumps(err, ensure_ascii=False, sort_keys=True))
        return 1
    print(json.dumps(out, ensure_ascii=False, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
