"""独立接管核查使用合成证据、真实文件锁和模拟旧包装器，不接触宿主 Docker。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.test_harbor_release import PROJECT, REV, descriptor, image, release, rm, sha, store

import legacy_handover as handover  # isort: skip

UP = ("up", "-d", "--remove-orphans")
CHECK = ("inspect",)


class Host:
    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root, self.etc, self.state = tmp / "host", tmp / "etc", tmp / "releases"
        self.proof = self.etc / "handover"
        self.run = tmp / "run"
        self.lock = self.run / "secrets.lifecycle.lock"
        self.entry = tmp / "sms-compose"
        self.entry.symlink_to(Path(handover.__file__).resolve())
        for name, path in {
            "ROOT": self.root,
            "ETC": self.etc,
            "STORE": self.state,
            "RUNTIME": self.run / "secrets",
            "ENTRY": self.entry,
        }.items():
            monkeypatch.setattr(handover, name, path)
        monkeypatch.setattr(handover, "docker", self.docker)
        monkeypatch.setattr(sys, "argv", [str(self.entry)])
        monkeypatch.delenv("SMS_STORAGE_HOST_MOUNTINFO_CREDENTIAL", raising=False)
        for path in (self.root, self.etc, self.state, self.proof, self.run):
            path.mkdir(mode=0o700)
        store(self.lock, "")
        self.wrapper = self.root / "deploy/sms-compose"
        self.events = tmp / "actions"
        for name in (
            "scripts/verify_web_transport.py",
            "deploy/initdb/01-create-app-role.sh",
            "deploy/provision-db-roles.sh",
        ):
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text("fixture")
        self.wrapper.write_text(
            f"#!{sys.executable}\n"
            "import os, sys, fcntl\n"
            "from pathlib import Path\n"
            "assert os.environ['SMS_LIFECYCLE_LOCKED']=='1'\n"
            "assert not set(os.environ) & {'DOCKER_HOST','SMS_PLATFORM_ROOT','SMS_RELEASE_ROOT',"
            "'SMS_RELEASE_INTERNAL_ACTIVE','SMS_PRODUCTION_SMOKE','SMS_SECRETS_MODE'}\n"
            "fd = int(os.environ['SMS_LIFECYCLE_LOCK_FD'])\n"
            f"assert os.fstat(fd).st_ino == os.stat({str(self.lock)!r}).st_ino\n"
            "fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)\n"
            f"with open({str(self.lock)!r}) as probe:\n"
            "    try: fcntl.flock(probe,fcntl.LOCK_EX|fcntl.LOCK_NB)\n"
            "    except BlockingIOError: pass\n"
            "    else: raise AssertionError('not locked')\n"
            f"Path({str(self.events)!r}).write_text(' '.join(sys.argv[1:]))\n"
        )
        self.wrapper.chmod(0o700)
        doc = release(1)
        self.refs = {k: v["ref"] for k, v in doc["images"].items()}
        self.gate = {
            "passed": True,
            "schema_version": 1,
            "gate_type": "release",
            "candidate_commit": doc["git_sha"],
            "source": {"app_version": doc["app_version"], "schema_revision": REV},
            "images": {
                k: {"image_id": v["image_id"], "scan_passed": True}
                for k, v in doc["images"].items()
            },
        }
        self.cache = {}
        for key, ref in self.refs.items():
            info = image(doc, key)
            info["Config"]["Labels"]["org.opencontainers.image.revision"] = doc["git_sha"]
            self.cache[ref] = info
        self.env = store(
            self.etc / "platform.env",
            "ENVIRONMENT=production\n"
            + "".join(f"{k}={self.refs[r]}\n" for r, k in rm.IMAGE_ENV_MAP.items()),
        )
        mgr = rm.ReleaseManager(
            platform_root=self.root, environment_file=self.env, release_root=self.state
        )
        self.record = mgr._write_state(
            "legacy", {"images": self.refs, "git_sha": doc["git_sha"]}, rm.ReleaseState.SUCCEEDED
        )
        self.cids = {svc: f"{i:064x}" for i, svc in enumerate(rm.MANAGED_SERVICES, 1)}
        self.calls: list[tuple[str, ...]] = []
        self.rows: Any = [REV]
        self.problem = ""
        self.bind()
        store(self.etc / "harbor-project", PROJECT + "\n")
        self.target = self.candidate(REV)

    def candidate(self, rev: str) -> str:
        raw = json.dumps(release(2, rev=rev)).encode()
        header = descriptor(raw)
        store(self.proof / "manifest.json", raw.decode())
        store(self.proof / "descriptor.json", header.decode())
        return sha(header)

    def bind(self) -> None:
        for file in ("current.json", "versions/legacy/state.json"):
            rm._atomic_write_json(self.state / file, self.record)
        gate = store(self.proof / "release-gate.json", json.dumps(self.gate))
        binding = store(
            self.proof / "baseline.json",
            json.dumps(
                {
                    "current_sha256": handover.digest((self.state / "current.json").read_bytes()),
                    "environment_sha256": handover.digest(self.env.read_bytes()),
                    "gate_sha256": handover.digest(gate.read_bytes()),
                    "control_sha256": handover.control_digest(self.root),
                }
            ),
        )
        store(self.proof / "start-permit", handover.digest(binding.read_bytes()) + "\n")

    def docker(self, *args: str) -> str:
        self.calls.append(args)
        if args[:2] == ("image", "inspect"):
            if self.problem == "missing":
                raise subprocess.CalledProcessError(1, ["sentinel"], stderr="sensitive-fixture")
            return json.dumps(self.cache[args[-1]])
        if args[0] == "ps":
            assert args[-1] == "label=com.docker.compose.project=sms-platform"
            return "\n".join(self.cids.values())
        if args[0] == "inspect":
            rows = []
            for svc, cid in self.cids.items():
                role = handover._service_role(svc)
                mounts = "".join(
                    f"sms-platform_{k}:{v[1]}:true,"
                    for k, v in handover.MOUNTS.items()
                    if svc in v[2]
                )
                rows.append(
                    "|".join(
                        (
                            svc,
                            cid,
                            self.gate["images"][role]["image_id"],
                            self.refs[role],
                            "true",
                            "no",
                            "healthy",
                            mounts,
                        )
                    )
                )
            if self.problem == "duplicate":
                rows[-1] = rows[0]
            if self.problem == "restart":
                rows[0] = rows[0].replace("|no|", "|always|")
            if self.problem == "mount":
                rows[0] = rows[0].replace("pgdata", "other")
            return "\n".join(rows)
        if args[:2] == ("volume", "inspect"):
            rows = []
            for name, (path, _, _) in handover.MOUNTS.items():
                opts = (
                    {"type": "none", "o": "bind", "device": "/var/lib/sms-platform/" + path}
                    if path
                    else None
                )
                rows.append(
                    f"sms-platform_{name}|local|sms-platform|{name}|{json.dumps(opts)}|then"
                )
            if self.problem == "source":
                rows[0] = rows[0].replace("/postgres/", "/other/")
            return "\n".join(rows)
        assert args[:3] == ("exec", self.cids["postgres"], "psql")
        assert "BEGIN READ ONLY" in args and "-X" in args and "-w" in args
        assert args[-3].endswith("FROM public.alembic_version LIMIT 2) AS live")
        if self.problem == "drift":
            self.cids["beat"] = "f" * 64
        if self.problem == "late_hold":
            (self.proof / "hold").touch()
        return json.dumps(self.rows)


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    return Host(tmp_path.resolve(), monkeypatch)


def test_inspect_is_read_only(machine: Host, capsys: pytest.CaptureFixture[str]) -> None:
    def snapshot() -> dict[Path, tuple[bytes, int, int]]:
        return {
            p: (p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns)
            for p in machine.root.parent.rglob("*")
            if p.is_file()
        }

    before = snapshot()
    for target in (None, machine.target):
        args = CHECK if not target else (*CHECK, "--digest", target)
        assert handover.main(args) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["status"] == "legacy_verified" and not result["activation_allowed"]
        assert result["revision"] == REV and result["candidate_digest"] == target
        assert result["baseline_sha256"] == (machine.proof / "start-permit").read_text().strip()
        assert not any(k in result for k in ("images", "containers", "environment", "gate"))
    assert snapshot() == before
    assert [a[0] for a in machine.calls].count("exec") == 2


@pytest.mark.parametrize(
    "rows", [None, [], [None], [""], [REV, REV], [REV, None], [REV + "\n"], ["other"]]
)
def test_ambiguous_revision(machine: Host, rows: Any, capsys: pytest.CaptureFixture[str]) -> None:
    machine.rows = rows
    assert handover.main(CHECK) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["reason"] == "database_revision_mismatch"
    assert "revision" not in result and not result["activation_allowed"]


@pytest.mark.parametrize(
    "failure",
    [
        "duplicate",
        "mount",
        "source",
        "restart",
        "drift",
        "missing",
        "cache",
        "late_hold",
        "no_beat",
        "wrong_project",
        "manifest",
        "head",
        "descriptor",
        "state",
        "edited_wrapper",
        "digest",
        "legacy_commit",
        "gate",
        "env",
        "failed",
        "unsafe_lock",
        "no_lock",
    ],
)
def test_checks_fail_closed(
    machine: Host, failure: str, capsys: pytest.CaptureFixture[str]
) -> None:
    h = machine
    target = h.target
    h.problem = failure
    if failure == "cache":
        h.cache[h.refs["api"]]["Id"] = "sha256:" + "e" * 64
    if failure == "no_beat":
        del h.cids["beat"]
    if failure == "wrong_project":
        store(h.etc / "harbor-project", "registry.example.com/another")
    if failure == "manifest":
        store(h.proof / "manifest.json", "{}")
    if failure == "head":
        target = h.candidate("0002_next")
    if failure == "descriptor":
        target = "sha256:" + "0" * 64
    if failure == "state":
        store(h.state / "versions/legacy/state.json", "{}")
    if failure == "edited_wrapper":
        h.wrapper.write_text("changed")
    if failure == "digest":
        h.record["digest"] = None
        h.bind()
    if failure == "legacy_commit":
        h.gate["candidate_commit"] = "f" * 40
        h.bind()
    if failure == "gate":
        h.gate["images"]["web"]["scan_passed"] = False
        h.bind()
    if failure == "env":
        h.env.write_text(h.env.read_text() + "SMS_API_IMAGE=other\n")
        h.bind()
    if failure == "failed":
        h.record["state"] = "failed"
        h.bind()
    if failure == "unsafe_lock":
        h.lock.chmod(0o644)
    if failure == "no_lock":
        h.lock.unlink()
    assert handover.main((*CHECK, "--digest", target)) == 1
    output = capsys.readouterr()
    assert json.loads(output.out)["status"] == "blocked"
    assert "sensitive-fixture" not in output.out + output.err
    assert not h.events.exists()
    if failure not in {"drift", "late_hold"}:
        assert all(a[0] != "exec" for a in h.calls)
    if failure == "no_lock":
        assert not h.lock.exists()
    if failure == "unsafe_lock":
        assert h.lock.stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("args", list(handover.UNITS))
def test_forwarded_actions_hold_the_same_lock(
    machine: Host, args: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in (
        "DOCKER_HOST",
        "SMS_PLATFORM_ROOT",
        "SMS_RELEASE_ROOT",
        "SMS_RELEASE_INTERNAL_ACTIVE",
        "SMS_PRODUCTION_SMOKE",
        "SMS_SECRETS_MODE",
    ):
        monkeypatch.setenv(key, "untrusted")
    # 首次开机 /run 为空。保护层创建与原入口相同的锁文件。
    machine.lock.unlink()
    machine.run.rmdir()
    assert handover.main(args) == 0
    assert machine.events.read_text() == " ".join(args)
    assert machine.lock.stat().st_mode & 0o777 == 0o600
    machine.events.unlink()
    (machine.proof / "hold").touch()
    if args[0] == "down":
        assert handover.main(args) == 0
        machine.events.unlink()
        (machine.state / "pending.json").touch()
    assert handover.main(args) == 1
    assert not machine.events.exists()


@pytest.mark.parametrize(
    "problem",
    [
        "hold",
        "pending",
        "journal",
        "link",
        "no_permit",
        "wrong_permit",
        "permit_link",
        "hardlink",
        "wrong_mode",
        "proof_link",
        "forged",
        "credentials",
        "changed_config",
        "changed_images",
        "uninstalled",
        "unsafe_parent",
        "missing_gate",
        "malformed_record",
    ],
)
def test_boot_protection_denies_uncertainty(
    machine: Host, problem: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = machine
    permit = h.proof / "start-permit"
    if problem == "hold":
        (h.proof / "hold").touch()
    if problem == "pending":
        (h.state / "pending.json").touch()
    if problem == "journal":
        (h.state / "handover.json").touch()
    if problem == "link":
        (h.state / "pending.json").symlink_to("nonexistent")
    if problem == "no_permit":
        permit.unlink()
    if problem == "wrong_permit":
        permit.write_text("0" * 64 + "\n")
    if problem == "permit_link":
        permit.rename(h.etc / "other")
        permit.symlink_to(h.etc / "other")
    if problem == "hardlink":
        (h.etc / "other").hardlink_to(permit)
    if problem == "wrong_mode":
        permit.chmod(0o640)
    if problem == "proof_link":
        h.proof.rename(h.etc / "other")
        h.proof.symlink_to("other")
    if problem == "forged":
        h.record["state"] = "failed"
        h.bind()
    if problem == "credentials":
        monkeypatch.setenv("SMS_STORAGE_HOST_MOUNTINFO_CREDENTIAL", "1")
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", "/tmp")
    if problem == "changed_config":
        h.env.write_text(h.env.read_text() + "\n")
    if problem == "changed_images":
        h.cache[h.refs["api"]]["RepoDigests"] = []
    if problem == "uninstalled":
        h.entry.unlink()
        h.entry.symlink_to(h.wrapper)
    if problem == "unsafe_parent":
        h.proof.chmod(0o750)
    if problem == "missing_gate":
        (h.proof / "release-gate.json").unlink()
    if problem == "malformed_record":
        store(h.proof / "baseline.json", '{"a":1,"a":2}')
    assert handover.main(UP) == 1
    assert not h.events.exists()
    assert all(call[0] == "image" for call in h.calls)


def test_recheck_after_cache_lookup(machine: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt(old: handover.Baseline) -> None:
        (machine.state / "pending.json").touch()

    monkeypatch.setattr(handover, "images", interrupt)
    assert handover.main(UP) == 1
    assert not machine.events.exists()


def test_competing_holder_blocks_all_operations(machine: Host) -> None:
    with handover.locked(inspect=True):
        for args in (CHECK, *handover.UNITS):
            assert handover.main(args) == 1
    assert not machine.calls and not machine.events.exists()
    assert handover.main(CHECK) == 0


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("inspect", "--digest", "latest"),
        ("inspect", "--sql", "select 1"),
        ("exec", "postgres"),
        ("__locked", "up"),
        ("db-lifecycle", "psql-admin"),
        ("up",),
        ("up", "--build"),
        ("down", "-v"),
        ("release", "upgrade"),
        ("host-lifecycle", "drill"),
        ("permit",),
        ("hold",),
    ],
)
def test_no_general_execution_or_mutation(machine: Host, args: tuple[str, ...]) -> None:
    assert handover.main(args) == 2
    assert not machine.calls and not machine.events.exists()
