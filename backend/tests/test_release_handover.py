"""用临时目录和真实文件锁演练交接。Docker、远端仓库、外部入口和服务均为隔离替身。"""

from __future__ import annotations

import argparse
import json
import os
import shutil
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.test_harbor_release import PROJECT, REV, descriptor, host, image, release, rm, sha, store
from tests.test_legacy_handover import UP, Host
from tests.test_restore_drill import build_valid_bundle

import legacy_handover as legacy  # isort: skip
import release_handover as sw  # isort: skip


def now(delta: int = 0) -> str:
    return (datetime.now(UTC) + timedelta(hours=delta)).isoformat()


class Plant(Host):
    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp, monkeypatch)
        self.actions: list[tuple[str, ...]] = []
        self.latest: dict[str, Any] = {}
        self.current = self.state / "current.json"
        self.original = self.current.read_bytes()
        self.n = 0
        for attr in ("BRIDGE", "NEXT", "SAVED", "BACKUPS"):
            monkeypatch.setattr(sw, attr, tmp / attr)
        (self.root / ".git").mkdir()
        for path in (sw.BRIDGE, sw.NEXT):
            shutil.copytree(self.root, path)
            (path / "deploy/scripts").mkdir()
            (path / "deploy/scripts/legacy_handover.py").write_text("fixture")
        self.entry.unlink()
        self.entry.symlink_to(sw.BRIDGE / "deploy/scripts/legacy_handover.py")
        monkeypatch.setattr(legacy, "__file__", str(self.entry.resolve()))
        sw.BACKUPS.mkdir(mode=0o700)
        (sw.BACKUPS / "snapshots").mkdir(mode=0o700)
        store(
            self.etc / "lifecycle.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "environment_file": str(self.env),
                    "output_root": str(sw.BACKUPS),
                    "recovery_crypto_generation_id_file": str(store(self.etc / "rcg", "rcg-001\n")),
                    "backup_passphrase_generation_id_file": str(
                        store(self.etc / "bkg", "bkg-001\n")
                    ),
                }
            ),
        )
        store(self.etc / "release-entry", "https://service.example.com/readyz\n")
        self.candidate_doc = release(2, control_sha256=sw.control_digest(sw.NEXT))
        self.raw = json.dumps(self.candidate_doc).encode()
        self.header = descriptor(self.raw)
        self.target = sha(self.header)
        self.doc = sw.verify_pair(PROJECT, self.target, self.header, self.raw)
        store(self.proof / "manifest.json", self.raw.decode())
        store(self.proof / "descriptor.json", self.header.decode())
        evidence = {
            k: self.doc[k]
            for k in (
                "digest",
                "manifest_sha256",
                "git_sha",
                "control_sha256",
                "gate_sha256",
                "data_gate_sha256",
            )
        }
        evidence.update(dict.fromkeys(sw.CHECKS, True))
        self.write("acceptance", evidence)
        self.approval = {
            "operation": "handover",
            "digest": self.target,
            "baseline_sha256": (self.proof / "start-permit").read_text().strip(),
            "runtime_sha256": sw.fingerprint(legacy.runtime(legacy.baseline())),
            "evidence_sha256": self.checksum("acceptance"),
            "valid_from": now(-1),
            "expires_at": now(2),
            "operator": "owner",
            "reviewer": "approver",
        }
        self.write("approval", self.approval)
        monkeypatch.setattr(sw, "fetch", self.pull)
        monkeypatch.setattr(sw, "_run", self.run_cmd)
        monkeypatch.setattr(host, "_run", self.run_cmd)
        monkeypatch.setattr(sw, "verify_entry", self.https)
        monkeypatch.setattr(rm, "_default_compose_runner", self.compose)
        monkeypatch.setattr(sw, "_wait_for_locked_child", self.unit)
        self.backup()
        self.write(
            "drain",
            {
                "operation": "drain",
                "approved_at": now(),
                "approval_sha256": self.checksum("approval"),
                "digest": self.target,
                **dict.fromkeys(sw.DRAIN_CHECKS, True),
            },
        )

    def checksum(self, name: str) -> str:
        return sw.digest((self.proof / f"{name}.json").read_bytes())

    def write(self, name: str, value: dict[str, Any]) -> None:
        store(self.proof / f"{name}.json", json.dumps(value))

    def pull(self, project: str, target: str) -> tuple[bytes, bytes]:
        assert (project, target) == (PROJECT, self.target)
        assert "SMS_HANDOVER_INTERNAL" not in os.environ
        return self.header, self.raw

    def docker(self, *args: str) -> str:
        if args[0] != "exec":
            return super().docker(*args)
        assert args[:3] == ("exec", self.cids["postgres"], "psql")
        assert "BEGIN READ ONLY" in args and args[-1] == "COMMIT"
        if "NOT EXISTS" in args[-3]:
            assert all(
                "public." + k in args[-3]
                for k in ("outbox_event", "callback_task", "sms_batch", "sms_chunk")
            )
            if self.problem == "outstanding":
                return "[]"
        return json.dumps(self.rows)

    def run_cmd(self, *args: str, timeout: int = 60) -> str:
        if args[0] == "git":
            root = Path(args[args.index("-C") + 1])
            if "status" in args:
                return " M deploy/changed" if self.problem == "dirty" else ""
            if "--show-toplevel" in args:
                return str(root)
            assert args[-1] == "HEAD"
            return (
                self.doc["git_sha"]
                if (root / "deploy/scripts").exists()
                else self.record["git_sha"]
            )
        if args[:2] == ("docker", "pull"):
            self.actions.append(args)
            return ""
        if args[:3] == ("docker", "image", "inspect"):
            role = next(k for k, v in self.doc["images"].items() if v == args[-1])
            return json.dumps([image(self.candidate_doc, role)])
        if args[:4] == ("docker", "stop", "--time", "120"):
            self.actions.append(args)
            for cid in args[4:]:
                name = next(k for k, v in self.cids.items() if v == cid)
                assert name in sw.APP_SERVICES
                del self.cids[name]
                if self.problem == "stop":
                    raise RuntimeError("sensitive-fixture")
            return ""
        if args == (str(self.wrapper), "db-lifecycle", "release-revision"):
            return REV
        assert args == (str(self.wrapper), "host-lifecycle", "backup-status")
        assert timeout >= 60
        return "preflight ok\n" + json.dumps({"status": "healthy", "latest_backup": self.latest})

    def https(self, entry: str) -> None:
        assert entry == "https://service.example.com/readyz"
        if self.problem == "https":
            raise RuntimeError("sensitive-fixture")

    def compose(self, cmd: Sequence[str]) -> None:
        assert cmd[0] == str(self.wrapper)
        assert (
            os.environ["SMS_HANDOVER_INTERNAL"] == os.environ["SMS_RELEASE_INTERNAL_ACTIVE"] == "1"
        )
        sw._verify_held_lock(legacy.RUNTIME, int(os.environ["SMS_LIFECYCLE_LOCK_FD"]))
        args = tuple(cmd[1:])
        self.actions.append(args)
        if args == ("db-lifecycle", "release-stop"):
            for k in sw.APP_SERVICES:
                self.cids.pop(k, None)
            return
        if args in (("probe-workers",), ("probe-web-readyz",)):
            if self.problem == args[0]:
                raise RuntimeError("sensitive-fixture")
            return
        assert args[:3] == ("up", "-d", "--no-deps")
        group = args[3:]
        assert group in (sw.DATA_SERVICES, sw.WEB, sw.CONSUMERS)
        assert sw.status()["phase"] == (
            "starting_consumers" if group == sw.CONSUMERS else "data_may_change"
        )
        assert self.current.read_bytes() == self.original
        self.refs = self.doc["images"]
        self.gate["images"] = self.candidate_doc["images"]
        for name in group:
            self.cids[name] = sw.digest(name.encode())

    def unit(self, cmd: Sequence[str], env: dict[str, str], fd: int) -> int:
        assert cmd == [str(self.wrapper), "host-lifecycle", "backup"]
        sw._verify_held_lock(legacy.RUNTIME, fd)
        assert env["SMS_HANDOVER_INTERNAL"] == "1" and "DOCKER_HOST" not in env
        assert sw.status()["phase"] in ("drained", "sealed")
        self.backup(new=sw.status()["phase"] == "sealed")
        return 0

    def backup(self, *, new: bool = False) -> None:
        self.n += 1
        sid = f"20261130T1200{self.n:02d}Z-abcdef123456"
        db, manifest = build_valid_bundle(sw.BACKUPS / "snapshots", snap_id=sid)
        row = json.loads(manifest.read_bytes())
        row["git_commit"] = self.record["git_sha"]
        if new:
            row.update(
                schema_version=2,
                git_commit=self.doc["git_sha"],
                release=host.snapshot_identity(self.env, self.root, self.state),
            )
        store(manifest, json.dumps(row))
        sums = manifest.parent / "SHA256SUMS"
        store(
            sums,
            "".join(
                sorted(
                    f"{sw.digest(p.read_bytes())}  {p.name}\n"
                    for p in manifest.parent.iterdir()
                    if p != sums
                )
            ),
        )
        link = sw.BACKUPS / "current"
        link.unlink(missing_ok=True)
        link.symlink_to("snapshots/" + sid)
        self.latest = {
            "snapshot_id": sid,
            "manifest_sha256": sw.digest(manifest.read_bytes()),
            "database_sha256": sw.digest(db.read_bytes()),
            "created_at": row["created_at"],
            "commit_phase": "ledger_committed",
            "integrity_verified": True,
        }
        if new:
            self.latest["release_digest"] = self.target

    def restore(self) -> None:
        self.report = {
            "schema_version": 2,
            "status": "verified",
            **{k: self.latest[k] for k in ("snapshot_id", "manifest_sha256", "database_sha256")},
            "alembic_version": REV,
            "table_counts": {"sms_message": 1},
            "checks": {
                "audit_append_only": True,
                "runtime_roles_least_privilege": True,
                "historical_ciphertext_validation": "performed",
            },
            "crypto_probe_receipts": {
                k: {
                    "status": "performed",
                    "counts": {
                        "encrypted_columns": 15,
                        "audit_context_keys": 4,
                        "encrypted_rows": 1,
                        "sms_message_rows": 1,
                        "ciphertext_samples_verified": 1,
                    },
                }
                for k in ("pre_migration", "post_migration")
            },
        }
        self.write("restore", self.report)

    def confirm(self, name: str, **change: Any) -> None:
        data = {**sw.status(), "operation": name, "approved_at": now()}
        if name == "switch":
            data["restore_sha256"] = self.checksum("restore")
        else:
            data.update(dict.fromkeys(sw.ACCEPTANCE, True))
        self.write(name, {**data, **change})

    def call(self, action: str, code: int = 0) -> None:
        assert sw.main((action, "--digest", self.target)) == code

    def drained(self) -> None:
        self.call("prefetch")
        self.call("drain")
        assert sw.status()["phase"] == "drained" and set(self.cids) == set(sw.DATA_SERVICES)

    def checking(self) -> None:
        self.drained()
        self.backup()
        self.restore()
        self.confirm("switch")
        self.call("switch")
        assert sw.status()["phase"] == "checking" and set(self.cids) == set(
            sw.DATA_SERVICES + sw.WEB
        )


