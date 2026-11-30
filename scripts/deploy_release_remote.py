#!/usr/bin/env python3
"""通过固定 argv 将封闭四镜像发布包交给远端唯一生命周期入口。"""

from __future__ import annotations

import argparse
import hmac
import json
import re
import shlex
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal

ROOT = Path(__file__).resolve().parents[1]
for _entry_dir in (str(Path(__file__).resolve().parent), str(ROOT / "deploy" / "scripts")):
    if _entry_dir not in sys.path:
        sys.path.insert(0, _entry_dir)

from deploy_release_remote_contracts import (  # noqa: E402
    _FINAL_RELEASE_ROOT,
    _GIT_OBJECT_RE,
    _HEX_40_RE,
    _HEX_64_RE,
    _HOST_RE,
    _IMAGE_NAMES,
    _OFFLINE_IMAGE_SOURCE,
    _PROMOTION_IMAGE_FIELDS,
    _PROMOTION_SOURCE_FIELDS,
    _RELEASE_IMAGE_FIELDS,
    _RELEASE_REPORT_FIELDS,
    _RELEASE_SOURCE_FIELDS,
    _REMOTE_REF_RE,
    _RSYNC_UPLOAD_ATTEMPTS,
    _SHA_ID_RE,
    _USER_RE,
    _VERSION_RE,
    _WORKFLOW_REPOSITORY_RE,
    CommandRunner,
    RemoteReleaseError,
    RemoteTarget,
    SubprocessRunner,
    _commit_line,
    _evidence_file,
    _expected_bundle_names,
    _host_control_command,
    _host_control_remote_argv,
    _is_offline_archive,
    _read_json,
    _reject_duplicate_keys,
    _remote_bundle,
    _remote_fetch_refspec,
    _requires_registry_host_control,
    _rsync_upload_argv,
    _sha256_file,
    _single_line,
    _sms_compose_command,
    _sms_compose_remote_argv,
    _ssh_base,
    _ssh_transport,
    _stage_only,
    _strict_json_object,
    _upload_plan,
    _validate_bound_evidence,
    _validate_host_control_result,
    _validate_offline_image_index,
    _validate_public_health_response,
    _validate_public_url,
    _validate_release_evidence,
    _validate_release_source,
    _validate_remote_path,
    _validate_target,
    _validated_arguments,
    _validated_bundle,
)
from release_manifest import (  # type: ignore[import-not-found,unused-ignore]  # noqa: E402
    ReleaseManifest,
)


