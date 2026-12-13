#!/usr/bin/env python3
"""在受控内网发布机验签、提升同一组已扫描的成品镜像，最后签出生产清单。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from release_metadata import collect_release_metadata, migration_graph

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy/scripts"))

from harbor_registry import publish_manifest, resolve  # noqa: E402
from release_contract import (  # noqa: E402
    DIGEST,
    ROLES,
    ReleaseError,
    check_image,
    control_digest,
    data_revisions,
    harbor_project,
    parse_manifest,
)

REPO = "neuer/enterprise-sms-platform-public"
WORKFLOW = ".github/workflows/release-gate.yml"


def run(*cmd: str, extra: Mapping[str, str] | None = None, timeout: int = 120) -> str:
    """执行固定命令，不将 CLI 的认证信息或原始输出转发到日志。"""
    try:
        proc = subprocess.run(
            cmd,
            cwd=ROOT,
            env={**os.environ, **(extra or {})},
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReleaseError(f"{Path(cmd[0]).name} {cmd[1]} failed") from exc
    return proc.stdout.strip()


def sha256(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ReleaseError("missing or unsafe release artifact")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def download(output: Path, run_id: int, commit: str) -> int:
    """只采信受保护主线上的指定提交、成功工作流、可信签发者和完整 CI。"""
    if run("git", "status", "--porcelain") or run("git", "rev-parse", "HEAD") != commit:
        raise ReleaseError("promotion requires clean checkout at candidate SHA")
    run("git", "fetch", "--no-tags", f"https://github.com/{REPO}.git", "main")
    run("git", "merge-base", "--is-ancestor", commit, "FETCH_HEAD")
    run(
        sys.executable,
        "scripts/verify_ci_commit.py",
        "--repository",
        REPO,
        "--commit",
        commit,
        "--require-full",
    )
    info = json.loads(run("gh", "api", f"repos/{REPO}/actions/runs/{run_id}"))
    attempt = info["run_attempt"]
    if (
        info["path"] != WORKFLOW
        or info["head_sha"] != commit
        or info["status"] != "completed"
        or info["conclusion"] != "success"
        or type(attempt) is not int
        or attempt < 1
        or info["id"] != run_id
        or info["event"] not in ("workflow_dispatch", "push")
    ):
        raise ReleaseError("unexpected Release Gate run or candidate")
    branch = info["head_branch"]
    expected_ref = "refs/heads/main"
    if info["event"] == "push":
        if branch != "v" + (ROOT / "VERSION").read_text().strip():
            raise ReleaseError("unexpected release tag")
        expected_ref = f"refs/tags/{branch}"
    elif branch != "main":
        raise ReleaseError("unexpected release branch")
    run(
        "gh",
        "run",
        "download",
        str(run_id),
        "--repo",
        REPO,
        "--name",
        f"release-evidence-{commit}-{attempt}",
        "--dir",
        str(output),
        timeout=1800,
    )
    for report in ("release-gate.json", "data-images.json"):
        gate = output / report
        sha256(gate)
        run(
            "gh",
            "attestation",
            "verify",
            str(gate),
            "--repo",
            REPO,
            "--signer-workflow",
            f"{REPO}/{WORKFLOW}",
            "--signer-digest",
            commit,
            "--source-digest",
            commit,
            "--source-ref",
            expected_ref,
            "--deny-self-hosted-runners",
        )
    return attempt


def candidate(
    output: Path,
    commit: str,
    run_id: int,
    attempt: int,
) -> dict[str, Any]:
    """首个镜像入库前核对全部归档、Trivy、SBOM 和受信任源码的绑定。"""
    source = collect_release_metadata(
        ROOT,
        commit=commit,
        workflow_repository=REPO,
        workflow_run_id=run_id,
        workflow_run_attempt=attempt,
        sboms={r: output / "sboms" / f"{r}.cdx.json" for r in ROLES},
    ).as_json()
    source.update(
        control_sha256=control_digest(ROOT),
        migration_revisions=migration_graph(ROOT)[1],
        data_revisions=data_revisions(ROOT),
    )
    gate: dict[str, Any] = json.loads((output / "release-gate.json").read_bytes())
    if (
        gate["schema_version"] != 1
        or gate["gate_type"] != "release"
        or gate["passed"] is not True
        or gate["candidate_commit"] != commit
        or gate["promotion_source"] is not None
        or gate["source"] != source
        or set(gate["images"]) != set(ROLES)
    ):
        raise ReleaseError("release report does not match checkout and workflow")
    for role in ROLES:
        entry = gate["images"][role]
        if (
            entry["scan_passed"] is not True
            or not DIGEST.fullmatch(entry["image_id"])
            or entry["ref"] != f"sms-platform-release-{role}:{commit}"
            or entry["scan_report_sha256"] != sha256(output / "scans" / f"{role}.json")
            or entry["archive_sha256"] != sha256(output / "images" / f"{role}.tar")
        ):
            raise ReleaseError(f"{role} release artifact mismatch")
    proof = json.loads((output / "data-images.json").read_bytes())
    if (
        proof["gate_type"] != "data_images"
        or proof["schema_version"] != 1
        or proof["passed"] is not True
        or proof["candidate_commit"] != commit
        or set(proof["images"]) != {"postgres", "redis"}
        or any(
            proof["images"][role]["image_id"] != gate["images"][role]["image_id"]
            or proof["images"][role]["platform"] != "linux/amd64"
            for role in ("postgres", "redis")
        )
    ):
        raise ReleaseError("data image persistence evidence mismatch")
    return gate


def publish(output: Path, gate: dict[str, Any], project: str, release_id: str) -> dict[str, str]:
    """只在内网发布机导入已验签的归档。相同 tag 重试仅接受同一成品。"""
    refs: dict[str, str] = {}
    for role in ROLES:
        image = gate["images"][role]
        run(
            "docker",
            "image",
            "load",
            "--input",
            str(output / "images" / f"{role}.tar"),
            timeout=600,
        )
        if (
            run("docker", "image", "inspect", "--format", "{{.Id}}", image["ref"])
            != image["image_id"]
        ):
            raise ReleaseError(f"archive ID mismatch for {role}")
    for role in ROLES:
        image = gate["images"][role]
        repo = f"{project}/{role}"
        tag = f"{repo}:{release_id}"
        digest = resolve(tag)
        if digest is None:
            run("docker", "image", "tag", image["image_id"], tag)
            run("docker", "image", "push", tag, timeout=1200)
            digest = resolve(tag)
            if digest is None:
                raise ReleaseError(f"missing Harbor digest for {role}")
        refs[role] = f"{repo}@{digest}"
        # 同名不可变版本只允许复用相同的成品，禁止覆盖或继续推下一项。
        run("docker", "pull", "--platform", "linux/amd64", refs[role], timeout=600)
        check_image(
            json.loads(run("docker", "image", "inspect", refs[role]))[0],
            role=role,
            ref=refs[role],
            image_id=image["image_id"],
            source=gate["source"],
        )
    source = output / "release-gate.json"
    promoted = output / "promoted.json"
    run(
        "bash",
        "scripts/verify_release.sh",
        "--report",
        str(promoted),
        timeout=2400,
        extra={
            "RELEASE_SOURCE_REPORT": str(source),
            **{f"RELEASE_{r.upper()}_IMAGE": ref for r, ref in refs.items()},
        },
    )
    proof = json.loads(promoted.read_bytes())
    if proof["promotion_source"]["sha256"] != sha256(source) or proof["passed"] is not True:
        raise ReleaseError("promotion report source mismatch")
    if any(
        proof["images"][role]["ref"] != refs[role]
        or proof["images"][role]["image_id"] != gate["images"][role]["image_id"]
        for role in ROLES
    ):
        raise ReleaseError("promotion proof mismatch")
    return refs


def promote(
    output: Path,
    project_file: Path,
    run_id: int,
    *,
    verify_only: bool,
    expected_attempt: int | None = None,
) -> dict[str, str]:
    """仅在四镜像全部通过后原子生成可交付的清单。"""
    if run_id <= 0 or not output.is_absolute() or output.resolve().is_relative_to(ROOT):
        raise ReleaseError("expected a positive run ID and new output directory outside checkout")
    if not verify_only and (
        os.environ.get("SMS_DOCKER_ACCESS") != "authenticated"
        or os.environ.get("SMS_DOCKER_PUBLIC_SESSION") == "1"
    ):
        raise ReleaseError("an authenticated private Docker session is required")
    project = harbor_project(project_file)
    commit = run("git", "rev-parse", "HEAD")
    output.mkdir(mode=0o700)
    evidence = output / "evidence"
    evidence.mkdir(mode=0o700)
    attempt = download(evidence, run_id, commit)
    if expected_attempt is not None and attempt != expected_attempt:
        raise ReleaseError("workflow attempt changed during discovery")
    gate = candidate(evidence, commit, run_id, attempt)
    source = gate["source"]
    release_id = f"v{source['app_version']}-{commit[:12]}-{run_id}-{attempt}"
    gate_hash = sha256(evidence / "release-gate.json")
    if verify_only:
        return {"state": "verified", "gate_sha256": gate_hash, "release_id": release_id}
    refs = publish(evidence, gate, project, release_id)
    manifest = {
        "schema_version": 2,
        "release_id": release_id,
        "built_at": gate["generated_at"],
        "gate_sha256": gate_hash,
        "data_gate_sha256": sha256(evidence / "data-images.json"),
        **{
            key: source[key]
            for key in (
                "git_sha",
                "app_version",
                "schema_revision",
                "migration_revisions",
                "control_sha256",
                "workflow_run_id",
                "workflow_run_attempt",
                "data_revisions",
            )
        },
        "images": {r: {"ref": refs[r], "image_id": gate["images"][r]["image_id"]} for r in ROLES},
    }
    data = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode()
    fingerprint = hashlib.sha256(data).hexdigest()
    parse_manifest(data, expected=fingerprint, project=project)
    tmp = output / ".manifest.tmp"
    with tmp.open("xb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    digest = publish_manifest(project, release_id, data, manifest["built_at"])
    tmp.replace(output / "manifest.json")
    return {
        "state": "promoted",
        "digest": digest,
        "manifest_sha256": fingerprint,
        "release_id": release_id,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True, type=int, help="成功的 Release Gate run ID")
    parser.add_argument(
        "--project-file", required=True, type=Path, help="0600 的 host/project 文件"
    )
    parser.add_argument("--output", required=True, type=Path, help="仓库外尚不存在的绝对目录")
    parser.add_argument(
        "--verify-only", action="store_true", help="下载验签，不访问 Harbor 或 Docker"
    )
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        result = promote(args.output, args.project_file, args.run_id, verify_only=args.verify_only)
    except ReleaseError as exc:
        print(f"promotion failed: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, LookupError, TypeError) as exc:
        print(f"invalid promotion input or output ({type(exc).__name__})", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