@pytest.fixture
def plant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Plant:
    return Plant(tmp_path.resolve(), monkeypatch)


def test_single_handover(plant: Plant, monkeypatch: pytest.MonkeyPatch) -> None:
    assert sw.status() == {"phase": "not_started"}
    plant.drained()
    plant.call("drain", 1)
    assert legacy.main(UP) == 1 and legacy.main(("down", "--remove-orphans")) == 1
    with pytest.raises(sw.ReleaseError, match="handover"):
        sw.Handover(plant.target, -1).host.dispatch(argparse.Namespace(subcommand="start-gate"))
    backup = ("host-lifecycle", "backup")
    assert legacy.main(backup) == 1
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", "/run/credentials/sms-backup.service")
    monkeypatch.setenv("SMS_STORAGE_HOST_MOUNTINFO_CREDENTIAL", "1")
    monkeypatch.setenv("DOCKER_HOST", "invalid-fixture")
    assert legacy.main(backup) == 0
    plant.restore()
    plant.confirm("switch")
    plant.call("switch")
    plant.call("switch", 1)
    assert set(plant.cids) == set(sw.DATA_SERVICES + sw.WEB)
    assert legacy.main(backup) == 1
    assert plant.current.read_bytes() == plant.original
    plant.confirm("commit")
    plant.call("commit")
    assert sw.status()["phase"] == "sealed"
    assert set(plant.cids) == set(rm.MANAGED_SERVICES)
    assert json.loads(plant.current.read_bytes())["digest"] == plant.target
    assert (plant.state / "legacy-current.json").read_bytes() == plant.original
    assert not (plant.state / "previous.json").exists()
    assert (sw.SAVED / "deploy/sms-compose").exists()
    plant.call("finish", 1)
    assert legacy.main(backup) == 0
    plant.call("finish")
    assert sw.status() == {"phase": "completed", "digest": plant.target}
    assert plant.entry.resolve() == plant.wrapper
    normal = host.HarborRelease(
        rm.ReleaseManager(
            platform_root=plant.root, environment_file=plant.env, release_root=plant.state
        )
    )
    assert (
        normal.dispatch(argparse.Namespace(subcommand="start-gate", database_revision=REV))[0] == 0
    )
    assert [a[3:] for a in plant.actions if a[0] == "up"] == [
        sw.DATA_SERVICES,
        sw.WEB,
        sw.CONSUMERS,
    ]
    assert len([a for a in plant.actions if a[:2] == ("docker", "pull")]) == 4
    assert not any(k.startswith("SMS_HANDOVER") for k in os.environ)
    for action in ("prefetch", "drain", "switch", "commit", "finish"):
        plant.call(action, 1)


