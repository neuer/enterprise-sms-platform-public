#!/usr/bin/env python3
"""单机备份与恢复演练生命周期管理器：承载 backup / drill / status / backup-status。"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from restore_drill import (  # noqa: E402
    BACKUP_PASSPHRASE_GENERATION_ID_FILE,
    DEFAULT_PASSPHRASE_FILE,
    PREPRODUCTION_MARKER,
    RECOVERY_CRYPTO_GENERATION_ID_FILE,
    CommandRunner,
    RestoreConfig,
    RestoreService,
    atomic_write_json,
    fsync_directory,
    read_root_generation_id_file,
    safe_lifecycle_error_message,
    sha256_file,
    validate_passphrase_file,
    validate_snapshot_bundle,
)

DB_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
SNAPSHOT_ID_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{8,12}$")


class LifecycleError(RuntimeError):
    """单机备份或恢复生命周期异常。"""


@dataclass(frozen=True)
class LifecycleConfig:
    platform_root: Path
    environment_file: Path
    output_root: Path
    recovery_crypto_generation_id_file: Path = RECOVERY_CRYPTO_GENERATION_ID_FILE
    backup_passphrase_generation_id_file: Path = BACKUP_PASSPHRASE_GENERATION_ID_FILE
    preproduction_marker_file: Path = PREPRODUCTION_MARKER
    database: str = "sms"
    retention_days: int = 35
    minimum_snapshots: int = 2
    max_backup_seconds: int = 14400
    max_backup_age_hours: int = 24
    max_restore_age_hours: int = 192
    max_restore_seconds: int = 43200

    @classmethod
    def from_file(cls, path: Path, *, platform_root: Path) -> LifecycleConfig:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise LifecycleError("lifecycle config must be a regular non-symlink file")
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("schema_version") != 1:
            raise LifecycleError("lifecycle config schema_version must be 1")
        db_name = str(raw.get("database", "sms"))
        if not DB_NAME_RE.fullmatch(db_name):
            raise LifecycleError("lifecycle database identifier is invalid")
        rcg = raw.get("recovery_crypto_generation_id_file", RECOVERY_CRYPTO_GENERATION_ID_FILE)
        bkg = raw.get("backup_passphrase_generation_id_file", BACKUP_PASSPHRASE_GENERATION_ID_FILE)
        marker = raw.get("preproduction_marker_file", PREPRODUCTION_MARKER)
        cfg = cls(
            platform_root=platform_root,
            environment_file=Path(str(raw["environment_file"])),
            output_root=Path(str(raw["output_root"])),
            recovery_crypto_generation_id_file=Path(str(rcg)),
            backup_passphrase_generation_id_file=Path(str(bkg)),
            preproduction_marker_file=Path(str(marker)),
            database=db_name,
            retention_days=int(raw.get("retention_days", 35)),
            minimum_snapshots=int(raw.get("minimum_snapshots", 2)),
            max_backup_seconds=int(raw.get("max_backup_seconds", 14400)),
            max_backup_age_hours=int(raw.get("max_backup_age_hours", 24)),
            max_restore_age_hours=int(raw.get("max_restore_age_hours", 192)),
            max_restore_seconds=int(raw.get("max_restore_seconds", 43200)),
        )
        if cfg.retention_days < 1 or cfg.minimum_snapshots < 1 or cfg.max_backup_seconds < 1:
            raise LifecycleError("lifecycle numeric thresholds must be positive")
        return cfg


def _write_0600_bytes(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(fd, data)
        os.fchmod(fd, 0o600)
        os.fsync(fd)
    finally:
        os.close(fd)


class LifecycleManager:
    """管理本地加密 PostgreSQL 快照、状态账本与隔离演练记录。"""

    def __init__(
        self,
        config: LifecycleConfig,
        *,
        passphrase_file: Path,
        runner: CommandRunner | None = None,
        allow_current_owner: bool = False,
    ) -> None:
        self.config = config
        self.passphrase_file = passphrase_file
        self.runner = runner or CommandRunner()
        self.allow_current_owner = allow_current_owner
        self.snapshots_dir = config.output_root / "snapshots"
        self.state_path = config.output_root / "lifecycle-state.json"
        self.current_link = config.output_root / "current"

    def _owner_filter(self) -> tuple[int | None, int | None]:
        if self.allow_current_owner:
            return None, None
        return (0, 0) if os.geteuid() == 0 else (os.geteuid(), os.getegid())

    def _compose_cmd(self, *args: str) -> list[str]:
        return [str(self.config.platform_root / "deploy" / "sms-compose"), *args]

    def _load_state(self) -> dict[str, object]:
        if not self.state_path.exists():
            return {
                "schema_version": 1,
                "snapshots": {},
                "latest_backup": None,
                "latest_restore": None,
            }
        raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise LifecycleError("lifecycle-state.json is corrupted")
        raw.setdefault("snapshots", {})
        return raw

    def _prune_expired(self, state: dict[str, object], now: datetime) -> list[str]:
        snaps = state.get("snapshots")
        if not isinstance(snaps, dict):
            return []
        present = [sid for sid in snaps if (self.snapshots_dir / sid).is_dir()]
        cutoff = now - timedelta(days=self.config.retention_days)
        removed: list[str] = []
        for idx, sid in enumerate(sorted(present, reverse=True)):
            meta = snaps.get(sid)
            if (
                idx < self.config.minimum_snapshots
                or not isinstance(meta, dict)
                or not meta.get("integrity_verified")
            ):
                continue
            created = datetime.fromisoformat(str(meta.get("created_at", "")).replace("Z", "+00:00"))
            if created < cutoff:
                shutil.rmtree(self.snapshots_dir / sid, ignore_errors=False)
                snaps.pop(sid, None)
                removed.append(sid)
        return removed

    def backup(self) -> dict[str, object]:
        started = time.monotonic()
        uid, gid = self._owner_filter()
        validate_passphrase_file(self.passphrase_file, expected_uid=uid, expected_gid=gid)
        rcg = read_root_generation_id_file(
            self.config.recovery_crypto_generation_id_file, expected_uid=uid, expected_gid=gid
        )
        bkg = read_root_generation_id_file(
            self.config.backup_passphrase_generation_id_file, expected_uid=uid, expected_gid=gid
        )
        for d in (self.config.output_root, self.snapshots_dir, self.config.output_root / "reports"):
            d.mkdir(parents=True, mode=0o700, exist_ok=True)
            os.chmod(d, 0o700)

        git_bin, ssl_bin = shutil.which("git") or "git", shutil.which("openssl") or "openssl"
        commit = self.runner.run(
            [git_bin, "-C", str(self.config.platform_root), "rev-parse", "HEAD"],
            timeout_seconds=30.0,
        ).strip()
        identity = None
        if (self.config.environment_file.parent / "harbor-project").exists():
            from harbor_release import snapshot_identity
            from release_manager import DEFAULT_RELEASE_ROOT

            identity = snapshot_identity(
                self.config.environment_file, self.config.platform_root, DEFAULT_RELEASE_ROOT,
            )
        now = datetime.now(UTC)
        snap_id = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{commit[:12]}"
        snap_dir = self.snapshots_dir / snap_id
        snap_dir.mkdir(mode=0o700, exist_ok=False)
        os.chmod(snap_dir, 0o700)

        db_path = snap_dir / f"{self.config.database}.dump.enc"
        repo_path, env_path = snap_dir / "repository.bundle", snap_dir / "environment.enc"
        enc = [
            ssl_bin, "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "600000",
            "-salt", "-pass", f"file:{self.passphrase_file}",
        ]
        try:
            dump_cmd = self._compose_cmd("db-lifecycle", "pg-dump", self.config.database)
            self.runner.pipeline_to_file(
                dump_cmd, enc, db_path, timeout_seconds=self.config.max_backup_seconds
            )
            bundle_cmd = [
                git_bin, "-C", str(self.config.platform_root),
                "bundle", "create", str(repo_path), "HEAD",
            ]
            self.runner.run(bundle_cmd, timeout_seconds=120.0)
            os.chmod(repo_path, 0o600)
            self.runner.pipeline_to_file(["cat", str(self.config.environment_file)], enc, env_path)

            files_meta: dict[str, dict[str, object]] = {}
            for role, path in (
                ("database", db_path), ("repository_archive", repo_path), ("environment", env_path)
            ):
                digest, size = sha256_file(path)
                files_meta[role] = {"name": path.name, "sha256": digest, "size_bytes": size}

            manifest_path = snap_dir / "manifest.json"
            manifest: dict[str, object] = {
                "backup_passphrase_generation_id": bkg,
                "created_at": now.isoformat().replace("+00:00", "Z"),
                "database": self.config.database, "files": files_meta, "git_commit": commit,
                "recovery_crypto_generation_id": rcg, "schema_version": 1,
                "secrets_included": False, "snapshot_id": snap_id,
            }
            if identity:
                manifest.update(schema_version=2, release=identity)
            atomic_write_json(manifest_path, manifest, mode=0o600)
            m_sha, _ = sha256_file(manifest_path)
            sums = [f"{m_sha}  manifest.json"] + [
                f"{files_meta[r]['sha256']}  {files_meta[r]['name']}" for r in files_meta
            ]
            _write_0600_bytes(snap_dir / "SHA256SUMS", ("\n".join(sorted(sums)) + "\n").encode())
            fsync_directory(snap_dir)
            validate_snapshot_bundle(db_path, manifest_path, expected_uid=uid, expected_gid=gid)
        except Exception:
            shutil.rmtree(snap_dir, ignore_errors=True)
            raise

        tmp_link = self.config.output_root / f".current-{snap_id}"
        tmp_link.unlink(missing_ok=True)
        os.symlink(Path("snapshots") / snap_id, tmp_link)
        os.replace(tmp_link, self.current_link)
        fsync_directory(self.config.output_root)

        state = self._load_state()
        snaps = state["snapshots"]
        assert isinstance(snaps, dict)
        elapsed = round(time.monotonic() - started, 3)
        snaps[snap_id] = {
            "available": False, "commit_phase": "ledger_committed",
            "created_at": manifest["created_at"],
            "database_sha256": files_meta["database"]["sha256"],
            "duration_seconds": elapsed, "integrity_verified": True, "manifest_sha256": m_sha,
            "restore_verified": False, "snapshot_id": snap_id,
        }
        if identity:
            snaps[snap_id]["release_digest"] = identity["digest"]
        state["commit_phase"], state["latest_backup"] = "ledger_committed", snaps[snap_id]
        pruned = self._prune_expired(state, now)
        atomic_write_json(self.state_path, state, mode=0o600)
        return {
            "commit_phase": "ledger_committed", "duration_seconds": elapsed,
            "event": "lifecycle_backup_completed", "pruned_snapshots": pruned,
            "snapshot_id": snap_id, "status": "succeeded",
        }

    def drill(self) -> dict[str, object]:
        state, cfg = self._load_state(), self.config
        latest = state.get("latest_backup")
        if not isinstance(latest, dict) or not isinstance(latest.get("snapshot_id"), str):
            raise LifecycleError("no verified backup snapshot recorded for restore drill")
        snap_id = str(latest["snapshot_id"])
        snap_dir = self.snapshots_dir / snap_id
        report_path = cfg.output_root / "reports" / f"restore-{snap_id}.json"
        uid, gid = self._owner_filter()
        rcfg = RestoreConfig(
            cfg.platform_root, cfg.environment_file, snap_dir / f"{cfg.database}.dump.enc",
            snap_dir / "manifest.json", self.passphrase_file,
            cfg.recovery_crypto_generation_id_file, cfg.backup_passphrase_generation_id_file,
            cfg.preproduction_marker_file, report_path, None, cfg.max_restore_seconds, uid, gid,
        )
        res = RestoreService(rcfg, runner=self.runner).execute()
        now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        snaps = state.get("snapshots")
        if isinstance(snaps, dict) and isinstance(snaps.get(snap_id), dict):
            snaps[snap_id].update(restore_verified=True, available=True, last_restore_at=now_iso)
        state["latest_restore"] = {
            "alembic_version": res.alembic_version, "completed_at": now_iso,
            "duration_seconds": res.duration_seconds, "report_path": str(report_path),
            "snapshot_id": snap_id, "status": "verified",
        }
        atomic_write_json(self.state_path, state, mode=0o600)
        return {
            "event": "lifecycle_restore_drill_completed", "report_path": str(report_path),
            "snapshot_id": snap_id, "status": "verified",
        }

    def status(self, *, require_restore: bool = True) -> tuple[int, dict[str, object]]:
        state = self._load_state()
        latest, issues, now = state.get("latest_backup"), list[str](), datetime.now(UTC)
        uid, gid = self._owner_filter()
        if not isinstance(latest, dict) or not isinstance(latest.get("snapshot_id"), str):
            issues.append("missing_backup")
        else:
            snap_id = str(latest["snapshot_id"])
            if not SNAPSHOT_ID_RE.fullmatch(snap_id):
                issues.append("invalid_snapshot_id")
            snap_dir = self.snapshots_dir / snap_id
            try:
                manifest, digest, _ = validate_snapshot_bundle(
                    snap_dir / f"{self.config.database}.dump.enc", snap_dir / "manifest.json",
                    expected_uid=uid, expected_gid=gid,
                )
                identity = manifest.get("release")
                if isinstance(identity, dict) and (
                    latest.get("release_digest") != identity["digest"]
                    or latest.get("manifest_sha256") != digest
                    or latest.get("created_at") != manifest["created_at"]
                ):
                    issues.append("backup_release_mismatch")
                if identity is None and "release_digest" in latest:
                    issues.append("backup_release_missing")
            except Exception:
                issues.append("backup_integrity_failed")
            created_dt = datetime.fromisoformat(str(latest["created_at"]).replace("Z", "+00:00"))
            if (now - created_dt).total_seconds() / 3600.0 > self.config.max_backup_age_hours:
                issues.append("backup_rpo_exceeded")

        if require_restore:
            rmeta = state.get("latest_restore")
            if not isinstance(rmeta, dict) or rmeta.get("status") != "verified":
                issues.append("missing_restore_drill")
            else:
                rdt = datetime.fromisoformat(str(rmeta["completed_at"]).replace("Z", "+00:00"))
                if (now - rdt).total_seconds() / 3600.0 > self.config.max_restore_age_hours:
                    issues.append("restore_drill_stale")

        ok = not issues
        return (0 if ok else 2), {
            "commit_phase": state.get("commit_phase"), "event": "lifecycle_status",
            "issues": issues, "latest_backup": latest,
            "latest_restore": state.get("latest_restore"),
            "mode": "status" if require_restore else "backup-status",
            "status": "healthy" if ok else "degraded",
        }


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "operation", choices=("backup", "drill", "restore-drill", "status", "backup-status")
    )
    root_def = Path(__file__).resolve().parents[2]
    p.add_argument("--root", "--platform-root", dest="platform_root", type=Path, default=root_def)
    cfg_def = Path(os.environ.get("SMS_LIFECYCLE_CONFIG", "/etc/sms-platform/lifecycle.json"))
    pw_def = Path(os.environ.get("BACKUP_PASSPHRASE_FILE", str(DEFAULT_PASSPHRASE_FILE)))
    p.add_argument("--config", type=Path, default=cfg_def)
    p.add_argument("--passphrase-file", type=Path, default=pw_def)
    p.add_argument("--allow-current-owner", action="store_true")
    args = p.parse_args(argv)
    try:
        cfg = LifecycleConfig.from_file(args.config, platform_root=args.platform_root)
        mgr = LifecycleManager(
            cfg, passphrase_file=args.passphrase_file, allow_current_owner=args.allow_current_owner
        )
        if args.operation == "backup":
            code, payload = 0, mgr.backup()
        elif args.operation in {"drill", "restore-drill"}:
            code, payload = 0, mgr.drill()
        else:
            code, payload = mgr.status(require_restore=(args.operation == "status"))
    except Exception as exc:
        err = {
            "error": safe_lifecycle_error_message(exc, extra_safe_types=(LifecycleError,)),
            "error_type": type(exc).__name__,
            "event": "lifecycle_alert",
            "operation": args.operation,
            "status": "failed",
        }
        print(json.dumps(err, ensure_ascii=False, sort_keys=True))
        return 1
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
