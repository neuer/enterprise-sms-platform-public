#!/usr/bin/env python3
"""共用发布机轮询与预生产接收器。只允许安装时指定的适配器和预生产目标。"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

Doc = dict[str, Any]
LIMIT = 32768
SHA = re.compile(r"[0-9a-f]{40}")
NAME = re.compile(r"[a-z][a-z0-9-]{0,39}")


class Blocked(RuntimeError):
    """需要保留进度的传输、身份或状态异常。"""


def require(condition: object, reason: str) -> None:
    if not condition:
        raise Blocked(reason)


def unique(pairs: list[tuple[str, Any]]) -> Doc:
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate fields")
    return result


def decode(raw: bytes) -> Doc:
    require(0 < len(raw) <= LIMIT, "invalid message size")
    value = json.loads(raw, object_pairs_hook=unique)
    require(isinstance(value, dict), "expected object")
    return dict(value)


def encode(doc: Doc) -> bytes:
    return json.dumps(doc, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def stamp(doc: Doc) -> str:
    return hashlib.sha256(encode(doc)).hexdigest()


def read(path: Path) -> Doc:
    meta = path.lstat()
    require(
        stat.S_ISREG(meta.st_mode)
        and meta.st_nlink == 1
        and meta.st_uid in {0, os.geteuid()}
        and not meta.st_mode & 0o022,
        "unsafe configuration or state",
    )
    return decode(path.read_bytes())


def save(path: Path, doc: Doc) -> None:
    """先同步文件再原子替换，同时同步父目录，保留可恢复的操作进度。"""
    data = encode(doc)
    require(len(data) <= LIMIT, "oversize state")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def call(
    *cmd: str, cwd: Path | None = None, payload: Doc | None = None, timeout: int = 120
) -> bytes:
    try:
        return subprocess.run(
            cmd,
            cwd=cwd,
            check=True,
            timeout=timeout,
            capture_output=True,
            input=encode(payload) if payload is not None else b"",
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise Blocked(f"{Path(cmd[0]).name} operation failed") from exc


def validate_run(run: Doc, cfg: Doc) -> None:
    require(
        set(run) == {"repository", "workflow", "id", "number", "attempt", "sha", "event", "ref"}
        and run["repository"] == cfg["repository"]
        and run["workflow"] == cfg["workflow"]
        and SHA.fullmatch(run["sha"])
        and all(type(run[k]) is int and run[k] > 0 for k in ["id", "number", "attempt"])
        and (
            (run["event"] == "workflow_dispatch" and run["ref"] == "main")
            or (run["event"] == "push" and re.fullmatch(r"v[0-9][a-zA-Z0-9._-]{0,60}", run["ref"]))
        ),
        "untrusted release identity",
    )


class Agent:
    """一个服务实例只绑定一个仓库、一个工作流和一个本机角色。"""

    def __init__(self, config: Path) -> None:
        self.cfg = read(config)
        c = self.cfg
        self.folder = config.parent
        self.root = Path(c["state"])
        self.adapter = Path(c["adapter"])
        self.publisher = c["role"] in {"publisher", "publish-only"}
        require(
            (self.publisher or c["role"] == "staging")
            and config.is_absolute()
            and self.root.is_absolute()
            and self.adapter.is_absolute()
            and set(c) == {"role", "state", "adapter", "repository", "workflow", "staging_host"}
            and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", c["repository"])
            and re.fullmatch(r"[A-Za-z0-9_-]+\.yml", c["workflow"])
            and (
                isinstance(c["staging_host"], str) and NAME.fullmatch(c["staging_host"])
                if c["role"] == "publisher"
                else c["staging_host"] is None
            ),
            "invalid project binding",
        )
        meta = self.root.lstat()
        require(
            stat.S_ISDIR(meta.st_mode)
            and stat.S_IMODE(meta.st_mode) == 0o700
            and meta.st_uid == os.geteuid(),
            "expected a private state directory",
        )
        self.path = self.root / "journal.json"
        self.binding = stamp(c)

    def runs(self, cursor: int | None) -> list[Doc]:
        """分页按流水号排队。初次只建立分界点，拒绝把旧版当新发布。"""
        cfg = self.cfg
        path = f"repos/{cfg['repository']}/actions/workflows/{cfg['workflow']}/runs"
        results: list[Doc] = []
        for page in range(1, 11):
            raw = call("gh", "api", f"{path}?per_page=100&page={page}")
            entries = json.loads(raw)["workflow_runs"]
            require(isinstance(entries, list), "invalid GitHub run list")
            done = cursor is None
            for item in entries:
                number = item["run_number"]
                require(type(number) is int and number > 0, "invalid workflow sequence")
                if cursor is None:
                    results.append({"number": number})
                    continue
                if number <= cursor:
                    done = True
                    continue
                if item["status"] != "completed" or item["conclusion"] != "success":
                    continue
                if (item["event"] == "workflow_dispatch" and item["head_branch"] != "main") or (
                    item["event"] == "push" and not item["head_branch"].startswith("v")
                ):
                    continue
                require(
                    item["path"] == ".github/workflows/" + cfg["workflow"]
                    and item["repository"]["full_name"] == cfg["repository"]
                    and item["head_repository"]["full_name"] == cfg["repository"],
                    "unexpected repository or workflow",
                )
                run = dict(
                    repository=cfg["repository"],
                    workflow=cfg["workflow"],
                    number=number,
                    id=item["id"],
                    attempt=item["run_attempt"],
                    sha=item["head_sha"],
                    event=item["event"],
                    ref=item["head_branch"],
                )
                validate_run(run, cfg)
                results.append(run)
            if done or len(entries) < 100:
                return sorted(results, key=lambda r: r["number"])
        raise Blocked("too many unexamined runs")

    def checkout(self, run: Doc, previous: str | None) -> Path:
        """从指定仓库取主线，核对标签和历史方向，永远不执行候选中的调度程序。"""
        source = self.root / "source"
        if not source.exists():
            call("git", "init", "--quiet", str(source))

        def git(*args: str) -> str:
            return (
                call("git", "-c", "core.hooksPath=/dev/null", *args, cwd=source, timeout=600)
                .decode()
                .strip()
            )

        refs = ["+refs/heads/main:refs/remotes/origin/main"]
        if run["event"] == "push":
            refs.append(f"+refs/tags/{run['ref']}:refs/delivery/tag")
        git("fetch", "--no-tags", f"https://github.com/{run['repository']}.git", *refs)
        commit = run["sha"]
        git("merge-base", "--is-ancestor", commit, "refs/remotes/origin/main")
        if previous:
            git("merge-base", "--is-ancestor", previous, commit)
        if run["event"] == "push":
            require(git("rev-parse", "refs/delivery/tag^{commit}") == commit, "tag drift")
        require(not git("status", "--porcelain"), "publisher checkout dirty")
        git("checkout", "--quiet", "--detach", commit)
        require(git("rev-parse", "HEAD") == commit, "wrong checkout")
        return source

    def invoke(self, action: str, packet: Doc) -> Doc:
        """仅本机管理员安装的适配器能被执行，远端数据永不参与命令拼接。"""
        meta = self.adapter.lstat()
        require(
            stat.S_ISREG(meta.st_mode)
            and meta.st_uid in {0, os.geteuid()}
            and not meta.st_mode & 0o022,
            "unsafe adapter",
        )
        request = {**packet, "folder": str(self.folder), "state": str(self.root)}
        return decode(
            call(
                sys.executable, "-I", "-B", str(self.adapter), action, payload=request, timeout=7200
            )
        )

    def dispatch(self, packet: Doc) -> Doc:
        """只向绑定的预生产别名发固定指令。断线可依靠接收端持久化回执重试。"""
        require(self.cfg["role"] == "publisher", "staging dispatch disabled")
        response = decode(
            call(
                "ssh",
                "-T",
                "-oBatchMode=yes",
                "-oStrictHostKeyChecking=yes",
                "-oClearAllForwardings=yes",
                "-oForwardAgent=no",
                self.cfg["staging_host"],
                "receive-staging-v1",
                payload=packet,
                timeout=7500,
            )
        )
        require(
            response == {"state": "staged", "receipt": stamp(packet)}, "staging receipt mismatch"
        )
        return response

    def process(self, journal: Doc) -> Doc:
        pending = journal.get("pending")
        if not pending:
            candidates = self.runs(journal["number"])
            if not candidates:
                return {"state": "idle", "number": journal["number"]}
            pending = {"run": candidates[0]}
            journal["pending"] = pending
            save(self.path, journal)
        run = pending["run"]
        validate_run(run, self.cfg)
        require(run["number"] > journal["number"], "stale release")
        if "artifact" not in pending:
            self.checkout(run, journal.get("sha"))
            pending["artifact"] = self.invoke("publish", pending)
            require(pending["artifact"], "empty release")
            save(self.path, journal)
        if self.cfg["role"] == "publish-only":
            self.complete(pending, None)
            return {"state": "published", "number": run["number"]}
        receipt = self.dispatch(pending)
        self.complete(pending, receipt)
        return {**receipt, "number": run["number"]}

    def complete(self, packet: Doc, receipt: Doc | None) -> None:
        """仅入库与预生产验收分别归档，禁止用本地记录代替接收端回执。"""
        only = self.cfg["role"] == "publish-only"
        require(only == (receipt is None), "unexpected completion mode")
        state = "published" if only else "staged"
        run = packet["run"]
        outcome: Doc = {
            "state": state,
            "binding": self.binding,
            "number": run["number"],
            "sha": run["sha"],
            "packet": packet,
        }
        if receipt is not None:
            outcome["receipt"] = receipt
        save(self.root / f"{state}-{run['id']}-{run['attempt']}.json", outcome)
        save(self.path, outcome)

    def receive(self, journal: Doc, packet: Doc, *, resume: bool = False) -> Doc:
        require(self.cfg["role"] == "staging", "staging receiver disabled")
        require(
            set(packet) == {"run", "artifact"}
            and isinstance(packet["artifact"], dict)
            and packet["artifact"],
            "unexpected delivery payload",
        )
        run = packet["run"]
        validate_run(run, self.cfg)
        receipt = {"state": "staged", "receipt": stamp(packet)}
        if journal.get("receipt") == receipt:
            return receipt
        require(run["number"] > journal["number"], "stale or conflicting release")
        if "pending" in journal:
            require(resume and journal["pending"] == packet, "staging interrupted; inspect locally")
        else:
            require(not resume, "no pending deployment")
            journal["pending"] = packet
            save(self.path, journal)
        require(
            self.invoke("stage", packet) == {"state": "healthy"}, "staging health not confirmed"
        )
        self.complete(packet, receipt)
        return receipt

    def execute(self, action: str, *, approval: str | None = None) -> Doc:
        with (self.root / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if action == "init":
                require(not self.path.exists(), "already initialized")
                recent = self.runs(None) if self.publisher else []
                cursor = max((r["number"] for r in recent), default=0)
                save(self.path, {"binding": self.binding, "number": cursor})
                return {"state": "initialized", "number": cursor}
            journal = read(self.path)
            require(journal["binding"] == self.binding, "project binding changed")
            pending = journal.get("pending")
            if action == "status":
                packet = journal.get("packet", {})
                last_run = packet.get("run")
                published = (
                    journal.get("state") == "published"
                    and last_run is not None
                    and last_run["number"] == journal["number"]
                )
                return {
                    "role": self.cfg["role"],
                    "number": journal["number"],
                    "pending": pending["run"] if pending else None,
                    "confirmation": stamp(pending) if pending else None,
                    "published": "artifact" in pending if pending else published,
                    "last_published": last_run if self.publisher else None,
                    "last_success": last_run if journal.get("receipt") else None,
                    "last_digest": packet.get("artifact", {}).get("digest"),
                }
            if action == "reject":
                if not isinstance(pending, dict) or approval != stamp(pending):
                    raise Blocked("inspect the pending run first")
                run = pending["run"]
                require(run["number"] > journal["number"], "invalid pending sequence")
                save(self.root / f"rejected-{run['id']}-{run['attempt']}.json", pending)
                journal.pop("pending")
                journal["number"] = run["number"]
                save(self.path, journal)
                return {"state": "rejected", "number": run["number"]}
            if action == "resume":
                require(
                    not self.publisher and pending and approval == stamp(pending),
                    "inspect interrupted staging first",
                )
                if not isinstance(pending, dict):
                    raise Blocked("missing interrupted deployment")
                return self.receive(journal, pending, resume=True)
            if action == "receive":
                require(
                    not self.publisher
                    and os.environ.get("SSH_ORIGINAL_COMMAND") == "receive-staging-v1",
                    "expected restricted staging receiver",
                )
                return self.receive(journal, decode(sys.stdin.buffer.read(LIMIT + 1)))
            require(action == "poll" and self.publisher, "action not allowed for this role")
            return self.process(journal)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "poll", "receive", "status", "resume", "reject"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--confirm")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        result = Agent(args.config).execute(args.action, approval=args.confirm)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, Blocked) else type(exc).__name__
        print(json.dumps({"state": "blocked", "reason": reason}), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