@pytest.mark.parametrize(
    "defect",
    [
        "not_cached",
        "expiry",
        "operator",
        "wrong_digest",
        "freeze",
        "timer",
        "queue",
        "callback",
        "unapproved",
        "late_artifact",
        "dirty",
        "missing_guard",
        "missing_permit",
        "lock",
        "pending",
        "previous",
        "hold",
        "saved",
        "broken_archive",
        "old_copy",
        "generation",
        "tamper",
        "outstanding",
        "runtime",
        "cache",
        "revision",
        "old_commit",
        "actual_environment",
        "link",
        "wrong_timestamp",
    ],
)
def test_denied_before_stop(plant: Plant, defect: str) -> None:
    if defect != "not_cached":
        plant.call("prefetch")
    if defect == "expiry":
        plant.write("approval", {**plant.approval, "expires_at": now(-1)})
    elif defect == "operator":
        plant.write("approval", {**plant.approval, "operator": " "})
    elif defect == "wrong_digest":
        plant.write("approval", {**plant.approval, "digest": sha(b"other")})
    elif defect in ("freeze", "timer", "queue", "callback", "wrong_timestamp"):
        data = json.loads((plant.proof / "drain.json").read_bytes())
        field = {
            "timer": "timers_stopped",
            "freeze": "ingress_frozen",
            "queue": "queues_drained",
            "callback": "callback_egress_frozen",
            "wrong_timestamp": "approved_at",
        }[defect]
        plant.write("drain", {**data, field: now(1) if field == "approved_at" else False})
    elif defect == "unapproved":
        (plant.proof / "drain.json").unlink()
    elif defect == "late_artifact":
        plant.write("acceptance", {})
    elif defect in ("dirty", "outstanding"):
        plant.problem = defect
    elif defect == "missing_guard":
        plant.entry.unlink()
    elif defect == "missing_permit":
        (plant.proof / "start-permit").unlink()
    elif defect == "lock":
        with legacy.locked(inspect=True):
            plant.call("drain", 1)
            assert sw.status()["phase"] == "not_started"
            return
    elif defect in ("pending", "previous"):
        store(plant.state / f"{defect}.json", "{}")
    elif defect == "hold":
        (plant.proof / "hold").touch()
    elif defect == "saved":
        sw.SAVED.mkdir()
    elif defect == "broken_archive":
        (plant.state / "handover-completed.json").symlink_to("missing")
    elif defect == "old_copy":
        store(plant.state / "legacy-current.json", "{}")
    elif defect == "generation":
        store(plant.etc / "rcg", "rcg-002\n")
    elif defect == "tamper":
        store(sw.BACKUPS / "current" / "sms.dump.enc", "wrong")
    elif defect == "runtime":
        plant.cids["beat"] = "b" * 64
    elif defect == "cache":
        store(plant.state / "cache" / plant.target[7:] / "manifest.json", "{}")
    elif defect == "revision":
        plant.rows.append(REV)
    elif defect == "old_commit":
        plant.latest["created_at"] = now(-5)
    elif defect == "actual_environment":
        store(plant.env, "ENVIRONMENT=production\n")
    elif defect == "link":
        (sw.BACKUPS / "current").unlink()
    plant.call("drain", 1)
    assert len(plant.cids) == 12 and not (plant.state / "handover.json").exists()
    assert all(a[:2] == ("docker", "pull") for a in plant.actions)


