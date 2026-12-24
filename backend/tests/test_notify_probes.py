"""隔离探针的准入、故障与回收边界。只替换本进程内调用。"""

from __future__ import annotations

import hashlib
import importlib
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = str(Path(__file__).resolve().parents[2] / "scripts")


@pytest.mark.parametrize(
    "fault",
    [
        "collision",
        "abbreviated",
        "client",
        "mount",
        "unrelated",
        "incomplete",
        "rejected",
        "worker",
        "drain",
        "none",
    ],
)
def test_nginx_probes_bind_every_action_to_created_container_id(
    fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """启动失败、短 ID 或探针异常都不能按名称强删容器。"""
    monkeypatch.setattr(sys, "path", [SCRIPTS, *sys.path])
    monkeypatch.setenv("G2_DISPOSABLE_RUN", "isolated-notify-tests")
    nginx = importlib.import_module("verify_nginx_admission")
    created: list[str] = []
    removed: list[str] = []
    clients: list[str] = []
    calls: list[str] = []
    identities = ["a" * 64, "b" * 64]

    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert Path(args[0]).name == "docker_public.sh" and args[1:4] == ["run", "--", "docker"]
        cmd = args[4:]
        output, code, error = "", 0, ""
        if cmd[0] == "run":
            assert "--pull=never" in cmd and "org.sms.g2.run=isolated-notify-tests" in cmd
            network = cmd[cmd.index("--network") + 1]
            if "--detach" in cmd:
                assert network == "none"
                assert any(arg.endswith(":/status") for arg in cmd) == (not created)
                if fault == "collision":
                    code = 125
                elif fault == "abbreviated":
                    output = "a" * 12
                else:
                    output = identities[len(created)]
                    created.append(output)
            else:
                assert network == f"container:{created[-1]}"
                mode = cmd[-1]
                clients.append(mode)
                if fault == "client":
                    code = 1
                if mode == "switch":
                    mount = next(v for v in cmd if v.endswith(":/status"))
                    for number in ("1", "armed-1", "observed-1", "2", "armed-2", "observed-2"):
                        (Path(mount.removesuffix(":/status")) / number).touch()
        elif cmd[0] == "exec":
            assert cmd[1] == created[-1]
            if cmd[2] == "sh" and "/children" in cmd[4]:
                assert cmd[3] == "-ec" and "nginx.pid" in cmd[4]
                calls.append("workers")
                output = "12 invalid" if fault == "worker" else "12 14"
            elif cmd[2] == "sh" and '"/proc/$pid"' in cmd[4]:
                assert cmd[3] == "-ec" and cmd[5:] == ["--", "12", "14"]
                calls.append("drain")
                code = int(fault == "drain")
            elif cmd[2] == "sh":
                slot = "api" if calls.count("mount") == 2 else "api-next"
                body = f"server {slot}:8000;\n".encode()
                assert cmd[3] == "-ec" and "stat -c %s" in cmd[4] and "sha256sum" in cmd[4]
                assert cmd[5:] == [
                    "--",
                    "/etc/nginx/runtime-upstreams/active-api.conf",
                    str(len(body)),
                    hashlib.sha256(body).hexdigest(),
                ]
                calls.append("mount")
                code = int(fault == "mount" or fault == "incomplete" and len(calls) == 3)
            elif cmd[-1] == "/tmp/invalid.conf":
                calls.append("invalid")
                code, error = (
                    1,
                    "unavailable" if fault == "unrelated" else "invalid_nginx_directive",
                )
            elif cmd[2:] == ["nginx", "-t"]:
                calls.append("validate")
                code = int(fault == "rejected")
            else:
                assert cmd[2:6] == ["timeout", "45", "sh", "-ec"]
                assert cmd[6].index('touch "ready-$1"') < cmd[6].index('while ! test -f "armed-$1"')
                assert cmd[6].endswith('touch "reload-$1"; exec nginx -s reload')
                assert cmd[7:] == ["--", str(calls.count("reload") + 1)]
                calls.append("reload")
        else:
            assert cmd == ["rm", "--force", created[-1]]
            removed.append(cmd[-1])
        return subprocess.CompletedProcess(args, code, output + "\n", error)

    monkeypatch.setattr(nginx.subprocess, "run", run)
    if fault == "none":
        nginx.main()
        assert created == identities and clients == ["direct", "switch", "external"]
        assert calls == ["mount", "invalid"] + 2 * [
            "mount",
            "validate",
            "workers",
            "reload",
            "drain",
        ]
    else:
        with pytest.raises(RuntimeError):
            nginx.main()
        assert len(created) == int(fault not in {"collision", "abbreviated"})
        assert calls.count("reload") == int(fault == "drain")
        assert calls.count("validate") == int(fault in {"rejected", "worker", "drain"})
        if fault in {"mount", "unrelated"}:
            assert clients == ["direct"]
        if fault in {"incomplete", "rejected"}:
            assert calls[:3] == ["mount", "invalid", "mount"]
    assert removed == created


@pytest.fixture
def observer(monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace

    from app import settings

    monkeypatch.syspath_prepend(SCRIPTS)
    monkeypatch.setenv("G2_DISPOSABLE_RUN", "local-isolated-047")
    cfg = SimpleNamespace(
        vendor_mock=True,
        channel_mock=True,
        environment="development",
        sms_component="channel",
        notify_flags={"paid_fallback": True},
        notify_fallback_app_id=3,
    )
    monkeypatch.setattr(settings, "get_settings", lambda: cfg)
    return cfg


@pytest.mark.parametrize("target", ["robot", "mail", "fallback"])
@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("environment", "production"),
        ("vendor_mock", False),
        ("channel_mock", False),
        ("sms_component", "api"),
        ("G2_DISPOSABLE_RUN", ""),
    ],
)
def test_observers_require_isolated_mock(
    target: str, field: str, replacement: object, observer, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.channels import worker

    entry = importlib.import_module("g2_observe_" + target)
    if field == "G2_DISPOSABLE_RUN":
        monkeypatch.delenv(field)
    else:
        setattr(observer, field, replacement)
    monkeypatch.setattr(worker, "main", lambda: pytest.fail("worker started outside scope"))
    with pytest.raises(RuntimeError, match="Mock"):
        entry.main()


@pytest.mark.parametrize("flag", ["notify_fallback_app_id", "notify_flags"])
def test_backup_probe_requires_independent_opt_in(
    observer, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    from app.channels import worker

    if flag == "notify_flags":
        observer.notify_flags["paid_fallback"] = False
    else:
        observer.notify_fallback_app_id = None
    monkeypatch.setattr(worker, "main", lambda: pytest.fail("unapproved backup"))
    with pytest.raises(RuntimeError, match="Mock"):
        importlib.import_module("g2_observe_fallback").main()


@pytest.mark.parametrize("kind", ["robot", "fallback"])
def test_http_probes_record_only_counts_or_time(
    kind: str, observer, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    import re

    from app.channels import worker
    from app.channels.transport import MockWire

    original = MockWire.response

    def simulate() -> None:
        wire = MockWire()
        # 令牌调用不能消耗样例，也不能把凭据放进观察记录。
        assert b"access_token" in wire.response("token").read()
        if kind == "robot":
            assert wire.response("robot").read()
        else:
            received = []
            for _ in range(3):
                response = wire.response("application")
                response.read()
                received.append(response.json())
            assert received == [
                {"errcode": 0},
                {"errcode": 81013},
                {"errcode": 81013, "msgid": "conflict"},
            ]
            with pytest.raises(RuntimeError, match="unexpected"):
                wire.response("application")

    monkeypatch.setattr(worker, "main", simulate)
    importlib.import_module("g2_observe_" + kind).main()
    assert MockWire.response is original
    observed = capfd.readouterr()
    assert not observed.err
    if kind == "robot":
        assert re.fullmatch(r"G2_ROBOT_INVOKE_NS=[1-9]\d*\n", observed.out)
    else:
        assert observed.out == "G2_FALLBACK_PRIMARY\n" * 3


@pytest.mark.parametrize("early", [True, False])
def test_mail_probe_uninstalls_even_on_worker_exit(
    early: bool, observer, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    import json
    from uuid import uuid4

    from app.channels import mail_supervisor as parent
    from app.channels import worker

    before = parent._ARGV
    event = parent.Supervisor.event
    nonce = uuid4().hex
    identity = parent.Identity(1234, "mock-start", nonce, uuid4())

    def simulate() -> None:
        assert before != parent._ARGV
        if early:
            raise OSError("startup failure")
        actor = parent.Supervisor()
        actor.event("armed", identity)
        assert before == parent._ARGV

    monkeypatch.setattr(worker, "main", simulate)
    entry = importlib.import_module("g2_observe_mail")
    if early:
        with pytest.raises(OSError, match="startup"):
            entry.main()
    else:
        entry.main()
    assert before == parent._ARGV and parent.Supervisor.event is event
    observed = capfd.readouterr()
    assert not observed.err and nonce not in observed.out
    if early:
        assert observed.out == ""
    else:
        value = json.loads(observed.out.removeprefix("G2_SMTP_EVENT="))
        assert value.pop("ns") > 0
        assert value == {
            "nonce": hashlib.sha256(nonce.encode()).hexdigest()[:16],
            "phase": "armed",
            "pid": 1234,
            "start": identity.started,
            "attempt": identity.attempt.hex,
        }


def test_switch_requires_persistent_connection_before_signalling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两次请求使用相同 socket。首包拒绝 close，复用后的完整响应允许正常关闭。"""
    import socket

    monkeypatch.syspath_prepend(SCRIPTS)
    nginx = importlib.import_module("verify_nginx_admission")
    response = b"HTTP/1.1 200 OK\r\nContent-Length: 7\r\nConnection: %s\r\n\r\nprimary"
    client, server = socket.socketpair()
    with client, server:
        client.settimeout(1)
        server.settimeout(1)
        for reserve, connection in ((True, b"keep-alive"), (False, b"close")):
            server.sendall(response % connection)
            assert nginx.reuse(client, reserve=reserve) == "primary"
            assert server.recv(256) == b"GET /api/probe HTTP/1.1\r\nHost: test\r\n\r\n"
    client, server = socket.socketpair()
    with client, server:
        client.settimeout(1)
        server.sendall(response % b"close")
        with pytest.raises(RuntimeError, match="persistent connection"):
            nginx.reuse(client, reserve=True)


def test_switch_reports_disconnect_without_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    from http.client import RemoteDisconnected

    monkeypatch.syspath_prepend(SCRIPTS)
    nginx = importlib.import_module("verify_nginx_admission")
    client, server = socket.socketpair()
    with client, server:
        client.settimeout(1)
        server.shutdown(socket.SHUT_WR)
        with pytest.raises(RemoteDisconnected):
            nginx.reuse(client)


@pytest.mark.parametrize("fault", ["truncated", "persistent", "wrong-slot", "refused", "none"])
def test_admission_only_counts_completed_responses(
    monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """收到状态行不等于完整通过，拒绝半包、错误上游、超额拒绝或仍在复用的连接。"""
    import socket
    from http.client import IncompleteRead

    monkeypatch.syspath_prepend(SCRIPTS)
    nginx = importlib.import_module("verify_nginx_admission")
    client, server = socket.socketpair()
    with client, server:
        client.settimeout(1)
        code = b"503" if fault == "refused" else b"200"
        mode = b"keep-alive" if fault == "persistent" else b"close"
        body = b"missing|" if fault == "wrong-slot" else b"primary|"
        response = b"HTTP/1.1 %s Test\r\nContent-Length: 8\r\nConnection: %s\r\n\r\n" % (code, mode)
        server.sendall(response + (body[:5] if fault == "truncated" else body))
        server.shutdown(socket.SHUT_WR)
        if fault == "none":
            nginx.finish_response(client, 200)
        else:
            with pytest.raises(IncompleteRead if fault == "truncated" else AssertionError):
                nginx.finish_response(client, 200)


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "before_reload",
        "stale",
        "early",
        "bad_status",
        "unknown_worker",
        "replaced",
        "wrong_origin",
    ],
)
def test_switch_tracks_retiring_workers_and_validates_after_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """重载中不同代的响应可交错，但同代改投、排空后回流、偷换长连接均拒绝。"""
    import socket

    monkeypatch.syspath_prepend(SCRIPTS)
    nginx = importlib.import_module("verify_nginx_admission")
    monkeypatch.setattr(nginx.time, "sleep", lambda _: None)
    for marker, pids in [(1, "11 12"), (2, "23 24")]:
        (tmp_path / f"workers-{marker}").write_text(pids)
        (tmp_path / f"ready-{marker}").touch()
        if marker != 1 or fault != "before_reload":
            (tmp_path / f"reload-{marker}").touch()
    replies = [
        ("primary", 11),
        ("primary", 11),
        ("candidate", 23),
        ("primary", 12),
        ("candidate", 23),
        ("candidate", 24),
        ("candidate", 24),
        ("primary", 31),
        ("candidate", 23),
        ("primary", 31),
        ("primary", 32),
    ]
    if fault == "stale":
        replies[4] = ("primary", 11)
    if fault == "early":
        replies[1] = ("candidate", 12)
    if fault == "wrong_origin":
        replies[7] = ("candidate", 32)
    paths: list[str] = []

    def fetch(path: str) -> tuple[int, str]:
        index = len(paths)
        paths.append(path)
        if index in (3, 8):
            marker = 1 if index == 3 else 2
            assert (tmp_path / f"observed-{marker}").is_file()
            (tmp_path / f"drained-{marker}").touch()
        name, pid = replies[index]
        if fault == "unknown_worker" and index == 2:
            return 200, "candidate|||"
        status = 503 if fault == "bad_status" and index == 3 else 200
        return status, f"{name}|ip|http|{pid}"

    sockets: list[socket.socket] = []

    def keep(connection: socket.socket, *, reserve: bool = False) -> str:
        if reserve:
            sockets.append(connection)
        assert connection is sockets[-1] and connection.fileno() >= 0
        if not reserve and fault == "replaced":
            return "primary|||12"
        return "primary|||11" if len(sockets) == 1 else "candidate|||23"

    monkeypatch.setattr(nginx, "reuse", keep)
    if fault == "none":
        report = nginx.switch_probe(socket.socket, fetch, tmp_path)
        assert report["timeline"] == ["primary", "candidate", "primary"]
        assert report["reused"] == len(sockets) == 2
        assert report["responses"] == len(replies) == len(paths)
        assert report["samples"] == [(slot, str(pid)) for slot, pid in replies]
        assert paths == ["/api/probe", "/readyz"] * 5 + ["/api/probe"]
    else:
        match = {
            "before_reload": "premature handoff",
            "stale": "retired worker returned",
            "early": "retiring worker changed upstream",
            "bad_status": "switch status 503",
            "unknown_worker": "unknown worker or upstream",
            "replaced": "switched long connection",
            "wrong_origin": "new worker misrouted",
        }
        with pytest.raises((AssertionError, RuntimeError), match=match[fault]):
            nginx.switch_probe(socket.socket, fetch, tmp_path)
    assert all(sock.fileno() == -1 for sock in sockets)


@pytest.mark.parametrize("wire", [b"", b"HTTP/1.1 503 Busy\r\n\r\n", b"HTTP/1.1 100 "])
def test_slow_body_requires_continue_before_assuming_admission(
    monkeypatch: pytest.MonkeyPatch, wire: bytes
) -> None:
    import socket

    monkeypatch.syspath_prepend(SCRIPTS)
    nginx = importlib.import_module("verify_nginx_admission")
    client, server = socket.socketpair()
    with client, server:
        client.settimeout(1)
        server.sendall(wire)
        server.shutdown(socket.SHUT_WR)
        with pytest.raises(RuntimeError, match="missing HTTP 100"):
            nginx.expect_continue(client)


def test_continue_preserves_queued_final_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    """中间响应后到达的拒绝也不能当作持有名额。"""
    import socket

    monkeypatch.syspath_prepend(SCRIPTS)
    nginx = importlib.import_module("verify_nginx_admission")
    client, server = socket.socketpair()
    with client, server:
        client.settimeout(1)
        server.sendall(
            b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 503 Busy\r\nContent-Length: 0\r\n\r\n"
        )
        nginx.expect_continue(client)
        with pytest.raises(AssertionError, match="503"):
            nginx.finish_response(client, 200)
