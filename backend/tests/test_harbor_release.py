"""在空目录模拟外部命令，保留真实发布状态机、文件权限、清单和命令边界。"""

from __future__ import annotations

import argparse
import http.client
import json
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "deploy/scripts"), str(ROOT / "scripts")]

import harbor_registry as registry  # noqa: E402
import harbor_release as host  # noqa: E402
import promote_harbor as promotion  # noqa: E402
import release_contract as contract  # noqa: E402
import release_manager as rm  # noqa: E402
import release_metadata as meta  # noqa: E402
from harbor_registry import sha  # noqa: E402
from release_contract import ReleaseError  # noqa: E402

PROJECT = "registry.example.com/sms"
REV = "0001_schema_v16"
DATA = contract.data_revisions(ROOT)
CONTROL = contract.control_digest(ROOT)


def store(path: Path, value: str) -> Path:
    path.write_text(value)
    path.chmod(0o600)
    return path


def descriptor(data: bytes) -> bytes:
    return json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": registry.MEDIA,
            "artifactType": registry.ARTIFACT,
            "layers": [{"digest": sha(data), "mediaType": "application/json", "size": len(data)}],
        }
    ).encode()


def release(n: int, *, rev: str = REV, **extra: Any) -> dict[str, Any]:
    commit = str(n) * 40
    doc = {
        "release_id": f"v1.6.0-{commit[:12]}-7-1",
        "git_sha": commit,
        "app_version": "1.6.0",
        "schema_version": 2,
        "schema_revision": rev,
        "migration_revisions": sorted({REV, rev}),
        "control_sha256": CONTROL,
        "gate_sha256": "2" * 64,
        "data_gate_sha256": "3" * 64,
        "workflow_run_id": 7,
        "workflow_run_attempt": 1,
        "data_revisions": DATA,
        "built_at": "2026-01-01T00:00:00+00:00",
        "images": {},
        **extra,
    }
    for role in contract.ROLES:
        seed = (role + (str(n) if role in {"api", "web"} else rev)).encode()
        doc["images"][role] = {
            "ref": f"{PROJECT}/{role}@{sha(seed)}",
            "image_id": sha(b"id" + seed),
        }
    return doc


def image(doc: dict[str, Any], role: str) -> dict[str, Any]:
    return {
        "Id": doc["images"][role]["image_id"],
        "RepoDigests": [doc["images"][role]["ref"]],
        "Os": "linux",
        "Architecture": "amd64",
        "Config": {
            "Labels": {
                "org.opencontainers.image.revision": DATA.get(role, doc["git_sha"]),
                "org.opencontainers.image.version": doc["app_version"],
                "com.sms-platform.schema-revision": doc["schema_revision"],
            }
        },
    }