@pytest.mark.parametrize(
    "defect",
    [
        "stale",
        "restore_hash",
        "wrong_snapshot",
        "wrong_db",
        "version",
        "zero",
        "coverage",
        "partial",
        "nonce",
        "expiry",
        "replaced",
        "drift",
        "changed_control",
        "changed_approval",
        "new_task",
        "permit_hold",
    ],
)
def test_no_swap_without_frozen_snapshot(plant: Plant, defect: str) -> None:
    plant.drained()
    if defect != "stale":
        plant.backup()
    plant.restore()
    info = plant.report
    if defect == "wrong_snapshot":
        info["snapshot_id"] = "other"
    elif defect == "wrong_db":
        info["database_sha256"] = "d" * 64
    elif defect == "version":
        info["alembic_version"] = "other"
    elif defect == "zero":
        info["table_counts"]["sms_message"] = 0
    elif defect == "coverage":
        info["crypto_probe_receipts"]["post_migration"]["counts"]["ciphertext_samples_verified"] = 0
    elif defect == "partial":
        info["crypto_probe_receipts"]["pre_migration"]["status"] = "not_applicable_empty"
    plant.write("restore", info)
    plant.confirm("switch")
    if defect == "restore_hash":
        plant.write("restore", {})
    elif defect == "nonce":
        plant.confirm("switch", nonce="0" * 32)
    elif defect == "expiry":
        plant.confirm("switch", approved_at=now(-3))
    elif defect == "replaced":
        plant.cids["postgres"] = "f" * 64
    elif defect == "drift":
        plant.problem = "source"
    elif defect == "changed_control":
        (sw.NEXT / "deploy/sms-compose").write_text("drift")
    elif defect == "changed_approval":
        plant.write("approval", {**plant.approval, "reviewer": "other"})
    elif defect == "new_task":
        plant.problem = "outstanding"
    elif defect == "permit_hold":
        (plant.proof / "hold").touch()
    plant.call("switch", 1)
    assert sw.status()["phase"] == "drained" and not sw.SAVED.exists()
    assert plant.current.read_bytes() == plant.original
    assert not any(a[0] == "up" for a in plant.actions)


