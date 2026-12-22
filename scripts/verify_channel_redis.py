"""在 verify_redis_domains 创建的无网络临时 Redis 验证增量 ACL 和 AOF。"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess as sp
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy/scripts"))
from prepare_runtime_secrets import (  # noqa: E402
    broker_runtime_material,
    control_runtime_material,
    maintenance_material,
)

LUA = (ROOT / "backend/app/channels/pacer.lua").read_bytes()
SCRIPT_ID = hashlib.sha1(LUA, usedforsecurity=False).hexdigest()
DOMAINS = ("broker", "auth", "control")


def check(passed: bool, name: str) -> None:
    if not passed:
        raise RuntimeError(name)


def prepare(root: Path) -> None:
    """生成临时材料。传给 Redis 的只有各自的 server 文件。"""
    data = {f"redis_{d}_password": secrets.token_hex(32).encode() for d in DOMAINS}
    seed = data["redis_broker_password"]
    data.update(broker_runtime_material(seed))
    data.update(control_runtime_material(seed, data["redis_control_password"]))
    data.update(maintenance_material(data))
    for name, body in data.items():
        with (root / name).open("xb") as output:
            os.fchmod(output.fileno(), 0o400)
            output.write(body)


class Probe:
    def __init__(self, root: Path, suffix: str, domain: str) -> None:
        self.root = root
        self.domain = domain
        self.cid = f"sms-redis-domain-{domain}-{suffix}"
        meta = json.loads(sp.check_output(["docker", "inspect", self.cid]))[0]
        check(meta["HostConfig"]["NetworkMode"] == "none", "network exposed")
        check(meta["Config"]["Labels"]["org.sms.redis.probe"] == suffix, "wrong owner")
        self.cid = meta["Id"]
        self.exec("test -S /run/redis/admin.sock && test $(stat -c %a /run/redis/admin.sock) = 600")
        self.exec(
            "test ! -e /run/secrets/redis_reload_key && ! grep -q 'maintainer' /run/redis/users.acl"
        )

    def exec(self, command: str, data: bytes = b"", *, ok: bool = True) -> str:
        proc = sp.run(
            ["docker", "exec", "-i", self.cid, "sh", "-ec", command],
            input=data,
            capture_output=True,
            timeout=15,
        )
        check((proc.returncode == 0) == ok, "unexpected Redis probe exit " + self.domain)
        return proc.stdout.decode().strip()

    def apply(self, mode: str, *, ok: bool = True) -> None:
        key = (self.root / f"redis_{self.domain}_reload_key").read_bytes()
        self.exec("redis-acl-apply " + mode, key + b"\n", ok=ok)
        self.exec("! grep -q 'maintainer' /run/redis/users.acl")

    def query(self, user: str, *commands: str, denied: bool = False) -> list[str]:
        key = (
            "redis_control_" + user
            if user.startswith("channel_")
            else user.replace("sms_", "redis_")
        )
        password = (self.root / f"{key}_password").read_text()
        body = f"AUTH {user} {password}\n" + "\n".join(commands) + "\n"
        result = self.exec("redis-cli --raw -s /run/redis/admin.sock 2>&1", body.encode())
        lines = [line for line in result.splitlines() if line]
        if denied:
            check(
                bool(lines) and lines[0].partition(" ")[0] == "WRONGPASS", "retired user accepted"
            )
            return []
        check(bool(lines) and lines[0] == "OK", "auth " + user)
        return lines[1:]

    def matrix(self, user: str, cases: dict[str, str]) -> None:
        results = self.query(user, *cases)
        check(len(results) == len(cases), "incomplete matrix " + user)
        for (command, expected), result in zip(cases.items(), results, strict=True):
            label = user + " " + command.split()[0]
            check(
                result == expected
                or (expected in {"NOSCRIPT", "NOPERM"} and result.partition(" ")[0] == expected),
                label + " expected " + expected,
            )
            print("ACL PASS", label, command.split()[1][:16], expected)

    def fault(self) -> None:
        """只破坏一次性实例的未生效候选文件，验证原子回退。"""
        before = self.exec("sha256sum /run/redis/users.acl")
        self.exec("cd /run/redis && cp active.acl good && echo invalid >>active.acl")
        self.apply("active", ok=False)
        self.exec("cd /run/redis && mv good active.acl")
        check(self.exec("sha256sum /run/redis/users.acl") == before, "rollback failed")
        print("RECOVERY PASS", self.domain, "invalid ACL restored", before[:64])


def run(root: Path, suffix: str, *, restart: bool) -> None:
    ctrl = Probe(root, suffix, "control")
    broker = Probe(root, suffix, "broker")
    auth = Probe(root, suffix, "auth")
    script = "SCRIPT LOAD " + json.dumps(LUA.decode())
    invoke = f"EVALSHA {SCRIPT_ID} 1 ch_rl:probe "
    if not restart:
        for probe in (ctrl, broker, auth):
            probe.fault()
            probe.apply("active")
        for domain, role in ((ctrl, "sms_control"), (broker, "sms_broker_dispatcher")):
            memory = domain.query(role, "INFO memory")
            check(any(item.startswith("used_memory:") for item in memory), "memory monitor")
            check(any(item.startswith("maxmemory:") for item in memory), "memory ceiling")
            domain.matrix(role, {"INFO server": "NOPERM", "CONFIG GET maxmemory": "NOPERM"})
        broker.matrix("sms_broker_beat", {"INFO memory": "NOPERM"})
        broker.matrix(
            "sms_broker_beat",
            {"LPUSH channel x": "NOPERM", "SADD _kombu.binding.channel x": "NOPERM"},
        )
        broker.matrix(
            "sms_broker_dispatcher",
            {
                "LPUSH channel x": "1",
                "SADD _kombu.binding.channel x": "1",
                "RPOP channel": "NOPERM",
            },
        )
        broker.matrix(
            "sms_broker_channel",
            {
                "LLEN channel": "1",
                "SADD _kombu.binding.channel x": "NOPERM",
                "RPOP channel": "x",
                "LPUSH channel x": "NOPERM",
                "HSET unacked:channel sample x": "1",
                "HSET unacked:callback sample x": "NOPERM",
                "RPOP realtime": "NOPERM",
                "LPUSH bulk x": "NOPERM",
                "PUBLISH celery.pidbox x": "NOPERM",
            },
        )
        broker.apply("rollback")
        broker.matrix(
            "sms_broker_dispatcher",
            {
                "LPUSH channel x": "NOPERM",
                "SADD _kombu.binding.channel x": "NOPERM",
                "LPUSH callback x": "1",
            },
        )
        broker.query("sms_broker_channel", "PING", denied=True)
        broker.apply("active")
        ctrl.matrix(
            "channel_loader",
            {script: SCRIPT_ID, f"SET ch_script:v1 {SCRIPT_ID}": "OK", invoke + "denied": "NOPERM"},
        )
        ctrl.matrix(
            "channel_ctrl",
            {
                script: "NOPERM",
                "SET ch_script:v1 x": "NOPERM",
                "SET ch_tok:probe x PX 600000": "OK",
                **{invoke + str(i): "1" if i <= 18 else "0" for i in range(1, 20)},
            },
        )
        ctrl.matrix("sms_control", {"SET ch_script:v1 x": "NOPERM", "ZCARD ch_rl:probe": "NOPERM"})
        ctrl.apply("rollback")
        ctrl.query("channel_ctrl", "PING", denied=True)
        ctrl.exec("grep '^user default reset off ' /run/redis/users.acl | grep -q '~ch_rl:'")
        ctrl.apply("active")
    else:
        ctrl.matrix("channel_ctrl", {"GET ch_script:v1": SCRIPT_ID, invoke + "new": "NOSCRIPT"})
        ctrl.matrix("channel_loader", {script: SCRIPT_ID})
        ctrl.matrix("channel_ctrl", {f"EVALSHA {SCRIPT_ID} 1 ch_rl:new x": "1"})
        auth.matrix("sms_auth", {"GET auth:probe": "isolated-auth"})
    snapshot = ctrl.query(
        "channel_ctrl", "ZCARD ch_rl:probe", "GET ch_tok:probe", "GET ch_script:v1"
    )
    snapshot += broker.query("sms_broker_channel", "HGET unacked:channel sample")
    check(snapshot == ["18", "x", SCRIPT_ID, "x"], "lost channel state")
    print(
        "AOF PASS",
        "after" if restart else "before",
        len(snapshot),
        hashlib.sha256(json.dumps(snapshot).encode()).hexdigest(),
    )


if __name__ == "__main__":
    op, folder, token = sys.argv[1:]
    if op == "prepare":
        prepare(Path(folder))
    else:
        run(Path(folder), token, restart=op == "after")
