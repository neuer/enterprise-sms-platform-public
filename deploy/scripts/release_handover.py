#!/usr/bin/python3 -IB
"""旧版四镜像到 Harbor 的单次交接。独立于两个 checkout，任何中断均不自动重放。"""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import stat
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

if __name__ == "__main__":
    if not sys.flags.isolated or not sys.dont_write_bytecode or os.geteuid() != 0:
        raise SystemExit("handover requires the isolated production entry")
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import legacy_handover as legacy
from harbor_registry import fetch, verify_pair
from harbor_release import (
    APP_SERVICES,
    DATA_SERVICES,
    HarborRelease,
    _entry_url,
    _run,
    _sync,
    verify_entry,
)
from legacy_handover import Blocked, absent, digest, document, require
from lifecycle_manager import SNAPSHOT_ID_RE, LifecycleConfig
from release_contract import DIGEST, HASH, ReleaseError, control_digest, private_file
from release_manager import (
    COMPOSE_WEB_READYZ_URL,
    ReleaseManager,
    _atomic_write,
    _atomic_write_json,
    services_for,
)
from restore_drill import (
    CRYPTO_PROBE_AUDIT_KEYS,
    CRYPTO_PROBE_COLUMNS,
    NOTIFY_PROBE_COLUMNS,
    read_root_generation_id_file,
    validate_snapshot_bundle,
)
from run_with_lifecycle_lock import (
    LifecycleLockError,
    _validate_private_directory,
    _verify_held_lock,
    _wait_for_locked_child,
)

Doc = dict[str, Any]
BRIDGE = Path("/opt/sms-handover")
NEXT = Path("/opt/sms-platform.next")
SAVED = Path("/opt/sms-platform.legacy")
BACKUPS = Path("/var/lib/sms-platform/runtime/backups")
WEB = ("api", "web")
CONSUMERS = tuple(name for name in APP_SERVICES if name not in WEB)
PHASES = (
    "stopping",
    "drained",
    "data_may_change",
    "checking",
    "starting_consumers",
    "committing",
    "sealed",
    "releasing",
)
CHECKS = (
    "same_digest",
    "data_images",
    "mock_acceptance",
    "rollback_drill",
)
DRAIN_CHECKS = (
    "ingress_frozen",
    "vendor_egress_frozen",
    "callback_egress_frozen",
    "timers_stopped",
    "queues_drained",
)
ACCEPTANCE = (
    "iam_original_key",
    "missing_key_denied",
    "browser_login",
    "roles",
    "logout",
    "ledger",
    "no_sms",
    "ingress_frozen",
    "vendor_egress_frozen",
    "callback_egress_frozen",
)


def instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    require(parsed.tzinfo is not None, "timezone_required")
    return parsed


def fingerprint(value: object) -> str:
    return digest(json.dumps(value, sort_keys=True).encode())