@pytest.mark.parametrize(
    "field",
    [
        *sw.ACCEPTANCE,
        "runtime_sha256",
        "nonce",
        "approval_sha256",
        "digest",
        "approved_at",
        "operation",
    ],
)
def test_no_consumers_until_signed_off(plant: Plant, field: str) -> None:
    plant.checking()
    plant.confirm("commit", **{field: False if field in sw.ACCEPTANCE else "wrong"})
    plant.call("commit", 1)
    assert sw.status()["phase"] == "checking" and not set(sw.CONSUMERS) & set(plant.cids)
    assert plant.current.read_bytes() == plant.original


@pytest.mark.parametrize(
    ("fault", "phase"),
    [
        ("stop", "stopping"),
        ("rename", "data_may_change"),
        ("https", "data_may_change"),
        ("probe-workers", "starting_consumers"),
        ("pointer", "committing"),
        ("entry", "releasing"),
    ],
)
def test_interrupt_no_replay(
    plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fault: str,
    phase: str,
) -> None:
    def interrupt(*args: Any, **kwargs: Any) -> None:
        raise OSError("sensitive-fixture")

    if phase == "stopping":
        plant.call("prefetch")
        plant.problem = fault
        plant.call("drain", 1)
    elif phase == "data_may_change":
        plant.drained()
        plant.backup()
        plant.restore()
        plant.confirm("switch")
        if fault == "rename":
            rename = Path.rename

            def crash_swap(src: Path, target: Path) -> Path:
                if src == sw.NEXT:
                    interrupt()
                return rename(src, target)

            monkeypatch.setattr(Path, "rename", crash_swap)
        else:
            plant.problem = fault
        plant.call("switch", 1)
        assert sw.SAVED.is_dir()
        if fault == "https":
            assert set(plant.cids) == set(sw.DATA_SERVICES)
    elif phase == "releasing":
        plant.checking()
        plant.confirm("commit")
        plant.call("commit")
        plant.backup(new=True)
        replace = os.replace

        def crash_entry(src: Path, dst: Path) -> None:
            if dst == plant.entry:
                interrupt()
            replace(src, dst)

        monkeypatch.setattr(os, "replace", crash_entry)
        plant.call("finish", 1)
    else:
        plant.checking()
        plant.confirm("commit")
        if fault == "pointer":
            monkeypatch.setattr(sw, "_atomic_write", interrupt)
        else:
            plant.problem = fault
        plant.call("commit", 1)
        assert plant.actions[-1] == ("db-lifecycle", "release-stop")
        assert set(plant.cids) == set(sw.DATA_SERVICES)
    assert sw.status()["phase"] == phase
    if phase != "releasing":
        assert plant.current.read_bytes() == plant.original
    previous = list(plant.actions)
    assert legacy.main(UP) == 1
    assert sw.main(("status",)) == 0
    for action in ("prefetch", "drain", "switch", "commit", "finish"):
        plant.call(action, 1)
    assert plant.actions == previous
    output = capsys.readouterr()
    assert "sensitive-fixture" not in output.out + output.err


