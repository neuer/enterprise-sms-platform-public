"""兼容发布 Unit A。所有切换均持有生命周期锁，失败不触发整栈停服。"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from api_upstream import FILE, SLOTS, read_slot, replace_checked
from release_contract import DIGEST, HASH, ReleaseError


@dataclass(frozen=True)
class Instance:
    cid: str
    image: str
    operation: str = ""

    def __post_init__(self) -> None:
        if not HASH.fullmatch(self.cid) or not DIGEST.fullmatch(self.image):
            raise ReleaseError("container identity is not pinned")


class Runtime(Protocol):
    def current(self, slot: str) -> Instance | None: ...
    def start(self) -> None: ...
    def primary(self, image: str) -> None: ...
    def ready(self, slot: str, *, warmup: bool = False) -> None: ...
    def validate(self, slot: str) -> None: ...
    def reload(self) -> str: ...
    def routed(self, slot: str) -> None: ...
    def drain(self, workers: str) -> None: ...
    def remove(self, cid: str) -> None: ...


@dataclass(frozen=True)
class Pair:
    operation: str
    previous: Instance
    target: str
    web: Instance

    def __post_init__(self) -> None:
        if not DIGEST.fullmatch(self.operation) or not DIGEST.fullmatch(self.target):
            raise ReleaseError("invalid release binding")
        if self.previous.image == self.target:
            raise ReleaseError("API image unchanged")


class Rolling:
    """持久化先于副作用。中断后重新核两端，不因文件指向改变就认定已成功。"""

    def __init__(
        self,
        directory: Path,
        runtime: Runtime,
        pair: Pair,
        state: dict[str, str],
        save: Callable[[dict[str, str]], None],
    ) -> None:
        self.path, self.runtime, self.pair, self.state, self.save = (
            directory,
            runtime,
            pair,
            state,
            save,
        )
        binding = {
            "operation": pair.operation,
            "previous": pair.previous.cid,
            "from": pair.previous.image,
            "to": pair.target,
            "web": pair.web.cid,
            "web_image": pair.web.image,
        }
        if state and any(state.get(k) != v for k, v in binding.items()):
            raise ReleaseError("rolling journal mismatch")
        self.fresh = not state
        state.update(binding)

    def mark(self, stage: str, **fields: str) -> None:
        self.state.update(fields, stage=stage)
        self.save(dict(self.state))

    def web(self) -> None:
        if self.runtime.current("web") != self.pair.web:
            raise ReleaseError("unverified proxy identity")

    def candidate(self) -> Instance | None:
        current = self.runtime.current("api-next")
        if current and (
            current.image != self.pair.target
            or current.operation != self.pair.operation
            or self.state.get("candidate", current.cid) != current.cid
        ):
            raise ReleaseError("unowned candidate")
        return current

    def confirm(self, slot: str, expected: Instance, *, warmup: bool = False) -> None:
        if self.runtime.current(slot) != expected:
            raise ReleaseError("unexpected API container")
        self.runtime.ready(slot, warmup=warmup)

    def switch(self, slot: str, expected: Instance) -> None:
        """实测流向、旧 worker 退出及主端健康，三者缺一不能移除另一端。"""
        self.web()
        self.confirm(slot, expected)
        self.mark("publishing", destination=slot)
        replace_checked(self.path, slot, lambda: self.runtime.validate(slot))
        self.mark("reloading")
        workers = self.runtime.reload()
        self.mark("checking", retiring=workers)
        self.runtime.routed(slot)
        self.mark("draining")
        self.runtime.drain(workers)
        self.web()
        self.confirm(slot, expected)
        self.runtime.routed(slot)
        self.mark("drained", verified=expected.cid)

    def retire(self, main: Instance) -> None:
        if read_slot(self.path) != "api" or self.state.get("verified") != main.cid:
            raise ReleaseError("drain evidence required")
        self.web()
        self.confirm("api", main)
        self.runtime.routed("api")
        candidate = self.candidate()
        if candidate:
            if self.state.get("candidate") != candidate.cid:
                raise ReleaseError("candidate was never bound")
            self.mark("removing")
            self.runtime.remove(candidate.cid)
        if self.runtime.current("api-next") is not None:
            raise ReleaseError("candidate removal not verified")

    def _replace(self, candidate: Instance, image: str) -> Instance:
        """只有候选已接流且旧 worker 全排空，才允许替换主端。"""
        if (
            self.state.get("verified") != candidate.cid
            or read_slot(self.path) != "api-next"
        ):
            raise ReleaseError("primary still in use")
        self.confirm("api-next", candidate)
        self.runtime.routed("api-next")
        main = self.runtime.current("api")
        if main and main.image not in {self.pair.previous.image, self.pair.target}:
            raise ReleaseError("unexpected primary image")
        if main is None or main.image != image:
            self.mark("replacing", primary_image=image)
            self.runtime.primary(image)
            main = self.runtime.current("api")
        if not main or main.image != image:
            raise ReleaseError("primary upgrade incomplete")
        self.confirm("api", main, warmup=True)
        self.mark("primary_ready", primary=main.cid)
        return main

    def restore(self) -> None:
        """失败时仅向经确认的旧镜像回切。找不到健康替代则保留现场。"""
        self.web()
        primary = self.runtime.current("api")
        candidate = self.candidate()
        if not primary or primary.image != self.pair.previous.image:
            if candidate is None or candidate.cid != self.state.get("candidate"):
                raise ReleaseError("no verified fallback")
            self.switch("api-next", candidate)
            primary = self._replace(candidate, self.pair.previous.image)
        elif (
            primary.cid != self.pair.previous.cid
            and self.state.get("primary_image") != primary.image
        ):
            raise ReleaseError("previous primary changed")
        self.confirm("api", primary)
        self.mark("restoring", fallback=primary.cid)
        self.switch("api", primary)
        self.retire(primary)
        self.mark("rolled_back")

    def run(self) -> None:
        self.web()
        slot = read_slot(self.path)
        main, candidate = self.runtime.current("api"), self.candidate()
        if self.fresh:
            if slot != "api" or candidate is not None:
                raise ReleaseError("unclean rolling baseline")
            self.confirm("api", self.pair.previous)
            self.runtime.routed("api")
            self.mark("checked")
        elif self.state.get("rollback") == "yes":
            self.restore()
            raise ReleaseError("previous release restored")
        elif main and main.image == self.pair.target and candidate is None:
            if main.cid != self.state.get("primary") or self.state.get("stage") not in {
                "removing",
                "complete",
            }:
                raise ReleaseError("incomplete retirement evidence")
            self.switch("api", main)
            self.retire(main)
            self.mark("complete")
            return
        elif candidate is None and (self.state.get("candidate") or slot != "api"):
            raise ReleaseError("missing bound candidate")
        elif (
            main
            and main not in (self.pair.previous,)
            and main.image != self.pair.target
        ):
            raise ReleaseError("primary identity drift")
        try:
            if candidate is None:
                self.confirm("api", self.pair.previous)
                self.mark("starting")
                self.runtime.start()
                candidate = self.candidate()
            if not candidate:
                raise ReleaseError("candidate missing")
            self.mark("warming", candidate=candidate.cid)
            self.confirm("api-next", candidate, warmup=True)
            self.switch("api-next", candidate)
            primary = self._replace(candidate, self.pair.target)
            self.switch("api", primary)
            self.retire(primary)
            self.mark("complete")
        except Exception as exc:
            if self.state.get("stage") in {"removing", "complete"}:
                raise ReleaseError(
                    "verify primary and retirement before recovery"
                ) from exc
            self.mark("recovering", rollback="yes", interrupted=self.state["stage"])
            self.restore()
            raise ReleaseError("previous release restored") from exc


class Command(Protocol):
    def __call__(self, *cmd: str, timeout: int = 60) -> str: ...


class DockerRuntime:
    """只操作已核验的项目实例。就绪检查从 Web 网络实际访问监听端口。"""

    def __init__(
        self,
        project: str,
        command: Command,
        start: Callable[[], None],
        primary: Callable[[str], None],
    ) -> None:
        self.project, self.call, self.start, self.primary = (
            project,
            command,
            start,
            primary,
        )

    def current(self, slot: str) -> Instance | None:
        if slot not in ("api", "api-next", "web"):
            raise ReleaseError("invalid service")
        cid = self.call(
            "docker",
            "ps",
            "--all",
            "-q",
            "--no-trunc",
            "--filter",
            "label=com.docker.compose.project=" + self.project,
            "--filter",
            "label=com.docker.compose.service=" + slot,
            "--filter",
            "label=com.docker.compose.oneoff=False",
        )
        if not cid:
            return None
        if not HASH.fullmatch(cid):
            raise ReleaseError("ambiguous service")
        image, operation = json.loads(
            self.call(
                "docker",
                "inspect",
                "--format",
                '[{{json .Image}},{{json (index .Config.Labels "org.sms.roll.operation")}}]',
                cid,
            )
        )
        return Instance(cid, image, operation or "")

    def _web(self, script: str, *args: str, timeout: int = 12) -> str:
        web = self.current("web")
        if not web:
            raise ReleaseError("proxy unavailable")
        return self.call(
            "docker", "exec", web.cid, "sh", "-ec", script, "--", *args, timeout=timeout
        )

    def ready(self, slot: str, *, warmup: bool = False) -> None:
        if slot not in ("api", "api-next"):
            raise ReleaseError("unknown probe")
        self._web(
            'n="$2"; while :; do if wget -T 3 -O /dev/null -S "http://$1:8000/readyz" '
            '2>&1 | grep -E "HTTP/1[.][01] 200 " >/dev/null; then exit 0; fi; '
            'n=$((n-1)); test "$n" -gt 0; sleep 1; done',
            slot,
            "90" if warmup else "1",
            timeout=180 if warmup else 8,
        )

    def validate(self, slot: str) -> None:
        """容器看到的长度和内容都须与宿主预期一致，语法检查失败不重试。"""
        if slot not in SLOTS:
            raise ReleaseError("invalid config target")
        body = SLOTS[slot].encode()
        self._web(
            'f="$1"; ok=0; for n in $(seq 1 30); do '
            'if [ ! -L "$f" ] && [ -f "$f" ] && [ "$(stat -c %s "$f")" = "$2" ] '
            '&& [ "$(sha256sum "$f" | cut -d" " -f1)" = "$3" ]; then '
            'ok=$((ok+1)); [ "$ok" -lt 2 ] || exit 0; else ok=0; fi; '
            "sleep .1; done; exit 1",
            "/etc/nginx/runtime-upstreams/" + FILE,
            str(len(body)),
            hashlib.sha256(body).hexdigest(),
        )
        self._web("nginx -t")

    def reload(self) -> str:
        workers = self._web(
            'pid=$(cat /tmp/nginx.pid); cat "/proc/$pid/task/$pid/children"; nginx -s reload'
        ).strip()
        if not re.fullmatch(r"[0-9]+(?:\s+[0-9]+)*", workers):
            raise ReleaseError("proxy generation unavailable")
        return workers

    def routed(self, slot: str) -> None:
        visible = self.current(slot)
        if not visible:
            raise ReleaseError("route destination missing")
        template = (
            '{{(index .NetworkSettings.Networks "'
            + self.project
            + '_ingress").IPAddress}}'
        )
        ip = ipaddress.IPv4Address(
            self.call("docker", "inspect", "--format", template, visible.cid)
        )
        self._web(
            "for n in $(seq 1 30); do "
            "r=$(wget -T 3 -S -O /dev/null http://127.0.0.1:18081/readyz 2>&1) || exit 1; "
            'echo "$r" | grep -Eq "HTTP/1[.][01] 200 " || exit 1; '
            'echo "$r" | grep -Fq "X-Sms-Route: $1:8000" && exit 0; '
            "sleep .1; done; exit 1",
            str(ip),
            timeout=20,
        )

    def drain(self, workers: str) -> None:
        if not re.fullmatch(r"[0-9]+(?:\s+[0-9]+)*", workers):
            raise ReleaseError("missing worker set")
        self._web(
            'for n in $(seq 1 150); do left=0; for pid in "$@"; do '
            'if test -d "/proc/$pid"; then left=1; fi; done; '
            'test "$left" = 1 || exit 0; sleep .5; done; exit 1',
            *workers.split(),
            timeout=85,
        )

    def remove(self, cid: str) -> None:
        candidate = self.current("api-next")
        if not candidate or candidate.cid != cid:
            raise ReleaseError("refuse unbound removal")
        self.call("docker", "rm", "-f", cid)


DARK_CONSUMERS = (
    "worker-realtime",
    "worker-report",
    "worker-bulk",
    "worker-callback",
    "outbox-dispatcher",
    "beat",
    "worker-channel",
)
UNIT_B_STEPS = ("roles", "acl", "migrate", "verify", *DARK_CONSUMERS)


def complete_foundation(
    progress: dict[str, str],
    *,
    revision: Callable[[], str],
    invoke: Callable[[str], None],
    save: Callable[[dict[str, str]], None],
) -> None:
    """Unit B 只向前恢复。执行前落在途标识，失败保留双头 API 和原数据库。"""
    from release_contract import NOTIFY, PRE_NOTIFY

    if set(progress) - {"last", "inflight"}:
        raise ReleaseError("invalid unit B progress")
    last = progress.get("last")
    if last is not None and last not in UNIT_B_STEPS:
        raise ReleaseError("unexpected unit B checkpoint")
    start = UNIT_B_STEPS.index(last) + 1 if last else 0
    inflight = progress.get("inflight")
    if inflight is not None and (
        start >= len(UNIT_B_STEPS) or inflight != UNIT_B_STEPS[start]
    ):
        raise ReleaseError("out-of-order unit B operation")
    head = revision()
    migration = UNIT_B_STEPS.index("migrate")
    if head == NOTIFY:
        if start <= migration and inflight != "migrate":
            raise ReleaseError("missing unit B migration receipt")
        # 丢失最后一次提交应答时不重做迁移。目录终检独立于版本号。
        invoke("verify")
    elif head != PRE_NOTIFY or start > migration:
        raise ReleaseError("unexpected revision during unit B recovery")
    for step in UNIT_B_STEPS[start:]:
        progress["inflight"] = step
        save(dict(progress))
        if not (step == "migrate" and head == NOTIFY):
            invoke(step)
        expected = PRE_NOTIFY if step in ("roles", "acl") else NOTIFY
        if revision() != expected:
            raise ReleaseError("unexpected version after " + step)
        progress.clear()
        progress["last"] = step
        save(dict(progress))
    invoke("verify")