def build_release_plan(arguments: argparse.Namespace) -> list[list[str]]:
    """构建不使用 shell 插值的确定性命令计划。"""

    manifest, target, files, _ = _validated_arguments(arguments)
    ssh = _ssh_base(target)
    bundle = _remote_bundle(target, manifest.release_id)
    registry_host_control = _requires_registry_host_control(manifest)
    rollback_ref = f"release-rollback/{manifest.release_id}"
    rollback_full_ref = f"refs/heads/{rollback_ref}"
    plan: list[list[str]] = [
        ["git", "status", "--porcelain", "--untracked-files=normal"],
        ["git", "rev-parse", "HEAD"],
        ["git", "rev-parse", arguments.remote_ref],
        ["git", "merge-base", "--is-ancestor", manifest.commit, arguments.remote_ref],
    ]
    if not _is_offline_archive(manifest):
        plan.extend(
            [
                "docker",
                "image",
                "inspect",
                "--format",
                "{{.Id}} {{.Os}}/{{.Architecture}}",
                manifest.images[name].ref,
            ]
            for name in _IMAGE_NAMES
        )
    plan.extend(_upload_plan(target, manifest.release_id, files))
    if _stage_only(arguments):
        return plan
    plan.extend(
        [
            ssh
            + [
                "git",
                "-C",
                target.platform_root,
                "status",
                "--porcelain",
                "--untracked-files=normal",
            ],
            ssh
            + [
                "git",
                "-C",
                target.platform_root,
                "fetch",
                "--prune",
                "origin",
                _remote_fetch_refspec(arguments.remote_ref),
            ],
            ssh + ["git", "-C", target.platform_root, "rev-parse", arguments.remote_ref],
            ssh
            + [
                "git",
                "-C",
                target.platform_root,
                "merge-base",
                "--is-ancestor",
                "HEAD",
                manifest.commit,
            ],
            *(
                [
                    ssh
                    + [
                        *_host_control_remote_argv(
                            target,
                            "prepare",
                            expected_commit=manifest.commit,
                        )
                    ]
                ]
                if registry_host_control
                else []
            ),
            ssh
            + [
                "git",
                "-C",
                target.platform_root,
                "show-ref",
                "--verify",
                "--quiet",
                rollback_full_ref,
            ],
            ssh
            + [
                "git",
                "-C",
                target.platform_root,
                "rev-parse",
                rollback_full_ref,
            ],
            ssh
            + [
                "git",
                "-C",
                target.platform_root,
                "branch",
                rollback_ref,
                "HEAD",
            ],
            ssh + ["git", "-C", target.platform_root, "merge", "--ff-only", manifest.commit],
            *(
                [
                    ssh
                    + [
                        *_host_control_remote_argv(
                            target,
                            "activate",
                            expected_commit=manifest.commit,
                        )
                    ],
                    ssh + [*_host_control_remote_argv(target, "status")],
                ]
                if registry_host_control
                else []
            ),
            ssh
            + [
                *_sms_compose_remote_argv(
                    target,
                    "prepare",
                    "--manifest",
                    f"{bundle}/manifest.json",
                ),
            ],
        ]
    )
    plan.extend(ssh + ["rm", "--", f"{bundle}/{path.name}"] for path in files)
    plan.extend(
        [
            ssh + ["rmdir", "--", bundle],
            ssh
            + [
                *_sms_compose_remote_argv(
                    target,
                    "activate",
                    "--release-id",
                    manifest.release_id,
                ),
            ],
            ssh
            + [
                *_sms_compose_remote_argv(
                    target,
                    "status",
                    "--release-id",
                    manifest.release_id,
                ),
            ],
            ssh + ["systemctl", "is-active", "--quiet", "sms-platform.service"],
            ssh
            + [
                "git",
                "-C",
                target.platform_root,
                "status",
                "--porcelain",
                "--untracked-files=normal",
            ],
        ]
    )
    plan.extend(
        ["curl", "--fail", "--silent", "--show-error", "--max-time", "10", url]
        for url in arguments.public_urls
    )
    return plan


def _run(
    runner: CommandRunner, argv: Sequence[str], context: str
) -> subprocess.CompletedProcess[str]:
    result = runner.run(argv, capture_output=True)
    if result.returncode != 0:
        raise RemoteReleaseError(f"{context} failed")
    return result


def _remote_hash(
    runner: CommandRunner,
    ssh: Sequence[str],
    remote_path: str,
) -> str:
    result = _run(runner, [*ssh, "sha256sum", "--", remote_path], "remote file verification")
    line = _single_line(result, "remote file verification")
    match = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", line)
    if match is None or match.group(2) != remote_path:
        raise RemoteReleaseError("remote file verification returned invalid output")
    return match.group(1)


def _validate_remote_bundle(
    runner: CommandRunner,
    target: RemoteTarget,
    files: Sequence[Path],
    local_hashes: Mapping[Path, str],
    bundle: str,
) -> None:
    """验收远端最终闭包；不清理或修复未获批准的额外文件。"""

    ssh = _ssh_base(target)
    result = _run(
        runner,
        [
            *ssh,
            "find",
            bundle,
            "-maxdepth",
            "1",
            "-printf",
            shlex.quote(r"%P\0%y\0%u\0%m\0%n\0"),
        ],
        "remote staging inventory",
    )
    fields = result.stdout.split("\0")
    if not fields or fields[-1] != "":
        raise RemoteReleaseError("remote staging inventory returned invalid output")
    fields.pop()
    if len(fields) % 5 != 0:
        raise RemoteReleaseError("remote staging inventory returned invalid output")
    entries: dict[str, tuple[str, str, str, str]] = {}
    for offset in range(0, len(fields), 5):
        name, kind, owner, mode, links = fields[offset : offset + 5]
        if name in entries:
            raise RemoteReleaseError("remote staging inventory contains duplicates")
        entries[name] = (kind, owner, mode, links)
    expected = {path.name for path in files}
    if set(entries) != {"", *expected}:
        raise RemoteReleaseError("remote staging bundle is not a closed file set")
    directory = entries[""]
    if directory[:3] != ("d", target.user, "700"):
        raise RemoteReleaseError("remote staging directory metadata is unsafe")
    for path in files:
        final = f"{bundle}/{path.name}"
        if entries[path.name] != ("f", target.user, "600", "1"):
            raise RemoteReleaseError("remote staging file metadata is unsafe")
        if not hmac.compare_digest(_remote_hash(runner, ssh, final), local_hashes[path]):
            raise RemoteReleaseError("remote staging file differs from the release bundle")