@pytest.mark.parametrize(
    "defect",
    [
        "old",
        "release",
        "current",
        "receipt",
        "container",
        "environment",
        "cache",
        "hold",
        "version",
    ],
)
def test_guard_until_new_backup_and_runtime_verified(plant: Plant, defect: str) -> None:
    plant.checking()
    plant.confirm("commit")
    plant.call("commit")
    if defect != "old":
        plant.backup(new=True)
    if defect == "release":
        plant.latest["release_digest"] = sha(b"different")
    elif defect == "current":
        store(plant.current, "{}")
    elif defect == "receipt":
        plant.write("commit", {})
    elif defect == "container":
        plant.cids["beat"] = "c" * 64
    elif defect == "environment":
        store(plant.env, plant.env.read_text() + "SOMETHING=different\n")
    elif defect == "cache":
        (plant.state / "cache" / plant.target[7:] / "descriptor.json").unlink()
    elif defect == "hold":
        (plant.proof / "hold").touch()
    elif defect == "version":
        plant.rows.clear()
    plant.call("finish", 1)
    assert sw.status()["phase"] == "sealed"
    assert plant.entry.resolve().is_relative_to(sw.BRIDGE)
    assert legacy.main(UP) == 1


def test_strict_invocation_and_damaged_journal(plant: Plant) -> None:
    for args in (
        (),
        ("drain",),
        ("finish", "--digest", "latest"),
        ("recover", "--digest", plant.target),
    ):
        assert sw.main(args) == 2
    marker = plant.state / "handover.json"
    marker.symlink_to("absent")
    assert sw.main(("status",)) == legacy.main(UP) == 1
    marker.unlink()
    store(marker, '{"phase":"drained","phase":"sealed"}')
    assert sw.main(("status",)) == legacy.main(UP) == 1
    assert not plant.actions