class Machine:
    def __init__(self, path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = path / "releases"
        self.env = store(path / "platform.env", "ENVIRONMENT=production\n")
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
            (path / leaf).mkdir(parents=True)
        self.project = store(path / "harbor-project", PROJECT + "\n")
        store(path / "release-entry", "https://service.example.com/readyz")
        self.registry: dict[str, tuple[bytes, bytes]] = {}
        self.index: dict[str, dict[str, Any]] = {}
        self.local: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []
        self.fail = ""
        self.revision = REV
        self.backup = True
        self.live = False
        self.m = rm.ReleaseManager(
            platform_root=ROOT,
            environment_file=self.env,
            release_root=self.root,
            readyz_attempts=1,
            compose_runner=self.compose,
            probe_fn=lambda _: True,
        )
        self.host = host.HarborRelease(self.m)
        monkeypatch.setattr(host, "fetch", self.fetch)
        monkeypatch.setattr(host, "_run", self.run)
        monkeypatch.setattr(host, "verify_entry", self.probe)

    def probe(self, url: str) -> None:
        assert url == "https://service.example.com/readyz"
        self.calls.append("https")
        if self.fail == "504":
            self.fail = ""
            raise ReleaseError("504")

    def fetch(self, project: str, digest: str) -> tuple[bytes, bytes]:
        assert project == PROJECT
        return self.registry[digest]

    def add(self, doc: dict[str, Any]) -> str:
        raw = json.dumps(doc).encode()
        header = descriptor(raw)
        for role in contract.ROLES:
            self.index[doc["images"][role]["ref"]] = image(doc, role)
        self.registry[sha(header)] = (header, raw)
        return sha(header)

    def approve(self, digest: str, action: str = "upgrade", **extra: Any) -> None:
        current = self.host._current()
        store(
            self.env.parent / "release-approval.json",
            json.dumps(
                {
                    "digest": digest,
                    "from_digest": current["digest"] if current else None,
                    "operation": action,
                    "expires_at": "2099-01-01T00:00:00Z",
                    "evidence_sha256": "f" * 64,
                    "rollback_compatible": True,
                    **extra,
                }
            ),
        )

    def call(self, command: str, **args: Any) -> dict[str, Any]:
        ns = argparse.Namespace(subcommand=command, **{"release_id": None, **args})
        return self.host.dispatch(ns)[1]

    def install(self) -> str:
        digest = self.add(release(1))
        self.approve(digest, "bootstrap")
        self.call("prefetch", digest=digest)
        result = self.call("bootstrap", digest=digest, confirm_empty_host=True)
        assert result["state"] == "succeeded"
        self.calls.clear()
        return digest

    def run(self, *args: str, timeout: int = 60) -> str:
        self.calls.append(" ".join(args))
        if args[1] == "pull":
            ref = args[-1]
            if self.fail == "pull" and "/redis@" in ref:
                raise ReleaseError("last image unavailable")
            self.local[ref] = self.index[ref]
            return ""
        if args[1] == "image":
            return json.dumps([self.local[args[-1]]] if args[-1] in self.local else [])
        if args[1] == "db-lifecycle":
            assert args[-1] == "release-revision"
            return self.revision
        if args[1] == "host-lifecycle":
            current = self.host._current()
            assert current
            return json.dumps(
                {
                    "status": "healthy",
                    "latest_backup": {
                        "snapshot_id": "snapshot",
                        "integrity_verified": self.backup,
                        "release_digest": current["digest"],
                    },
                }
            )
        ids = {name: sha(name.encode())[7:] for name in rm.MANAGED_SERVICES}
        if args[1] == "volume":
            return ""
        if args[1] == "ps":
            return "\n".join(ids.values()) if self.live else ""
        assert args[1] == "inspect"
        env = dict(s.split("=", 1) for s in self.env.read_text().splitlines())

        def row(svc: str) -> str:
            ref = env[rm.IMAGE_ENV_MAP[host._service_role(svc)]]
            config = self.index[ref]["Id"]
            return f"{svc} {ids[svc]} {config} true"

        return "\n".join(row(svc) for svc in ids if self.fail != svc)

    def compose(self, cmd: Sequence[str]) -> None:
        self.calls.append(" ".join(cmd[1:]))
        if cmd[-1] == "migrate" and self.fail == "migration":
            raise rm.ReleaseError("migration failed")
        if "up" in cmd:
            assert "--no-deps" in cmd
            if "api" in cmd and self.fail == "api-start":
                self.fail = ""
                raise rm.ReleaseError("API did not start")
            if "api" in cmd and self.fail == "power":
                self.fail = ""
                raise KeyboardInterrupt
            self.live = True


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    return Machine(tmp_path, monkeypatch)


def test_release_full_path_and_offline_rollback(machine: Machine) -> None:
    first = machine.install()
    second = machine.add(release(2))
    machine.approve(second)
    machine.call("prefetch", digest=second)
    prepared = machine.call("prepare", digest=second)
    assert machine.call("prepare", digest=second)["binding"] == prepared["binding"]
    machine.registry.clear()
    machine.calls.clear()
    active = machine.call("activate", release_id=prepared["release_id"])
    assert active["digest"] == second
    assert not any(
        "pull" in s or "migrate" in s or "up -d --no-deps postgres" in s for s in machine.calls
    )
    assert "probe-workers" in machine.calls
    assert machine.call("status")["runtime_verified"]
    assert machine.call("start-gate")["status"] == "passed"
    machine.approve(first, "rollback")
    assert machine.call("rollback")["digest"] == first
    assert machine.call("status")["previous"]["digest"] == second
    assert not any("pull" in s for s in machine.calls)
    identity = host.snapshot_identity(machine.env, ROOT, machine.root)
    assert identity["git_sha"] == "1" * 40 and identity["digest"] == first
    machine.fail = "beat"
    assert machine.call("status")["status"] == "runtime_mismatch"


@pytest.mark.parametrize(
    "failure",
    [
        "pull",
        "backup",
        "old-db",
        "wrong-architecture",
        "expired",
        "foreign",
        "controls",
        "registry",
        "old-cache",
        "worker-bulk",
    ],
)
def test_failed_preflight_preserves_live_host(machine: Machine, failure: str) -> None:
    first = machine.install()
    doc = release(2)
    options: dict[str, Any] = {}
    if failure == "foreign":
        doc["images"]["web"]["ref"] = doc["images"]["web"]["ref"].replace("/sms/", "/else/")
    elif failure == "controls":
        doc["control_sha256"] = "0" * 64
    elif failure == "expired":
        options["expires_at"] = "2020-01-01T00:00:00Z"
    elif failure == "old-db":
        machine.revision = "0084_auth_security_and_ad_freshness"
    elif failure == "backup":
        machine.backup = False
    elif failure == "old-cache":
        del machine.local[release(1)["images"]["api"]["ref"]]
    digest = machine.add(doc)
    machine.approve(digest, **options)
    if failure == "wrong-architecture":
        machine.index[doc["images"]["web"]["ref"]]["Architecture"] = "arm64"
    if failure == "registry":
        header, data = machine.registry[digest]
        machine.registry[digest] = (header, data + b"\n")
    machine.fail = failure
    env = machine.env.read_bytes()
    current = machine.m.current_path.read_bytes()
    with pytest.raises(ReleaseError):
        machine.call("prefetch", digest=digest)
        machine.call("upgrade", digest=digest)
    assert machine.env.read_bytes() == env and machine.m.current_path.read_bytes() == current
    assert not machine.host.pending.exists()
    assert not any("release-stop" in s or "migrate" in s or "up -d" in s for s in machine.calls)
    if failure == "pull":
        assert sum("docker pull" in s for s in machine.calls) == 4
        assert machine.call("start-gate")["release_id"] == release(1)["release_id"]
        assert machine.call("status")["current"]["digest"] == first


@pytest.mark.parametrize("fail", ["api-start", "504"])
def test_compatible_application_failure_restores_known_good(machine: Machine, fail: str) -> None:
    first = machine.install()
    env = machine.env.read_bytes()
    digest = machine.add(release(2))
    machine.approve(digest)
    machine.call("prefetch", digest=digest)
    machine.fail = fail
    with pytest.raises(ReleaseError, match="restored previous"):
        machine.call("upgrade", digest=digest)
    assert machine.env.read_bytes() == env
    assert machine.call("status")["current"]["digest"] == first
    assert machine.calls.count("https") == 1 + (fail == "504")
    machine.approve(digest, "rollback")
    with pytest.raises(ReleaseError, match="previously successful"):
        machine.call("rollback", release_id=release(2)["release_id"])


def test_migration_failure_cannot_restart_or_replay(machine: Machine) -> None:
    first = machine.install()
    digest = machine.add(release(2, rev="0002_head"))
    machine.approve(digest)
    machine.call("prefetch", digest=digest)
    with pytest.raises(ReleaseError, match="maintenance"):
        machine.call("upgrade", digest=digest)
    machine.approve(digest, "maintenance")
    machine.fail = "migration"
    with pytest.raises(ReleaseError, match="interrupted"):
        machine.call("upgrade", digest=digest)
    with pytest.raises(ReleaseError, match="unfinished"):
        machine.call("start-gate")
    assert machine.call("status")["current"]["digest"] == first
    assert machine.call("recover")["pending"]["phase"] == "migrating"
    machine.approve(first, "recover")
    with pytest.raises(ReleaseError, match="incompatible"):
        machine.call("recover", release_id=release(1)["release_id"])
    assert machine.calls.count("run --rm migrate") == 1
    assert not any("up -d" in s for s in machine.calls)


def test_power_loss_requires_explicit_compatible_recovery(machine: Machine) -> None:
    first = machine.install()
    digest = machine.add(release(2))
    machine.approve(digest)
    machine.call("prefetch", digest=digest)
    machine.fail = "power"
    with pytest.raises(KeyboardInterrupt):
        machine.call("upgrade", digest=digest)
    assert machine.call("recover")["pending"]["phase"] == "starting_applications"
    with pytest.raises(ReleaseError, match="approval"):
        machine.call("recover", release_id=release(1)["release_id"])
    machine.approve(first, "recover")
    machine.call("recover", release_id=release(1)["release_id"])
    assert not machine.host.pending.exists()
    assert machine.call("status")["current"]["digest"] == first


def test_recheck_on_activate_and_startup(machine: Machine) -> None:
    machine.install()
    digest = machine.add(release(2))
    machine.approve(digest)
    machine.call("prefetch", digest=digest)
    pending = machine.call("prepare", digest=digest)
    machine.env.write_text(machine.env.read_text() + "DEBUG=0\n")
    with pytest.raises(ReleaseError, match="drifted"):
        machine.call("activate", release_id=pending["release_id"])
    machine.env.write_text(machine.env.read_text() + "SMS_API_IMAGE=:latest\n")
    with pytest.raises(ReleaseError, match="reference mismatch"):
        machine.call("start-gate")


def test_refuse_dirty_bootstrap_and_legacy_manifest(machine: Machine) -> None:
    digest = machine.add(release(1))
    machine.approve(digest, "bootstrap")
    machine.call("prefetch", digest=digest)
    (machine.root.parent / "postgres/pgdata/PG_VERSION").touch()
    with pytest.raises(ReleaseError, match="persistent data"):
        machine.call("bootstrap", digest=digest, confirm_empty_host=True)
    with pytest.raises(ReleaseError, match="approved digest"):
        machine.call("prepare", digest=None)
    with pytest.raises(ReleaseError, match="bootstrap"):
        machine.call("prepare", digest=digest)
    for op in ["status", "start-gate"]:
        assert (
            rm.main(
                [
                    "--root",
                    str(ROOT),
                    "--release-root",
                    str(machine.root),
                    "--environment-file",
                    str(machine.env),
                    op,
                ]
            )
            == 1
        )


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "duplicate",
        "role",
        "digest",
        "revision",
        "version",
        "id",
        "source",
        "size",
        "workflow",
        "tag",
        "wrong-schema",
    ],
)
def test_strict_manifest(case: str) -> None:
    doc = release(1)
    if case == "missing":
        del doc["images"]["web"]
    if case == "role":
        doc["images"]["api"] = doc["images"]["postgres"]
    if case == "digest":
        doc["images"]["web"]["ref"] = "registry.example.com/sms/web:latest"
    if case == "revision":
        doc["migration_revisions"] = [REV, REV]
    if case == "version":
        doc["app_version"] = "bad"
    if case == "id":
        doc["images"]["redis"]["image_id"] = "sha256:abc"
    if case == "source":
        doc["data_revisions"] = {}
    if case == "workflow":
        doc["workflow_run_attempt"] = False
    if case == "tag":
        doc["release_id"] = "other"
    if case == "wrong-schema":
        doc["schema_version"] = 1
    raw = json.dumps(doc).encode()
    if case == "duplicate":
        raw = b'{"git_sha":"other",' + raw[1:]
    if case == "size":
        raw += b" " * 65536
    header = descriptor(raw)
    with pytest.raises(ReleaseError):
        registry.verify_pair(PROJECT, sha(header), header, raw)