def _validate_local_state(
    runner: CommandRunner,
    manifest: ReleaseManifest,
    remote_ref: str,
) -> None:
    status_result = _run(
        runner,
        ["git", "status", "--porcelain", "--untracked-files=normal"],
        "local Git cleanliness check",
    )
    if status_result.stdout:
        raise RemoteReleaseError("local Git worktree is not clean")
    head = _single_line(
        _run(runner, ["git", "rev-parse", "HEAD"], "local commit check"), "local commit check"
    )
    remote = _single_line(
        _run(runner, ["git", "rev-parse", remote_ref], "local remote-ref check"),
        "local remote-ref check",
    )
    if not hmac.compare_digest(head, manifest.commit) or not hmac.compare_digest(
        remote, manifest.commit
    ):
        raise RemoteReleaseError("local commit is not the approved remote-ref commit")
    _run(
        runner,
        ["git", "merge-base", "--is-ancestor", manifest.commit, remote_ref],
        "local remote ancestry check",
    )
    if _is_offline_archive(manifest):
        return
    for name in _IMAGE_NAMES:
        spec = manifest.images[name]
        result = _run(
            runner,
            [
                "docker",
                "image",
                "inspect",
                "--format",
                "{{.Id}} {{.Os}}/{{.Architecture}}",
                spec.ref,
            ],
            "local image inspection",
        )
        fields = _single_line(result, "local image inspection").split()
        if (
            len(fields) != 2
            or fields[1] != "linux/amd64"
            or not hmac.compare_digest(fields[0], spec.image_id)
        ):
            raise RemoteReleaseError("local image inspection does not match the manifest")


def _upload_bundle(
    runner: CommandRunner,
    target: RemoteTarget,
    manifest: ReleaseManifest,
    files: Sequence[Path],
    local_hashes: Mapping[Path, str],
) -> None:
    ssh = _ssh_base(target)
    bundle = _remote_bundle(target, manifest.release_id)
    _run(
        runner,
        [*ssh, "install", "-d", "-m", "0700", "--", target.runtime_root],
        "remote staging root creation",
    )
    _run(
        runner,
        [*ssh, "install", "-d", "-m", "0700", "--", bundle],
        "remote staging directory creation",
    )
    for path in files:
        final = f"{bundle}/{path.name}"
        partial = f"{final}.part"
        exists = runner.run([*ssh, "test", "-e", final], capture_output=True)
        if exists.returncode == 0:
            if not hmac.compare_digest(_remote_hash(runner, ssh, final), local_hashes[path]):
                raise RemoteReleaseError("existing remote file differs from the release bundle")
            continue
        if exists.returncode != 1:
            raise RemoteReleaseError("remote final-file check failed")
        upload_argv = _rsync_upload_argv(target, path, partial)
        for attempt in range(_RSYNC_UPLOAD_ATTEMPTS):
            uploaded = runner.run(upload_argv, capture_output=True)
            if uploaded.returncode == 0:
                break
            if attempt == _RSYNC_UPLOAD_ATTEMPTS - 1:
                raise RemoteReleaseError("release bundle upload failed")
        if not hmac.compare_digest(_remote_hash(runner, ssh, partial), local_hashes[path]):
            raise RemoteReleaseError("uploaded remote file failed verification")
        _run(runner, [*ssh, "mv", "--", partial, final], "remote atomic rename")
    _validate_remote_bundle(runner, target, files, local_hashes, bundle)