def test_wrapper_interlock_uses_real_inherited_descriptor(tmp_path: Path) -> None:
    """真实包装器必须拒绝普通入口和伪造的内部环境变量，即使交接记录是悬空链接。"""
    import fcntl
    import subprocess

    from tests.test_sms_compose_script import _setup_sandbox_root

    project, env, actions = _setup_sandbox_root(tmp_path, prod=True)
    marker = Path(env["SMS_RELEASE_ROOT"]) / "handover.json"
    marker.parent.mkdir(mode=0o700, exist_ok=True)
    marker.symlink_to("missing")

    def launch(*args: str, fd: int | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(project / "deploy/sms-compose"), *args],
            env=env,
            pass_fds=() if fd is None else (fd,),
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )

    for cmd in (
        UP,
        ("release", "status"),
        ("down", "--remove-orphans"),
        ("host-lifecycle", "backup"),
        ("run", "--rm", "migrate"),
    ):
        assert "host handover in progress" in launch(*cmd).stderr
    marker.unlink()
    store(marker, "{}")
    env.update(
        SMS_LIFECYCLE_LOCKED="1",
        SMS_HANDOVER_INTERNAL="1",
        SMS_RELEASE_INTERNAL_ACTIVE="1",
        SMS_LIFECYCLE_LOCK_FD="999",
    )
    for group in (sw.DATA_SERVICES, sw.WEB, sw.CONSUMERS):
        assert "no verified lock" in launch("up", "-d", "--no-deps", *group).stderr
    with store(Path(env["SMS_RUNTIME_ROOT"] + ".lifecycle.lock"), "").open("r") as lock:
        fd = lock.fileno()
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        env["SMS_LIFECYCLE_LOCK_FD"] = str(fd)
        for cmd in (
            UP,
            ("run", "--rm", "migrate"),
            ("up", "-d", "--no-deps", "beat"),
            ("db-lifecycle", "psql-admin"),
            ("host-lifecycle", "drill"),
        ):
            assert launch(*cmd, fd=fd).returncode == 2
        assert not actions.read_text()
        result = launch("probe-web-readyz", fd=fd)
        assert result.returncode == 0, result.stderr
        assert "docker compose" in actions.read_text()


@pytest.mark.parametrize(
    "item", ["drain", "restore", "switch", "state", "manifest", "legacy", "checkout"]
)
def test_evidence_drift_during_handover(plant: Plant, item: str) -> None:
    plant.checking()
    plant.confirm("commit")
    if item in ("drain", "restore", "switch"):
        plant.write(item, {})
        plant.call("commit", 1)
        assert plant.current.read_bytes() == plant.original
    else:
        plant.call("commit")
        plant.backup(new=True)
        if item == "legacy":
            store(plant.state / "legacy-current.json", "{}")
        elif item == "checkout":
            store(sw.SAVED / "deploy/sms-compose", "changed")
        else:
            store(plant.state / "versions" / plant.doc["release_id"] / f"{item}.json", "{}")
        plant.call("finish", 1)
        assert sw.status()["phase"] == "sealed"
    assert plant.entry.resolve().is_relative_to(sw.BRIDGE)
