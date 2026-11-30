"""备份目录、current 软链、孤儿快照与持久化账本的可重入收敛 Mixin。"""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from failover_common import fsync_directory
from lifecycle_manager_contracts import (
    COMMIT_PHASE_ORDER,
    ORPHAN_TTL,
    SNAPSHOT_ID,
    LifecycleConfig,
    SnapshotEvidence,
    _aware_datetime,
    _lm_attr,
)
from lifecycle_manager_state import _LifecycleStateMixin


class _LifecycleReconcileMixin(_LifecycleStateMixin):
    """负责快照保留裁剪、current 原子切换、孤儿隔离与目录账本收敛。"""

    def _prune(
        self,
        config: LifecycleConfig,
        state: dict[str, Any],
        now: datetime,
    ) -> list[str]:
        cutoff = now - timedelta(days=config.retention_days)
        snapshots: dict[str, Any] = state["snapshots"]
        current_link = config.output_root / "current"
        current_id: str | None = None
        if current_link.is_symlink():
            target = current_link.readlink()
            if (
                len(target.parts) == 2
                and target.parts[0] == "snapshots"
                and SNAPSHOT_ID.fullmatch(target.parts[1]) is not None
            ):
                current_id = target.parts[1]
        ordered = sorted(
            snapshots,
            key=lambda item: _aware_datetime(
                snapshots[item].get("created_at"), "snapshot state creation time"
            ),
        )
        removed: list[str] = []
        for snapshot_id in ordered:
            if len(snapshots) - len(removed) <= config.minimum_snapshots:
                break
            created_at = _aware_datetime(
                snapshots[snapshot_id].get("created_at"),
                "snapshot state creation time",
            )
            if created_at >= cutoff or snapshot_id == current_id:
                continue
            snapshot_path = self._snapshot_path(config, snapshot_id)
            shutil.rmtree(snapshot_path)
            removed.append(snapshot_id)
        for snapshot_id in removed:
            snapshots.pop(snapshot_id)
        state["retention"] = {
            "checked_at": now.isoformat(),
            "boundary": cutoff.isoformat(),
            "retention_days": config.retention_days,
            "minimum_snapshots": config.minimum_snapshots,
            "removed_count": len(removed),
            "retained_count": len(snapshots),
        }
        return removed

    def _current_snapshot_id(self, config: LifecycleConfig) -> str | None:
        current_link = config.output_root / "current"
        if not current_link.is_symlink():
            return None
        target = current_link.readlink()
        if (
            len(target.parts) == 2
            and target.parts[0] == "snapshots"
            and SNAPSHOT_ID.fullmatch(target.parts[1]) is not None
        ):
            return target.parts[1]
        return None

    def _latest_ledger_snapshot_id(self, state: Mapping[str, Any]) -> str | None:
        snapshots = state.get("snapshots")
        if not isinstance(snapshots, dict) or not snapshots:
            return None
        ranked: list[tuple[datetime, str]] = []
        for snapshot_id, item in snapshots.items():
            if not isinstance(item, dict) or item.get("integrity_verified") is not True:
                continue
            if item.get("commit_phase") not in {None, "ledger_committed"}:
                continue
            try:
                created = _aware_datetime(
                    item.get("created_at"), "snapshot state creation time"
                )
            except ValueError:
                continue
            ranked.append((created, snapshot_id))
        if not ranked:
            return None
        ranked.sort()
        return ranked[-1][1]

    def _retarget_current(
        self, config: LifecycleConfig, snapshot_id: str | None
    ) -> None:
        sync_dir = _lm_attr("fsync_directory", fsync_directory)
        current = config.output_root / "current"
        next_link = config.output_root / ".current.next"
        next_link.unlink(missing_ok=True)
        if snapshot_id is None:
            current.unlink(missing_ok=True)
            sync_dir(config.output_root)
            return
        next_link.symlink_to(Path("snapshots") / snapshot_id)
        os.replace(next_link, current)
        sync_dir(config.output_root)

    def _isolate_snapshot(self, config: LifecycleConfig, snapshot_id: str) -> None:
        sync_dir = _lm_attr("fsync_directory", fsync_directory)
        source = config.output_root / "snapshots" / snapshot_id
        if not source.exists():
            return
        orphans = config.output_root / "orphans"
        orphans.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination = orphans / snapshot_id
        if destination.exists():
            shutil.rmtree(destination, ignore_errors=True)
        shutil.move(str(source), str(destination))
        sync_dir(orphans)
        sync_dir(source.parent)

    def _cleanup_stale_incoming(self, config: LifecycleConfig, now: datetime) -> None:
        sync_dir = _lm_attr("fsync_directory", fsync_directory)
        incoming = config.output_root / ".incoming"
        if not incoming.is_dir() or incoming.is_symlink():
            return
        for child in incoming.iterdir():
            try:
                age = now.timestamp() - child.stat().st_mtime
            except OSError:
                continue
            if age > config.max_backup_seconds:
                shutil.rmtree(child, ignore_errors=True)
        if incoming.is_dir():
            sync_dir(incoming)

    def _prune_orphans(self, config: LifecycleConfig, now: datetime) -> None:
        sync_dir = _lm_attr("fsync_directory", fsync_directory)
        orphans = config.output_root / "orphans"
        if not orphans.is_dir() or orphans.is_symlink():
            return
        for child in orphans.iterdir():
            try:
                age = now.timestamp() - child.stat().st_mtime
            except OSError:
                continue
            if age > ORPHAN_TTL.total_seconds():
                shutil.rmtree(child, ignore_errors=True)
        if orphans.is_dir():
            sync_dir(orphans)

    def _phase_rank(self, phase: object) -> int:
        if not isinstance(phase, str):
            return 0
        try:
            return COMMIT_PHASE_ORDER.index(phase) + 1
        except ValueError:
            return 0

    def _can_advance_phase(self, current: object, target: str) -> bool:
        return self._phase_rank(current) <= self._phase_rank(target)

    def _register_snapshot_published(
        self, state: dict[str, Any], snapshot_id: str
    ) -> bool:
        existing = state["snapshots"].get(snapshot_id)
        current_phase = (
            existing.get("commit_phase") if isinstance(existing, dict) else None
        )
        if not self._can_advance_phase(current_phase, "snapshot_published"):
            return False
        if isinstance(existing, dict) and current_phase == "snapshot_published":
            return False
        state["snapshots"][snapshot_id] = {
            "created_at": self._now().isoformat(),
            "integrity_verified": False,
            "restore_verified": False,
            "available": False,
            "manifest_sha256": None,
            "database_sha256": None,
            "recovery_crypto_generation_id": None,
            "backup_passphrase_generation_id": None,
            "last_restore": None,
            "commit_phase": "snapshot_published",
        }
        return True

    def _promote_published_snapshot(
        self,
        config: LifecycleConfig,
        state: dict[str, Any],
        snapshot_id: str,
        *,
        as_latest: bool,
    ) -> bool:
        try:
            evidence = self._verify_snapshot(config, snapshot_id)
        except (OSError, UnicodeError, ValueError):
            return False
        existing = state["snapshots"].get(snapshot_id)
        current_phase = (
            existing.get("commit_phase") if isinstance(existing, dict) else None
        )
        if not self._can_advance_phase(current_phase, "ledger_committed"):
            return False
        self._adopt_snapshot_state(state, evidence, as_latest=as_latest)
        return True

    def _converge_last_successful(
        self, state: dict[str, Any], snapshot_id: str | None
    ) -> None:
        if snapshot_id is None:
            return
        item = state["snapshots"].get(snapshot_id)
        if (
            not isinstance(item, dict)
            or item.get("integrity_verified") is not True
            or item.get("commit_phase") not in {None, "ledger_committed"}
        ):
            return
        current = state.get("last_successful_backup")
        if isinstance(current, dict) and current.get("snapshot_id") == snapshot_id:
            return
        state["last_successful_backup"] = {
            "snapshot_id": snapshot_id,
            "completed_at": self._now().isoformat(),
            "created_at": item.get("created_at"),
            "integrity_verified": True,
            "recovery_crypto_generation_id": item.get(
                "recovery_crypto_generation_id"
            ),
            "backup_passphrase_generation_id": item.get(
                "backup_passphrase_generation_id"
            ),
        }

    def _adopt_snapshot_state(
        self,
        state: dict[str, Any],
        evidence: SnapshotEvidence,
        *,
        as_latest: bool,
    ) -> None:
        state["snapshots"][evidence.snapshot_id] = {
            "created_at": evidence.created_at.isoformat(),
            "integrity_verified": True,
            "restore_verified": False,
            "available": False,
            "manifest_sha256": evidence.manifest_sha256,
            "database_sha256": evidence.database_sha256,
            "recovery_crypto_generation_id": evidence.recovery_crypto_generation_id,
            "backup_passphrase_generation_id": evidence.backup_passphrase_generation_id,
            "last_restore": None,
            "commit_phase": "ledger_committed",
        }
        if as_latest:
            state["last_successful_backup"] = {
                "snapshot_id": evidence.snapshot_id,
                "completed_at": self._now().isoformat(),
                "created_at": evidence.created_at.isoformat(),
                "integrity_verified": True,
                "recovery_crypto_generation_id": evidence.recovery_crypto_generation_id,
                "backup_passphrase_generation_id": evidence.backup_passphrase_generation_id,
            }

    def _reconcile_directory_ledger(
        self,
        config: LifecycleConfig,
        *,
        adopt_id: str | None = None,
    ) -> None:
        """目录、current 与账本的唯一可重入收敛：采用、隔离或回退。"""

        state = self._load_state(config)
        now = self._now()
        mutated = False
        snapshots_root = config.output_root / "snapshots"
        current_id = self._current_snapshot_id(config)
        on_disk: list[str] = []
        if snapshots_root.is_dir() and not snapshots_root.is_symlink():
            on_disk = [
                child.name
                for child in snapshots_root.iterdir()
                if child.is_dir()
                and not child.is_symlink()
                and SNAPSHOT_ID.fullmatch(child.name) is not None
            ]
        ledger = state["snapshots"]
        for snapshot_id in on_disk:
            item = ledger.get(snapshot_id)
            if isinstance(item, dict):
                phase = item.get("commit_phase")
                if (
                    phase == "snapshot_published"
                    or item.get("integrity_verified") is not True
                ):
                    if self._promote_published_snapshot(
                        config, state, snapshot_id, as_latest=snapshot_id == current_id
                    ):
                        mutated = True
                        continue
                    if snapshot_id == adopt_id:
                        continue
                    self._isolate_snapshot(config, snapshot_id)
                    mutated = True
                    if current_id == snapshot_id:
                        current_id = None
                continue
            should_adopt = snapshot_id in {adopt_id, current_id}
            if should_adopt:
                if self._promote_published_snapshot(
                    config, state, snapshot_id, as_latest=snapshot_id == current_id
                ):
                    mutated = True
                    continue
                if snapshot_id == adopt_id:
                    continue
            self._isolate_snapshot(config, snapshot_id)
            mutated = True
            if current_id == snapshot_id:
                current_id = None
        for snapshot_id, item in ledger.items():
            path = snapshots_root / snapshot_id
            if path.is_dir() or not isinstance(item, dict):
                continue
            item["available"] = False
            item["integrity_verified"] = False
            mutated = True
        live_current = self._current_snapshot_id(config)
        if live_current is None or not (snapshots_root / live_current).is_dir():
            latest = self._latest_ledger_snapshot_id(state)
            self._retarget_current(config, latest)
            self._converge_last_successful(state, latest)
            mutated = True
        else:
            before = state.get("last_successful_backup")
            self._converge_last_successful(state, live_current)
            if state.get("last_successful_backup") is not before:
                mutated = True
        self._cleanup_stale_incoming(config, now)
        self._prune_orphans(config, now)
        if mutated:
            self._save_state(config, state)