def _prepare_remote_git(
    runner: CommandRunner,
    target: RemoteTarget,
    manifest: ReleaseManifest,
    remote_ref: str,
) -> None:
    ssh = _ssh_base(target)
    status = _run(
        runner,
        [
            *ssh,
            "git",
            "-C",
            target.platform_root,
            "status",
            "--porcelain",
            "--untracked-files=normal",
        ],
        "remote Git cleanliness check",
    )
    if status.stdout:
        raise RemoteReleaseError("remote Git worktree is not clean")
    _run(
        runner,
        [
            *ssh,
            "git",
            "-C",
            target.platform_root,
            "fetch",
            "--prune",
            "origin",
            _remote_fetch_refspec(remote_ref),
        ],
        "remote Git fetch",
    )
    remote_head = _commit_line(
        _run(
            runner,
            [*ssh, "git", "-C", target.platform_root, "rev-parse", "HEAD"],
            "remote HEAD check",
        ),
        "remote HEAD check",
    )
    remote_commit = _commit_line(
        _run(
            runner,
            [*ssh, "git", "-C", target.platform_root, "rev-parse", remote_ref],
            "remote remote-ref check",
        ),
        "remote remote-ref check",
    )
    if not hmac.compare_digest(remote_commit, manifest.commit):
        raise RemoteReleaseError("remote remote-ref does not match the manifest commit")
    _run(
        runner,
        [
            *ssh,
            "git",
            "-C",
            target.platform_root,
            "merge-base",
            "--is-ancestor",
            "HEAD",
            manifest.commit,
        ],
        "remote fast-forward check",
    )
    if _requires_registry_host_control(manifest):
        _run_host_control_operation(runner, target, manifest, "prepare")
    rollback_ref = f"release-rollback/{manifest.release_id}"
    rollback_full_ref = f"refs/heads/{rollback_ref}"
    rollback_exists = runner.run(
        [
            *ssh,
            "git",
            "-C",
            target.platform_root,
            "show-ref",
            "--verify",
            "--quiet",
            rollback_full_ref,
        ],
        capture_output=True,
    )
    if rollback_exists.returncode == 0:
        rollback_commit = _commit_line(
            _run(
                runner,
                [*ssh, "git", "-C", target.platform_root, "rev-parse", rollback_full_ref],
                "remote rollback-ref check",
            ),
            "remote rollback-ref check",
        )
        _run(
            runner,
            [
                *ssh,
                "git",
                "-C",
                target.platform_root,
                "merge-base",
                "--is-ancestor",
                rollback_commit,
                manifest.commit,
            ],
            "remote rollback-ref ancestry check",
        )
        if remote_head != manifest.commit and not hmac.compare_digest(
            rollback_commit,
            remote_head,
        ):
            raise RemoteReleaseError("remote rollback-ref does not match the original HEAD")
    elif rollback_exists.returncode == 1:
        _run(
            runner,
            [
                *ssh,
                "git",
                "-C",
                target.platform_root,
                "branch",
                rollback_ref,
                remote_head,
            ],
            "remote rollback-ref creation",
        )
    else:
        raise RemoteReleaseError("remote rollback-ref check failed")
    _run(
        runner,
        [*ssh, "git", "-C", target.platform_root, "merge", "--ff-only", manifest.commit],
        "remote Git fast-forward",
    )
    if _requires_registry_host_control(manifest):
        _run_host_control_operation(runner, target, manifest, "activate")
        _run_host_control_operation(runner, target, manifest, "status")


def _run_host_control_operation(
    runner: CommandRunner,
    target: RemoteTarget,
    manifest: ReleaseManifest,
    operation: Literal["prepare", "activate", "status"],
) -> None:
    expected_commit = None if operation == "status" else manifest.commit
    result = _run(
        runner,
        _host_control_command(
            target,
            operation,
            expected_commit=expected_commit,
        ),
        f"remote host-control {operation}",
    )
    _validate_host_control_result(result, manifest, operation)


def deploy_release(arguments: argparse.Namespace, runner: CommandRunner) -> None:
    """受控上传发布包，并按所选模式继续发布或停在 bootstrap 前。"""

    manifest, target, files, local_hashes = _validated_arguments(arguments)
    _validate_local_state(runner, manifest, arguments.remote_ref)
    _upload_bundle(runner, target, manifest, files, local_hashes)
    if _stage_only(arguments):
        return
    _prepare_remote_git(runner, target, manifest, arguments.remote_ref)
    bundle = _remote_bundle(target, manifest.release_id)
    _run(
        runner,
        _sms_compose_command(
            target,
            "prepare",
            "--manifest",
            f"{bundle}/manifest.json",
        ),
        "remote release prepare",
    )
    ssh = _ssh_base(target)
    for path in files:
        _run(runner, [*ssh, "rm", "--", f"{bundle}/{path.name}"], "remote staging cleanup")
    _run(runner, [*ssh, "rmdir", "--", bundle], "remote staging cleanup")
    _run(
        runner,
        _sms_compose_command(target, "activate", "--release-id", manifest.release_id),
        "remote release activation",
    )
    status_result = _run(
        runner,
        _sms_compose_command(target, "status", "--release-id", manifest.release_id),
        "remote release status",
    )
    try:
        status_value = json.loads(status_result.stdout, object_pairs_hook=_reject_duplicate_keys)
    except (json.JSONDecodeError, RemoteReleaseError) as exc:
        raise RemoteReleaseError("remote release status is not strict JSON") from exc
    if type(status_value) is not dict or status_value.get("state") != "succeeded":
        raise RemoteReleaseError("remote release did not reach succeeded")
    ssh = _ssh_base(target)
    _run(
        runner,
        [*ssh, "systemctl", "is-active", "--quiet", "sms-platform.service"],
        "remote systemd service check",
    )
    for url in arguments.public_urls:
        probe_result = _run(
            runner,
            ["curl", "--fail", "--silent", "--show-error", "--max-time", "10", url],
            "public release probe",
        )
        _validate_public_health_response(probe_result)
    final_status = _run(
        runner,
        [
            *ssh,
            "git",
            "-C",
            target.platform_root,
            "status",
            "--porcelain",
            "--untracked-files=normal",
        ],
        "final remote Git cleanliness check",
    )
    if final_status.stdout:
        raise RemoteReleaseError("final remote Git worktree is not clean")