def verified_checkout(root: Path, commit: str, controls: str) -> None:
    """只接受受信的独立宿主 checkout。绝不从 OCI 制品安装或执行脚本。"""
    meta = root.lstat()
    require(
        root.resolve(strict=True) == root
        and stat.S_ISDIR(meta.st_mode)
        and meta.st_uid == os.geteuid()
        and not meta.st_mode & 0o022
        and (root / ".git").is_dir()
        and not (root / ".git").is_symlink()
        and control_digest(root) == controls,
        "untrusted_checkout",
    )
    git = ("git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(root))
    require(
        _run(*git, "rev-parse", "--show-toplevel") == str(root)
        and _run(*git, "rev-parse", "HEAD") == commit
        and not _run(*git, "status", "--porcelain", "--untracked-files=normal"),
        "checkout_drift",
    )


def snapshot(earliest: str | None, commit: str, target: str | None) -> Doc:
    """复核最新账本、当前链接、实际快照文件、密钥代次和时间。不会改写生产账本。"""
    cfg = LifecycleConfig.from_file(legacy.ETC / "lifecycle.json", platform_root=legacy.ROOT)
    require(
        cfg.output_root == BACKUPS
        and cfg.database == "sms"
        and cfg.environment_file == legacy.ETC / "platform.env"
        and BACKUPS.resolve(strict=True) == BACKUPS,
        "backup_location",
    )
    _validate_private_directory(BACKUPS)
    _validate_private_directory(BACKUPS / "snapshots")
    # 账本可能超过 64 KiB，由固定的受控状态入口读取。
    status = document(
        _run(
            str(legacy.ROOT / "deploy/sms-compose"), "host-lifecycle", "backup-status", timeout=600
        )
        .splitlines()[-1]
        .encode()
    )
    latest = status["latest_backup"]
    sid = latest["snapshot_id"]
    require(
        status["status"] == "healthy"
        and latest["integrity_verified"] is True
        and latest["commit_phase"] == "ledger_committed"
        and SNAPSHOT_ID_RE.fullmatch(sid) is not None
        and os.readlink(BACKUPS / "current") == "snapshots/" + sid,
        "backup_unavailable",
    )
    directory = BACKUPS / "snapshots" / sid
    manifest, checksum, db = validate_snapshot_bundle(
        directory / "sms.dump.enc",
        directory / "manifest.json",
        expected_uid=os.geteuid(),
        expected_gid=os.getegid(),
    )
    created = instant(str(manifest["created_at"]))
    now = datetime.now(UTC)
    require(
        manifest["git_commit"] == commit
        and manifest["created_at"] == latest["created_at"]
        and created <= now
        and (earliest is None or instant(earliest) <= created)
        and now - created <= timedelta(hours=cfg.max_backup_age_hours)
        and checksum == latest["manifest_sha256"]
        and db == latest["database_sha256"]
        and latest.get("release_digest") == target
        and (
            (target is None and manifest["schema_version"] == 1 and "release" not in manifest)
            or (
                target is not None
                and isinstance(manifest["release"], dict)
                and manifest["release"]["digest"] == target
            )
        ),
        "snapshot_mismatch",
    )
    for field, path in (
        ("recovery_crypto_generation_id", cfg.recovery_crypto_generation_id_file),
        ("backup_passphrase_generation_id", cfg.backup_passphrase_generation_id_file),
    ):
        require(
            manifest[field]
            == read_root_generation_id_file(
                path, expected_uid=os.geteuid(), expected_gid=os.getegid()
            ),
            "generation_mismatch",
        )
    return {"snapshot_id": sid, "manifest_sha256": checksum, "database_sha256": db}


def check_restore(raw: bytes, source: Doc, revision: str) -> None:
    """仅接纳同一快照的实际非空恢复演练，零覆盖的初始化报告不能放行交接。"""
    report = document(raw)
    checks = report["checks"]
    require(
        report["schema_version"] == 2
        and report["status"] == "verified"
        and all(report[k] == v for k, v in source.items())
        and report["alembic_version"] == revision
        and type(report["table_counts"]["sms_message"]) is int
        and report["table_counts"]["sms_message"] > 0
        and checks["audit_append_only"] is True
        and checks["runtime_roles_least_privilege"] is True
        and checks["historical_ciphertext_validation"] == "performed",
        "restore_mismatch",
    )
    if revision == "0004_qingluan_v2_foundation":
        from restore_drill import notification_receipt

        notification_receipt(
            json.dumps(checks["notification"]), report["drill_database"], report["database_sha256"]
        )
    for stage in ("pre_migration", "post_migration"):
        receipt = report["crypto_probe_receipts"][stage]
        counts = receipt["counts"]
        require(
            receipt["status"] == "performed"
            and counts["encrypted_columns"] == (
                NOTIFY_PROBE_COLUMNS
                if revision == "0004_qingluan_v2_foundation"
                else CRYPTO_PROBE_COLUMNS
            )
            and counts["audit_context_keys"] == CRYPTO_PROBE_AUDIT_KEYS
            and counts["sms_message_rows"] == report["table_counts"]["sms_message"]
            and counts["encrypted_rows"] >= counts["sms_message_rows"]
            and type(counts["ciphertext_samples_verified"]) is int
            and counts["ciphertext_samples_verified"] > 0,
            "restore_coverage",
        )


class Handover:
    """固定旧基线和审批，分段交接。所有会改变服务的步骤共用同一生命周期锁。"""

    def __init__(self, target: str, fd: int) -> None:
        require(bool(DIGEST.fullmatch(target)), "invalid_digest")
        self.target = target
        self.fd = fd
        self.proof = legacy.ETC / "handover"
        self.journal = legacy.STORE / "handover.json"
        self.archive = legacy.STORE / "handover-completed.json"
        self.manager = ReleaseManager(
            platform_root=legacy.ROOT,
            environment_file=legacy.ETC / "platform.env",
            release_root=legacy.STORE,
            readyz_url=COMPOSE_WEB_READYZ_URL,
        )
        self.host = HarborRelease(self.manager)
        self.record: Doc = {}
        self.approval = private_file(self.proof / "approval.json")
        self.base = document(self.approval)
        self.entry = private_file(legacy.ETC / "release-entry").decode("ascii").strip()
        _entry_url(self.entry)
        self.project = self.host.project
        self.doc = verify_pair(
            self.project,
            target,
            private_file(self.proof / "descriptor.json"),
            private_file(self.proof / "manifest.json"),
        )
        self.authorized()

    def authorized(self) -> None:
        """每个动作重读授权与验收原文，禁止凭旧版虚构 from_digest。"""
        _validate_private_directory(self.proof)
        absent(self.proof / "hold")
        absent(self.host.pending)
        absent(self.archive)
        absent(self.manager.previous_path)
        require(
            legacy.ENTRY.is_symlink()
            and legacy.ENTRY.resolve(strict=True) == BRIDGE / "deploy/scripts/legacy_handover.py"
            and self.project == self.host.project
            and self.entry == private_file(legacy.ETC / "release-entry").decode("ascii").strip(),
            "guard_or_entry_changed",
        )
        req = self.base
        evidence = private_file(self.proof / "acceptance.json")
        require(
            set(req)
            == {
                "operation",
                "digest",
                "baseline_sha256",
                "runtime_sha256",
                "evidence_sha256",
                "valid_from",
                "expires_at",
                "operator",
                "reviewer",
            }
            and req["operation"] == "handover"
            and req["digest"] == self.target
            and all(
                isinstance(req[k], str) and bool(req[k].strip()) for k in ("operator", "reviewer")
            )
            and instant(req["valid_from"]) <= datetime.now(UTC) < instant(req["expires_at"])
            and req["baseline_sha256"] == digest(private_file(self.proof / "baseline.json"))
            and bool(HASH.fullmatch(req["runtime_sha256"]))
            and req["evidence_sha256"] == digest(evidence)
            and self.approval == private_file(self.proof / "approval.json"),
            "approval_mismatch",
        )
        proof = document(evidence)
        require(
            all(
                proof[k] == self.doc[k]
                for k in (
                    "digest",
                    "manifest_sha256",
                    "git_sha",
                    "control_sha256",
                    "gate_sha256",
                    "data_gate_sha256",
                )
            )
            and all(proof[k] is True for k in CHECKS),
            "acceptance_incomplete",
        )
        for name in ("drain", "switch", "commit"):
            key = f"{name}_sha256"
            if key in self.record:
                require(
                    self.record[key]
                    == fingerprint(document(private_file(self.proof / f"{name}.json"))),
                    "confirmation_changed",
                )
        if "restore_sha256" in self.record:
            require(
                self.record["restore_sha256"] == digest(private_file(self.proof / "restore.json")),
                "restore_changed",
            )
        if self.fd >= 0:
            _verify_held_lock(legacy.RUNTIME, self.fd)

    def controls(self, root: Path) -> None:
        for checkout in (BRIDGE, root):
            verified_checkout(checkout, self.doc["git_sha"], self.doc["control_sha256"])

    def legacy_checkout(self, old: legacy.Baseline) -> None:
        verified_checkout(
            legacy.ROOT,
            old.commit,
            document(private_file(self.proof / "baseline.json"))["control_sha256"],
        )

    def prefetch(self) -> Doc:
        """锁外从项目仓库按摘要复拉清单和四个成品，只写入缓存。"""
        absent(self.journal)
        self.controls(NEXT)
        old = legacy.baseline()
        require(
            old.binding == self.base["baseline_sha256"]
            and old.revision == self.doc["schema_revision"],
            "legacy_mismatch",
        )
        self.legacy_checkout(old)
        folder = self.host._cache(self.target)
        folder.parent.mkdir(mode=0o700, exist_ok=True)
        _validate_private_directory(folder.parent)
        folder.mkdir(mode=0o700, exist_ok=True)
        _validate_private_directory(folder)
        with (folder.parent / "download.lock").open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            header, raw = fetch(self.project, self.target)
            require(
                verify_pair(self.project, self.target, header, raw) == self.doc, "artifact_mismatch"
            )
            self.host._check_images(self.doc, pull=True)
            self.authorized()
            absent(self.journal)
            _atomic_write(folder / "descriptor.json", header)
            _atomic_write(folder / "manifest.json", raw)
            _sync(folder)
        return {"phase": "cached", "digest": self.target}

    def cached(self, root: Path) -> None:
        self.controls(root)
        folder = self.host._cache(self.target)
        _validate_private_directory(folder.parent)
        _validate_private_directory(folder)
        require(
            verify_pair(
                self.project,
                self.target,
                private_file(folder / "descriptor.json"),
                private_file(folder / "manifest.json"),
            )
            == self.doc,
            "cache_mismatch",
        )
        self.host._check_images(self.doc)
        self.authorized()

    def mark(self, phase: str, **values: Any) -> None:
        """必须先持久化意图再执行动作。进程中断后只接受上一步完成的检查点。"""
        require(self.fd >= 0, "lock_required")
        self.authorized()
        if self.record:
            require(document(private_file(self.journal)) == self.record, "journal_changed")
        else:
            absent(self.journal)
        self.record = {
            **self.record,
            **values,
            "phase": phase,
            "at": datetime.now(UTC).isoformat(),
            "nonce": secrets.token_hex(16),
        }
        _atomic_write_json(self.journal, self.record)

    def resume(self, phase: str) -> None:
        self.record = document(private_file(self.journal))
        require(
            self.record["phase"] == phase
            and self.record["digest"] == self.target
            and self.record["approval_sha256"] == digest(self.approval)
            and self.record["entry_sha256"] == digest(self.entry.encode())
            and self.record["project"] == self.project,
            "wrong_checkpoint",
        )
        self.authorized()

    def receipt(self, name: str) -> Doc:
        obj = document(private_file(self.proof / f"{name}.json"))
        require(
            obj["operation"] == name
            and obj["digest"] == self.target
            and (name == "drain" or obj["nonce"] == self.record["nonce"])
            and obj["approval_sha256"] == digest(self.approval)
            and instant(self.base["valid_from"] if name == "drain" else self.record["at"])
            <= instant(obj["approved_at"])
            <= datetime.now(UTC),
            "stale_confirmation",
        )
        return obj

    def old_stack(self, *, drained: bool) -> tuple[legacy.Baseline, dict[str, str], dict[str, str]]:
        old = legacy.baseline(in_handover=drained)
        require(
            old.binding == self.base["baseline_sha256"]
            and old.revision == self.doc["schema_revision"]
            and old.revision in self.doc["migration_revisions"],
            "legacy_mismatch",
        )
        self.legacy_checkout(old)
        legacy.images(old)
        services = DATA_SERVICES if drained else services_for(self.doc["schema_revision"])
        running, volumes = legacy.runtime(old, services)
        legacy.revision(running["postgres"], old.revision, drained=True)
        require(
            legacy.runtime(old, services) == (running, volumes)
            and legacy.baseline(in_handover=drained) == old,
            "legacy_drift",
        )
        if drained:
            require(
                running == self.record["data"]
                and volumes == self.record["volumes"]
                and old.commit == self.record["old_commit"],
                "drained_state_changed",
            )
        else:
            require(
                fingerprint((running, volumes)) == self.base["runtime_sha256"],
                "runtime_not_approved",
            )
        return old, running, volumes

    def drain(self) -> None:
        """入口和外发已在外部冻结。先记停用状态，再按已核验的容器 ID 停止应用。"""
        absent(self.journal)
        absent(SAVED)
        absent(self.manager._version_dir(self.doc["release_id"]))
        absent(legacy.STORE / "legacy-current.json")
        self.cached(NEXT)
        receipt = self.receipt("drain")
        require(all(receipt[k] is True for k in DRAIN_CHECKS), "freeze_incomplete")
        initial = legacy.baseline()
        self.legacy_checkout(initial)
        prior = snapshot(None, initial.commit, None)
        old, running, volumes = self.old_stack(drained=False)
        require(old == initial and receipt == self.receipt("drain"), "drain_confirmation_changed")
        require(
            private_file(self.proof / "start-permit") == f"{old.binding}\n".encode(),
            "missing_permit",
        )
        self.mark(
            "stopping",
            digest=self.target,
            approval_sha256=digest(self.approval),
            entry_sha256=digest(self.entry.encode()),
            project=self.project,
            volumes=volumes,
            old_commit=old.commit,
            data={k: running[k] for k in DATA_SERVICES},
            prior_snapshot=prior["snapshot_id"],
            drain_sha256=fingerprint(receipt),
        )
        for group in (
            ("web", "api", "beat", "outbox-dispatcher"),
            tuple(k for k in services_for(self.doc["schema_revision"]) if k.startswith("worker-")),
        ):
            _run("docker", "stop", "--time", "120", *(running[k] for k in group), timeout=600)
        self.old_stack(drained=True)
        self.mark("drained")

    def new_stack(self, services: tuple[str, ...], *, drained: bool) -> dict[str, str]:
        expected = legacy.Baseline(
            "",
            self.doc["images"],
            self.doc["image_ids"],
            self.doc["schema_revision"],
            self.doc["git_sha"],
            self.doc["app_version"],
        )
        self.host._match_env(self.doc)
        require(
            digest(private_file(self.manager.environment_file))
            == self.record["environment_sha256"],
            "environment_changed",
        )
        running, volumes = legacy.runtime(expected, services)
        require(volumes == self.record["volumes"], "volume_replaced")
        legacy.revision(running["postgres"], expected.revision, drained=drained)
        return running

    def switch(self) -> None:
        """在首次可能写数据之前落盘。保留完整旧 checkout，先只启动数据服务和 Web/API。"""
        self.resume("drained")
        self.cached(NEXT)
        receipt = self.receipt("switch")
        restore = private_file(self.proof / "restore.json")
        require(receipt["restore_sha256"] == digest(restore), "wrong_restore_report")
        self.legacy_checkout(legacy.baseline(in_handover=True))
        snap = snapshot(self.record["at"], self.record["old_commit"], None)
        require(snap["snapshot_id"] != self.record["prior_snapshot"], "fresh_backup_required")
        check_restore(restore, snap, self.doc["schema_revision"])
        self.old_stack(drained=True)
        absent(SAVED)
        absent(self.manager._version_dir(self.doc["release_id"]))
        require(
            NEXT.stat().st_dev == legacy.ROOT.stat().st_dev == legacy.ROOT.parent.stat().st_dev,
            "checkout_filesystem",
        )
        require(
            receipt == self.receipt("switch")
            and restore == private_file(self.proof / "restore.json"),
            "switch_confirmation_changed",
        )
        self.mark(
            "data_may_change",
            snapshot=snap,
            restore_sha256=digest(restore),
            switch_sha256=fingerprint(receipt),
        )
        # 两次 rename 之间即使掉电，独立入口和持久中断记录仍在。禁止覆盖旧目录。
        legacy.ROOT.rename(SAVED)
        _sync(SAVED.parent)
        NEXT.rename(legacy.ROOT)
        _sync(legacy.ROOT.parent)
        self.cached(legacy.ROOT)
        require(
            digest(private_file(self.manager.environment_file))
            == document(private_file(self.proof / "baseline.json"))["environment_sha256"],
            "environment_changed",
        )
        self.manager._update_env_images(self.doc["images"])
        self.mark(
            "data_may_change",
            environment_sha256=digest(private_file(self.manager.environment_file)),
        )
        self.manager._compose("up", "-d", "--no-deps", *DATA_SERVICES)
        data = self.new_stack(DATA_SERVICES, drained=True)
        self.authorized()
        with self.guard_start():
            self.manager._compose("up", "-d", "--no-deps", *WEB)
            self.manager._wait_readyz()
            verify_entry(self.entry)
            ready = self.new_stack(DATA_SERVICES + WEB, drained=True)
            require(all(ready[k] == v for k, v in data.items()), "unexpected_data_replacement")
            self.mark("checking", web_runtime=ready)

    @contextmanager
    def guard_start(self) -> Iterator[None]:
        """本入口独占旧版交接。在线滚动中断禁止经此路径停应用。"""
        require(
            not (legacy.STORE / "pending.json").exists()
            and not (legacy.STORE / "pending.json").is_symlink(),
            "rolling_or_release_pending",
        )
        try:
            yield
        except Exception:
            _verify_held_lock(legacy.RUNTIME, self.fd)
            require(control_digest(legacy.ROOT) == self.doc["control_sha256"], "untrusted_checkout")
            absent(legacy.STORE / "pending.json")
            self.manager._compose("db-lifecycle", "release-stop")
            raise

    def before_commit(self) -> None:
        base = document(private_file(self.proof / "baseline.json"))
        require(
            digest(private_file(self.manager.current_path)) == base["current_sha256"]
            and control_digest(SAVED) == base["control_sha256"]
            and fingerprint(self.new_stack(DATA_SERVICES + WEB, drained=True))
            == fingerprint(self.record["web_runtime"]),
            "web_runtime_changed",
        )
        absent(self.manager._version_dir(self.doc["release_id"]))

    def verify_full(self) -> dict[str, str]:
        self.manager._verify_runtime_health()
        verify_entry(self.entry)
        live = self.new_stack(services_for(self.doc["schema_revision"]), drained=False)
        require(
            all(live[k] == v for k, v in self.record["web_runtime"].items()), "runtime_replaced"
        )
        return live

    def commit(self) -> None:
        """收到实际浏览器和 IAM 验收记录后才启动消费进程。核验后才登记首个 OCI 指针。"""
        self.resume("checking")
        self.cached(legacy.ROOT)
        receipt = self.receipt("commit")
        require(
            all(receipt[k] is True for k in ACCEPTANCE)
            and receipt["runtime_sha256"] == fingerprint(self.record["web_runtime"]),
            "live_acceptance_missing",
        )
        self.manager._wait_readyz()
        verify_entry(self.entry)
        self.before_commit()
        require(receipt == self.receipt("commit"), "commit_confirmation_changed")
        self.mark("starting_consumers", commit_sha256=fingerprint(receipt))
        with self.guard_start():
            consumers = tuple(s for s in services_for(self.doc["schema_revision"])
                              if s not in WEB and s not in DATA_SERVICES)
            self.manager._compose("up", "-d", "--no-deps", *consumers)
            live = self.verify_full()
            self.mark("committing", live=live)
            self.register()

    def register(self) -> None:
        """保留旧版成功记录，最后原子登记首个带摘要的指针。"""
        original = private_file(self.manager.current_path)
        require(
            digest(original)
            == document(private_file(self.proof / "baseline.json"))["current_sha256"],
            "legacy_pointer_changed",
        )
        old_copy = legacy.STORE / "legacy-current.json"
        absent(old_copy)
        _atomic_write(old_copy, original)
        directory = self.manager._version_dir(self.doc["release_id"])
        absent(directory)
        _atomic_write_json(directory / "manifest.json", self.doc)
        success = self.host._state(
            self.doc,
            "succeeded",
            snapshot_id=self.record["snapshot"]["snapshot_id"],
            evidence_sha256=self.base["evidence_sha256"],
            legacy_baseline_sha256=self.base["baseline_sha256"],
        )
        _sync(directory.parent)
        self.authorized()
        require(document(private_file(self.journal)) == self.record, "journal_changed")
        _atomic_write_json(self.manager.current_path, success)
        self.mark("sealed", success_sha256=fingerprint(success))

    def sealed(self) -> None:
        state = self.host._current()
        version = self.manager._version_dir(self.doc["release_id"])
        baseline = document(private_file(self.proof / "baseline.json"))
        require(
            state is not None
            and document(private_file(version / "state.json")) == state
            and document(private_file(version / "manifest.json")) == self.doc
            and digest(private_file(legacy.STORE / "legacy-current.json"))
            == baseline["current_sha256"]
            and control_digest(SAVED) == baseline["control_sha256"]
            and fingerprint(state) == self.record["success_sha256"]
            and state["digest"] == self.target
            and self.host._known(state) == self.doc
            and self.new_stack(services_for(self.doc["schema_revision"]), drained=False)
            == self.record["live"],
            "sealed_state_changed",
        )

    def finish(self) -> None:
        """复核新快照后才交还标准入口。最后归档中断记录，不打开业务流量或厂商出口。"""
        self.resume("sealed")
        self.cached(legacy.ROOT)
        snap = snapshot(self.record["at"], self.doc["git_sha"], self.target)
        self.sealed()
        require(self.verify_full() == self.record["live"], "runtime_changed")
        link = legacy.ENTRY.with_name(".sms-compose.handover")
        absent(link)
        self.mark("releasing", new_snapshot=snap)
        link.symlink_to(legacy.ROOT / "deploy/sms-compose")
        self.authorized()
        os.replace(link, legacy.ENTRY)
        _sync(legacy.ENTRY.parent)
        require(
            legacy.ENTRY.resolve(strict=True) == legacy.ROOT / "deploy/sms-compose",
            "entry_mismatch",
        )
        _verify_held_lock(legacy.RUNTIME, self.fd)
        require(document(private_file(self.journal)) == self.record, "journal_changed")
        absent(self.archive)
        self.journal.rename(self.archive)
        _sync(legacy.STORE)


def backup_service(fd: int) -> int:
    """中断记录存在时仅允许既有备份单元在两个稳定检查点执行备份。"""
    cred = "/run/credentials/sms-backup.service"
    require(
        os.environ.get("SMS_STORAGE_HOST_MOUNTINFO_CREDENTIAL") == "1"
        and os.environ.get("CREDENTIALS_DIRECTORY") == cred,
        "backup_service_required",
    )
    env = {
        **legacy.ENV,
        "SMS_LIFECYCLE_LOCKED": "1",
        "SMS_LIFECYCLE_LOCK_FD": str(fd),
        "SMS_RUNTIME_ROOT": str(legacy.RUNTIME),
        "SMS_STORAGE_HOST_MOUNTINFO_CREDENTIAL": "1",
        "CREDENTIALS_DIRECTORY": cred,
        "SMS_HANDOVER_INTERNAL": "1",
    }
    journal = document(private_file(legacy.STORE / "handover.json"))
    _verify_held_lock(legacy.RUNTIME, fd)
    job = Handover(journal["digest"], fd)
    if journal["phase"] == "drained":
        job.resume("drained")
        job.old_stack(drained=True)
    else:
        job.resume("sealed")
        job.controls(legacy.ROOT)
        job.sealed()
    job.authorized()
    return _wait_for_locked_child(
        [str(legacy.ROOT / "deploy/sms-compose"), "host-lifecycle", "backup"], env, fd
    )


def status() -> Doc:
    """只报告阶段与复核标识，任何中断都不推断自动恢复目标。"""
    journal = legacy.STORE / "handover.json"
    archive = legacy.STORE / "handover-completed.json"
    if not journal.is_symlink() and not journal.exists():
        if not archive.is_symlink() and not archive.exists():
            return {"phase": "not_started"}
        completed = document(private_file(archive))
        require(
            completed["phase"] == "releasing" and bool(DIGEST.fullmatch(completed["digest"])),
            "invalid_archive",
        )
        return {"phase": "completed", "digest": completed["digest"]}
    row = document(private_file(journal))
    require(
        row["phase"] in PHASES
        and DIGEST.fullmatch(row["digest"]) is not None
        and HASH.fullmatch(row["approval_sha256"]) is not None
        and isinstance(row["nonce"], str)
        and len(row["nonce"]) == 32
        and all(c in "0123456789abcdef" for c in row["nonce"]),
        "invalid_journal",
    )
    result = {k: row[k] for k in ("phase", "digest", "approval_sha256", "nonce")}
    if row["phase"] == "checking":
        result["runtime_sha256"] = fingerprint(row["web_runtime"])
    return result


@contextmanager
def locked_host() -> Iterator[int]:
    """只在实际持锁期间传递内部权限，退出时移除描述符。"""
    with legacy.locked(inspect=True) as fd:
        update = {
            "SMS_LIFECYCLE_LOCKED": "1",
            "SMS_LIFECYCLE_LOCK_FD": str(fd),
            "SMS_RUNTIME_ROOT": str(legacy.RUNTIME),
            "SMS_RELEASE_INTERNAL_ACTIVE": "1",
            "SMS_HANDOVER_INTERNAL": "1",
        }
        previous = {key: os.environ[key] for key in update if key in os.environ}
        os.environ.update(update)
        try:
            yield fd
        finally:
            for key in update:
                os.environ.pop(key, None)
            os.environ.update(previous)


def main(args: tuple[str, ...]) -> int:
    overview = args == ("status",)
    if not overview and not (
        len(args) == 3
        and args[1] == "--digest"
        and DIGEST.fullmatch(args[2])
        and args[0] in ("prefetch", "drain", "switch", "commit", "finish")
    ):
        return 2
    try:
        if overview:
            result = status()
        elif args[0] == "prefetch":
            result = Handover(args[2], -1).prefetch()
        else:
            with locked_host() as fd:
                job = Handover(args[2], fd)
                actions = {
                    "drain": job.drain,
                    "switch": job.switch,
                    "commit": job.commit,
                    "finish": job.finish,
                }
                actions[args[0]]()
                result = status()
    except Blocked as exc:
        reason = str(exc)
    except (
        OSError,
        ValueError,
        TypeError,
        LookupError,
        RuntimeError,
        OverflowError,
        AttributeError,
        subprocess.SubprocessError,
        LifecycleLockError,
        ReleaseError,
    ):
        reason = "handover_unavailable"
    else:
        print(json.dumps(result))
        return 0
    print(json.dumps({"phase": "blocked", "reason": reason, "inspect_required": True}))
    return 1


if __name__ == "__main__":
    if Path(__file__).resolve() != BRIDGE / "deploy/scripts/release_handover.py":
        raise SystemExit("standalone handover installation required")
    os.environ.clear()
    os.environ.update(legacy.ENV, PATH="/usr/local/bin:" + legacy.ENV["PATH"])
    os.umask(0o077)
    raise SystemExit(main(tuple(sys.argv[1:])))