def test_registry_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = store(tmp_path / "project", PROJECT)
    project.chmod(0o644)
    with pytest.raises(ReleaseError):
        contract.harbor_project(project)
    link = tmp_path / "link"
    link.symlink_to(project)
    with pytest.raises(ReleaseError):
        contract.harbor_project(link)
    with pytest.raises(ReleaseError):
        contract.harbor_project(store(project, "https://" + PROJECT))
    with pytest.raises(ReleaseError):
        contract.harbor_project(store(project, "x" * 65537))
    responses: list[tuple[int, bytes, bytes]] = []

    def fake_run(args: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        if args[1] == "push":
            (kw["cwd"] / "descriptor.json").write_bytes(header)
        code, out, err = responses.pop(0)
        return subprocess.CompletedProcess(args, code, out, err)

    monkeypatch.setattr(subprocess, "run", fake_run)
    doc = release(1)
    raw = json.dumps(doc).encode()
    header = descriptor(raw)
    digest = sha(header)
    desc = json.dumps({"digest": digest}).encode()
    tag = f"{PROJECT}/release:{doc['release_id']}"
    responses.extend(
        [
            (1, b"", b"authentication failed"),
            (1, b"", f'failed to find "{tag}": {tag}: not found'.encode()),
            (0, b"", b""),
            (0, desc, b""),
            (0, header, b""),
            (0, raw, b""),
        ]
    )
    with pytest.raises(ReleaseError, match="lookup"):
        registry.resolve("v1")
    assert registry.publish_manifest(PROJECT, doc["release_id"], raw, doc["built_at"]) == digest
    responses.extend([(0, desc, b""), (0, header, b""), (0, raw, b"")])
    with pytest.raises(ReleaseError, match="already binds"):
        registry.publish_manifest(PROJECT, doc["release_id"], raw + b" ", doc["built_at"])
    with pytest.raises(ReleaseError):
        registry.fetch(PROJECT, "latest")
    responses.append((0, header + b"x", b""))
    with pytest.raises(ReleaseError):
        registry.fetch(PROJECT, digest)
    assert not responses


def build_gate(output: Path, doc: dict[str, Any]) -> dict[str, Any]:
    for name in ("images", "scans", "sboms"):
        (output / name).mkdir()
    images = {}
    for role in contract.ROLES:
        arc = store(output / "images" / (role + ".tar"), role)
        scan = store(output / "scans" / (role + ".json"), "{}")
        store(output / "sboms" / (role + ".cdx.json"), "{}")
        images[role] = {
            "scan_passed": True,
            "ref": f"sms-platform-release-{role}:{doc['git_sha']}",
            "archive_sha256": promotion.sha256(arc),
            "scan_report_sha256": promotion.sha256(scan),
            "image_id": doc["images"][role]["image_id"],
        }
    source = meta.collect_release_metadata(
        ROOT,
        commit=doc["git_sha"],
        workflow_repository=promotion.REPO,
        workflow_run_id=7,
        workflow_run_attempt=1,
        sboms={r: output / "sboms" / f"{r}.cdx.json" for r in contract.ROLES},
    ).as_json()
    source.update(
        migration_revisions=meta.migration_graph(ROOT)[1],
        control_sha256=CONTROL,
        data_revisions=DATA,
    )
    gate = {
        "schema_version": 1,
        "gate_type": "release",
        "passed": True,
        "candidate_commit": doc["git_sha"],
        "source": source,
        "promotion_source": None,
        "images": images,
        "generated_at": doc["built_at"],
    }
    store(output / "release-gate.json", json.dumps(gate))
    store(
        output / "data-images.json",
        json.dumps(
            {
                "gate_type": "data_images",
                "schema_version": 1,
                "passed": True,
                "candidate_commit": doc["git_sha"],
                "images": {
                    role: {"image_id": images[role]["image_id"], "platform": "linux/amd64"}
                    for role in ("postgres", "redis")
                },
            }
        ),
    )
    return gate


@pytest.mark.parametrize("path", ["images/redis.tar", "scans/redis.json", "sboms/redis.cdx.json"])
def test_tampered_evidence(tmp_path: Path, path: str) -> None:
    doc = release(1)
    build_gate(tmp_path, doc)
    store(tmp_path / path, "different")
    with pytest.raises(ReleaseError):
        promotion.candidate(tmp_path, doc["git_sha"], 7, 1)


def test_promotion_attestation_and_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 此用例从当前仓库生成真实发布元数据，模拟镜像的标签也必须指向同一 head。
    head, revisions = meta.migration_graph(ROOT)
    doc = release(1, rev=head, migration_revisions=revisions)
    project = store(tmp_path / "harbor-project", PROJECT)
    seen: list[str] = []
    commit = doc["git_sha"]
    populated = {"redis"}

    def lookup(tag: str) -> str | None:
        role = tag.split("/")[-1].split(":")[0]
        return doc["images"][role]["ref"].split("@")[1] if role in populated else None

    def run(*cmd: str, **kw: Any) -> str:
        seen.append(" ".join(cmd))
        if cmd[:2] == ("git", "rev-parse"):
            return str(commit)
        if cmd[:2] == ("gh", "api"):
            return json.dumps(
                {
                    "run_attempt": 1,
                    "head_sha": commit,
                    "path": promotion.WORKFLOW,
                    "id": 7,
                    "status": "completed",
                    "conclusion": "success",
                    "event": "workflow_dispatch",
                    "head_branch": "main",
                }
            )
        if cmd[:3] == ("gh", "run", "download"):
            build_gate(Path(cmd[-1]), doc)
        if cmd[:3] == ("docker", "image", "inspect"):
            if "--format" in cmd:
                role = cmd[-1].split(":")[0].split("-")[-1]
                return str(doc["images"][role]["image_id"])
            return json.dumps([image(doc, cmd[-1].split("/")[-1].split("@")[0])])
        if cmd[:3] == ("docker", "image", "push"):
            populated.add(cmd[-1].split("/")[-1].split(":")[0])
        if cmd[0] == "bash":
            source = Path(kw["extra"]["RELEASE_SOURCE_REPORT"])
            store(
                Path(cmd[-1]),
                json.dumps(
                    {
                        "promotion_source": {"sha256": promotion.sha256(source)},
                        "passed": True,
                        "images": doc["images"],
                    }
                ),
            )
        return ""

    def publish(project: str, release_id: str, raw: bytes, created: str) -> str:
        assert project == PROJECT and populated == set(contract.ROLES)
        assert release_id == doc["release_id"] and created == doc["built_at"]
        return sha(descriptor(raw))

    monkeypatch.setattr(promotion, "run", run)
    monkeypatch.setattr(promotion, "resolve", lookup)
    monkeypatch.setattr(promotion, "publish_manifest", publish)
    monkeypatch.setenv("SMS_DOCKER_ACCESS", "authenticated")
    monkeypatch.delenv("SMS_DOCKER_PUBLIC_SESSION", raising=False)
    result = promotion.promote(tmp_path / "check", project, 7, verify_only=True)
    assert result["state"] == "verified" and not any(s.startswith("docker") for s in seen)
    result = promotion.promote(tmp_path / "one", project, 7, verify_only=False)
    assert result["state"] == "promoted"
    assert sum(s.startswith("docker image push") for s in seen) == 3
    assert any("--require-full" in s for s in seen)
    assert any(
        "--deny-self-hosted-runners" in s
        and "--source-ref refs/heads/main" in s
        and "--signer-digest " + commit in s
        for s in seen
    )
    assert promotion.promote(tmp_path / "two", project, 7, verify_only=False) == result
    assert sum(s.startswith("docker image push") for s in seen) == 3
    monkeypatch.setenv("SMS_DOCKER_PUBLIC_SESSION", "1")
    with pytest.raises(ReleaseError, match="authenticated"):
        promotion.promote(tmp_path / "no", project, 7, verify_only=False)


def test_https_entry_rejects_redirects_and_504(monkeypatch: pytest.MonkeyPatch) -> None:
    class Conn:
        status = 200

        def __init__(self, name: str, port: int, timeout: int) -> None:
            assert (name, port, timeout) == ("service.example.com", 443, 10)

        def request(self, method: str, path: str) -> None:
            assert method == "GET" and path in ("/readyz", "/login")

        def getheader(self, name: str, default: str) -> str:
            return "text/html; charset=utf-8"

        def getresponse(self) -> Conn:
            return self

        def close(self) -> None:
            pass

    monkeypatch.setattr(http.client, "HTTPSConnection", Conn)
    url = "https://service.example.com/readyz"
    host.verify_entry(url)
    for code in (302, 504):
        Conn.status = code
        with pytest.raises(ReleaseError):
            host.verify_entry(url)
    with pytest.raises(ReleaseError):
        host.verify_entry("http://service.example.com/readyz")


def test_no_legacy_production_fallback(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SMS_LIFECYCLE_LOCK_FD", raising=False)
    before = machine.env.read_bytes()
    args = ["--environment-file", str(machine.env), "--release-root", str(machine.root)]
    assert rm.main([*args, "prepare", "--manifest", str(machine.project)]) == 1
    assert rm.main([*args, "prefetch", "--digest", "latest"]) == 1
    assert machine.env.read_bytes() == before


def test_shell_prepare_with_real_lock_and_offline_activation(tmp_path: Path) -> None:
    """保持 Bash、锁、Python CLI 和子进程边界，模拟 Docker、仓库、健康探针。"""
    from tests.test_sms_compose_script import _run, _setup_sandbox_root, _write_exec

    project, env, log = _setup_sandbox_root(tmp_path, prod=True)
    for leaf in (
        "harbor_registry.py", "harbor_release.py", "release_contract.py",
        "compatible_rolling.py", "rolling_service.py",
    ):
        shutil.copy2(ROOT / "deploy/scripts" / leaf, project / "deploy/scripts" / leaf)
    for leaf in ("deploy/provision-db-roles.sh", "deploy/initdb/01-create-app-role.sh"):
        (project / leaf).parent.mkdir(exist_ok=True)
        (project / leaf).touch()
    _write_exec(
        project / "deploy/scripts/lifecycle_manager.py",
        'print(\'{"status":"healthy","latest_backup":'
        '{"snapshot_id":"backup","integrity_verified":true}}\')\n',
    )
    store(project / "harbor-project", PROJECT)
    store(project / "release-entry", "https://service.example.com/readyz")
    control = contract.control_digest(project)
    current = release(1, control_sha256=control)
    target = release(2, control_sha256=control)
    root = Path(env["SMS_RELEASE_ROOT"])
    index = {}
    old: dict[str, Any] = {}
    digest = ""
    for doc in (current, target):
        raw = json.dumps(doc).encode()
        header = descriptor(raw)
        digest = sha(header)
        for role in contract.ROLES:
            index[doc["images"][role]["ref"]] = image(doc, role)
        if doc is current:
            cache = root / "cache" / digest[7:]
            cache.mkdir(parents=True)
            store(cache / "descriptor.json", header.decode())
            store(cache / "manifest.json", raw.decode())
            state = registry.verify_pair(PROJECT, digest, header, raw)
            manager = rm.ReleaseManager(
                platform_root=project, environment_file=project / ".env", release_root=root
            )
            manager._update_env_images(state["images"])
            old = host.HarborRelease(manager)._state(state, "succeeded")
            store(root / "current.json", json.dumps(old))
        else:
            store(tmp_path / "descriptor", header.decode())
            store(tmp_path / "manifest", raw.decode())
    store(
        project / "release-approval.json",
        json.dumps(
            {
                "digest": digest,
                "from_digest": old["digest"],
                "operation": "upgrade",
                "expires_at": "2099-01-01T00:00:00Z",
                "evidence_sha256": "a" * 64,
                "rollback_compatible": False,
            }
        ),
    )
    store(tmp_path / "images", json.dumps(index))
    ids = {svc: sha(svc.encode())[7:] for svc in rm.MANAGED_SERVICES}
    rows = []
    for svc, cid in ids.items():
        rows.append(f"{svc} {cid} {current['images'][host._service_role(svc)]['image_id']} true")
    store(tmp_path / "ps", "\n".join(ids.values()))
    store(tmp_path / "inspect", "\n".join(rows))
    _write_exec(
        tmp_path / "bin/oras",
        """#!/usr/bin/env python3
import pathlib,sys
root=pathlib.Path(__file__).resolve().parents[1]
name="descriptor" if sys.argv[1]=="manifest" else "manifest"
sys.stdout.buffer.write((root/name).read_bytes())
""",
    )
    _write_exec(
        tmp_path / "bin/docker",
        """#!/usr/bin/env python3
import json,os,pathlib,sys
args=sys.argv[1:]
root=pathlib.Path(__file__).resolve().parents[1]
with open(os.environ["CALL_LOG"],"a") as log:
    print(*args,file=log)
if args[0]=="image":
    print(json.dumps([json.loads((root/"images").read_text())[args[-1]]]))
elif args[0] in ("ps","inspect"):
    print((root/args[0]).read_text())
elif "alembic_version" in args[-1]:
    print(os.environ.get("TEST_DATABASE_REVISION", "0001_schema_v16"))
elif args[0]=="pull" and "/redis@" in args[-1] and os.environ.get("FAIL_PULL"):
    sys.exit(1)
elif "up" in args and "--no-deps" in args and os.environ.get("FAIL_APP_START"):
    sys.exit(1)
""",
    )
    before = (project / ".env").read_bytes()
    for revision in ("0000_legacy", "", REV + "\n0002_fork"):
        log.write_text("")
        result = _run(
            project, {**env, "TEST_DATABASE_REVISION": revision}, "up", "-d", "--remove-orphans"
        )
        assert result.returncode != 0
        calls = log.read_text()
        assert "--wait-timeout 180 postgres redis redis-auth redis-control" in calls
        assert "alembic_version" in calls and "worker-realtime" not in calls
        assert " migrate" not in calls and "pull --platform" not in calls
    log.write_text("")
    result = _run(project, env, "up", "-d", "--remove-orphans")
    assert result.returncode == 0, result.stdout + result.stderr
    calls = log.read_text()
    assert (
        calls.index("--wait-timeout")
        < calls.index("alembic_version")
        < calls.index("worker-realtime")
    )
    assert calls.count("up --no-build --pull never --no-deps") == 2
    assert " migrate" not in calls and "pull --platform" not in calls
    log.write_text("")
    result = _run(project, env, "up", "-d", "postgres")
    assert result.returncode == 0
    assert "alembic_version" not in log.read_text() and "worker-realtime" not in log.read_text()
    assert _run(project, env, "up", "-d", "migrate").returncode == 2
    assert _run(project, env, "run", "--rm", "migrate").returncode == 2
    assert " migrate" not in log.read_text()
    request = ("release", "prepare", "--digest", digest)
    assert _run(project, env, "release", "upgrade", "--digest", "latest").returncode == 2
    assert _run(project, {**env, "FAIL_PULL": "1"}, *request).returncode != 0
    assert (project / ".env").read_bytes() == before and not (root / "pending.json").exists()
    result = _run(project, env, *request)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["state"] == "prepared"
    assert (project / ".env").read_bytes() == before
    log.write_text("")
    result = _run(
        project,
        {**env, "FAIL_APP_START": "1"},
        "release",
        "activate",
        "--release-id",
        target["release_id"],
    )
    assert result.returncode != 0
    assert json.loads((root / "pending.json").read_text())["phase"] == "starting_applications"
    assert json.loads((root / "current.json").read_text()) == old
    calls = log.read_text()
    assert "pull --platform" not in calls and "--pull never" in calls
    assert "stop --timeout 120" in calls
    assert _run(project, env, "up", "-d").returncode != 0
    report = _run(project, env, "release", "recover")
    assert report.returncode == 0, report.stdout + report.stderr
    assert json.loads(report.stdout)["database_revision"] == REV


def test_backup_and_restore_match_release(
    machine: Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import lifecycle_manager as lifecycle
    import restore_drill as restore

    from tests.test_lifecycle_manager import FakeLifecycleRunner, make_fixture

    first = machine.install()
    path = tmp_path / "fixture"
    _, password, config = make_fixture(path)
    identity = host.snapshot_identity(machine.env, ROOT, machine.root)
    monkeypatch.setattr(host, "snapshot_identity", lambda *_: identity)
    store(path / "harbor-project", PROJECT)
    runner = FakeLifecycleRunner()
    mgr = lifecycle.LifecycleManager(
        config, passphrase_file=password, runner=runner, allow_current_owner=True
    )
    result = mgr.backup()
    folder = mgr.snapshots_dir / str(result["snapshot_id"])
    record = json.loads((folder / "manifest.json").read_text())
    assert record["schema_version"] == 2 and record["release"]["digest"] == first
    assert record["git_commit"] != record["release"]["git_sha"]
    assert mgr.status(require_restore=False)[0] == 0
    monkeypatch.setenv("DRILL_ENV", "1")
    with pytest.raises(restore.RestoreCommandFailure, match="restored revision"):
        mgr.drill()
    previous = runner.run

    def run(args: Sequence[str], **kw: Any) -> str:
        if args[-1] == "SELECT version_num FROM public.alembic_version;":
            return REV
        return previous(args, **kw)

    monkeypatch.setattr(runner, "run", run)
    assert mgr.drill()["status"] == "verified"
    ledger = json.loads(mgr.state_path.read_text())
    ledger["latest_backup"]["release_digest"] = "sha256:" + "9" * 64
    store(mgr.state_path, json.dumps(ledger))
    assert mgr.status(require_restore=False)[0] != 0
    record["release"]["git_sha"] = "d" * 40
    store(folder / "manifest.json", json.dumps(record))
    with pytest.raises(ValueError, match="identity"):
        restore.validate_snapshot_bundle(
            folder / "sms.dump.enc", folder / "manifest.json", expected_uid=None, expected_gid=None
        )


def test_staging_verify_is_read_only(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    before = machine.env.read_bytes()
    digest = machine.add(release(1))
    machine.m.mode = "development"
    monkeypatch.setenv("SMS_DOCKER_ACCESS", "authenticated")
    monkeypatch.setenv("SMS_DOCKER_PUBLIC_SESSION", "1")
    with pytest.raises(ReleaseError):
        machine.call("verify", digest=digest)
    monkeypatch.delenv("SMS_DOCKER_PUBLIC_SESSION")
    receipt = machine.call("verify", digest=digest)
    assert receipt["state"] == "images_verified" and receipt["digest"] == digest
    assert machine.env.read_bytes() == before and not machine.root.exists()
    assert sum(s.startswith("docker pull") for s in machine.calls) == 4


def test_untrusted_persistence_result(machine: Machine, tmp_path: Path) -> None:
    doc = release(1)
    build_gate(tmp_path, doc)
    path = tmp_path / "data-images.json"
    proof = json.loads(path.read_text())
    proof["images"]["postgres"]["image_id"] = sha(b"wrong-image")
    store(path, json.dumps(proof))
    with pytest.raises(ReleaseError, match="persistence"):
        promotion.candidate(tmp_path, doc["git_sha"], 7, 1)


def test_reject_unknown_baseline_and_tampered_cache(machine: Machine) -> None:
    machine.install()
    db = release(2, rev="0002_new", migration_revisions=["0002_new"])
    digest = machine.add(db)
    machine.approve(digest, "maintenance")
    machine.call("prefetch", digest=digest)
    with pytest.raises(ReleaseError, match="migration graph"):
        machine.call("prepare", digest=digest)
    cache = machine.host._cache(digest)
    (cache / "manifest.json").write_text("{}")
    with pytest.raises(ReleaseError, match="OCI release layer"):
        machine.call("prepare", digest=digest)
    assert not machine.host.pending.exists()


def test_promotion_fails_before_registry_access_on_failed_attestation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def run(*cmd: str, **kw: Any) -> str:
        calls.append(cmd[0])
        if cmd[:2] == ("git", "rev-parse"):
            return "1" * 40
        if cmd[:2] == ("gh", "api"):
            return json.dumps(
                {
                    "run_attempt": 1,
                    "head_sha": "1" * 40,
                    "path": promotion.WORKFLOW,
                    "id": 7,
                    "status": "completed",
                    "conclusion": "success",
                    "event": "push",
                    "head_branch": "v" + (ROOT / "VERSION").read_text().strip(),
                }
            )
        if cmd[:3] == ("gh", "run", "download"):
            build_gate(Path(cmd[-1]), release(1))
        if cmd[:3] == ("gh", "attestation", "verify"):
            raise ReleaseError("attestation unavailable")
        return ""

    monkeypatch.setattr(promotion, "run", run)
    monkeypatch.setenv("SMS_DOCKER_ACCESS", "authenticated")
    monkeypatch.delenv("SMS_DOCKER_PUBLIC_SESSION", raising=False)
    with pytest.raises(ReleaseError, match="attestation"):
        promotion.promote(
            tmp_path / "evidence", store(tmp_path / "project", PROJECT), 7, verify_only=False
        )
    assert "docker" not in calls and "oras" not in calls
    assert not (tmp_path / "evidence/manifest.json").exists()

def test_rolling_is_disjoint_from_ordinary_stop_path(machine: Machine) -> None:
    before = machine.env.read_bytes()
    with pytest.raises(ReleaseError, match="stop-and-replace"):
        machine.host._apply({}, {"operation": "compatible_rolling"}, migrate=False)
    assert machine.env.read_bytes() == before
    p = {"images": dict(api="one", web="web", postgres="pg", redis="redis"),
         "schema_revision": contract.PRE_NOTIFY}
    target = {
        **p, "images": {**p["images"], "api": "two"},
        "migration_revisions": [contract.PRE_NOTIFY],
    }
    approval = {"operation": contract.ROLLING, "rollback_compatible": True}
    assert machine.host._policy(target, p, approval) is False
    with pytest.raises(ReleaseError):
        machine.host._policy(target, p, {**approval, "rollback_compatible": False})


@pytest.mark.parametrize("fault", ("none","503","reentry","mismatch"))
def test_approved_rolling_activation_binds_windows_and_runtime(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    """经过 Harbor 预拉取、授权、离线切换、回退和持久化恢复的同一入口。"""
    import hashlib
    from collections.abc import Callable

    from api_upstream import bootstrap, read_slot

    machine.revision = contract.PRE_NOTIFY
    old = release(1, rev=machine.revision)
    new = release(2, rev=machine.revision)
    before = machine.add(old)
    machine.approve(before, "bootstrap")
    machine.call("prefetch", digest=before)
    machine.call("bootstrap", digest=before, confirm_empty_host=True)
    machine.calls.clear()
    goal = machine.add(new)
    evidence = json.dumps({
        "from_digest": before, "digest": goal, "previous_control":CONTROL,
        "control_sha256":CONTROL, "web_image_id":new["images"]["web"]["image_id"],
        "redis_image_id":new["images"]["redis"]["image_id"],
        "upstream":"api", "sockets":"0600", "aof":"verified", "W":"a"*64,"R":"b"*64,
    })
    store(machine.env.parent/"release-windows.json",evidence)
    machine.approve(goal,contract.ROLLING,evidence_sha256=hashlib.sha256(evidence.encode()).hexdigest())
    machine.call("prefetch", digest=goal)
    machine.m._update_env_images({"web":new["images"]["web"]["ref"]})
    machine.host.upstream=machine.root/"proxy"
    bootstrap(machine.host.upstream)
    prepared=machine.call("prepare",digest=goal)
    if fault=="mismatch":
        store(machine.env.parent/"release-windows.json",evidence+" ")
        with pytest.raises(ReleaseError,match="evidence"):
            machine.call("activate",release_id=prepared["release_id"])
        assert not machine.host.pending.exists()
        return
    actions: list[str]=[]
    slots={
        "api":host.Instance(sha(b"api")[7:],old["images"]["api"]["image_id"]),
        "web":host.Instance(sha(b"web")[7:],new["images"]["web"]["image_id"]),
    }

    class Live:
        def __init__(self, project: str, call: object, start: Callable[[],None],
                     primary: Callable[[str],None]) -> None:
            self.boot,self.recreate = start, primary

        def current(self,slot: str) -> host.Instance | None:
            return slots.get(slot)

        def ready(self,slot: str, *, warmup: bool=False) -> None:
            if slot=="api-next" and fault=="503":
                raise ReleaseError("503")

        def start(self) -> None:
            self.boot()
            slots["api-next"]=host.Instance("c"*64,new["images"]["api"]["image_id"],goal)

        def primary(self,image_id: str) -> None:
            self.recreate(image_id)
            slots["api"]=host.Instance("d"*64,image_id)

        def validate(self, slot: str) -> None:
            assert read_slot(machine.host.upstream) == slot
            actions.append("test")

        def reload(self) -> str:
            if not actions.count("reload") and fault=="reentry":
                actions.append("reload")
                raise KeyboardInterrupt
            actions.append("reload")
            return "17"

        def drain(self,workers: str) -> None:
            actions.append("drain")

        def routed(self,slot: str) -> None:
            assert read_slot(machine.host.upstream)==slot
            actions.append("200:"+slot)

        def remove(self,cid: str) -> None:
            assert slots.pop("api-next").cid==cid
            actions.append("removed")

    monkeypatch.setattr(host,"DockerRuntime", Live)
    rid = prepared["release_id"]
    if fault=="reentry":
        with pytest.raises(KeyboardInterrupt):
            machine.call("activate",release_id=rid)
        pending=machine.call("recover")
        assert pending["pending"]["rolling"]["stage"]=="reloading"
        machine.approve(goal,"recover")
        machine.call("recover",release_id=rid)
    elif fault=="503":
        with pytest.raises(ReleaseError,match="previous release restored"):
            machine.call("activate",release_id=rid)
        assert "200:api-next" not in actions
    else:
        machine.call("activate",release_id=rid)
    assert not any("release-stop" in cmd or "migrate" in cmd for cmd in machine.calls)
    assert not machine.host.pending.exists()
    assert actions[-1]=="removed"
    assert machine.call("status")["runtime_verified"]
    assert machine.call("status")["current"]["digest"]==(before if fault=="503" else goal)