def _redact_arg(value: str) -> str:
    value = _SHA_ID_RE.sub("sha256:<redacted>", value)
    value = _HEX_64_RE.sub("<redacted>", value)
    return _HEX_40_RE.sub("<redacted>", value)


_redact_token = _redact_arg


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="安全交接四镜像远端发布")
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=22)
    parser.add_argument("--user", required=True)
    parser.add_argument("--platform-root", required=True)
    parser.add_argument("--runtime-root", required=True)
    parser.add_argument("--mode", choices=("development", "production"), required=True)
    parser.add_argument("--remote-ref", default="origin/main")
    parser.add_argument("--public-url", action="append", default=[])
    parser.add_argument(
        "--stage-only",
        action="store_true",
        help="仅校验并上传生产离线包；首次 bootstrap 必须随后独立执行",
    )
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    parsed = parser.parse_args(argv)
    parsed.target = RemoteTarget(
        host=parsed.host,
        port=parsed.port,
        user=parsed.user,
        platform_root=parsed.platform_root,
        secrets_mode=parsed.mode,
        runtime_root=parsed.runtime_root,
    )
    parsed.public_urls = tuple(parsed.public_url)
    try:
        if parsed.dry_run:
            for command in build_release_plan(parsed):
                print(shlex.join([_redact_arg(item) for item in command]))
        else:
            deploy_release(parsed, SubprocessRunner())
    except RemoteReleaseError as exc:
        print(f"release deployment failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

__all__ = [
    "CommandRunner",
    "RemoteReleaseError",
    "RemoteTarget",
    "SubprocessRunner",
    "_FINAL_RELEASE_ROOT",
    "_GIT_OBJECT_RE",
    "_HEX_40_RE",
    "_HEX_64_RE",
    "_HOST_RE",
    "_IMAGE_NAMES",
    "_OFFLINE_IMAGE_SOURCE",
    "_PROMOTION_IMAGE_FIELDS",
    "_PROMOTION_SOURCE_FIELDS",
    "_RELEASE_IMAGE_FIELDS",
    "_RELEASE_REPORT_FIELDS",
    "_RELEASE_SOURCE_FIELDS",
    "_REMOTE_REF_RE",
    "_RSYNC_UPLOAD_ATTEMPTS",
    "_SHA_ID_RE",
    "_USER_RE",
    "_VERSION_RE",
    "_WORKFLOW_REPOSITORY_RE",
    "_evidence_file",
    "_expected_bundle_names",
    "_host_control_command",
    "_host_control_remote_argv",
    "_is_offline_archive",
    "_read_json",
    "_redact_arg",
    "_redact_token",
    "_reject_duplicate_keys",
    "_remote_bundle",
    "_remote_fetch_refspec",
    "_requires_registry_host_control",
    "_rsync_upload_argv",
    "_sha256_file",
    "_sms_compose_command",
    "_sms_compose_remote_argv",
    "_ssh_base",
    "_ssh_transport",
    "_stage_only",
    "_strict_json_object",
    "_upload_plan",
    "_validate_bound_evidence",
    "_validate_host_control_result",
    "_validate_offline_image_index",
    "_validate_public_health_response",
    "_validate_public_url",
    "_validate_release_evidence",
    "_validate_release_source",
    "_validate_remote_path",
    "_validate_target",
    "_validated_arguments",
    "_validated_bundle",
    "build_release_plan",
    "deploy_release",
    "main",
]
