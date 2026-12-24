"""本地验收工具的归属检查和原始样本反例。不会调用 Docker 或外部接收方。"""

from __future__ import annotations

import http.client
import importlib
import io
import socket
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

SCRIPTS = str(Path(__file__).resolve().parents[2] / "scripts")


@pytest.fixture
def topology(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.syspath_prepend(SCRIPTS)
    scope = importlib.import_module("g2_scope")
    stream = importlib.import_module("g2_loopback")
    project, run = "test-proofs", "mock-witness-408"
    env = dict(
        COMPOSE_PROJECT_NAME=project,
        G2_DISPOSABLE_RUN=run,
        ENVIRONMENT="development",
        AUTH_MOCK="1",
        VENDOR_MOCK="1",
        CHANNEL_MOCK="1",
        DEBUG="1",
        SMS_DEV_ISOLATE="true",
        WEB_BIND_IP="127.0.0.1",
        SMS_INGRESS_SUBNET="172.27.3.0/24",
        SMS_WEB_INGRESS_IPV4="172.27.3.2",
        SMS_API_INGRESS_IPV4="172.27.3.3",
        API_PORT="12801",
        WEB_PORT="12802",
        MOCK_VENDOR_PORT="12803",
        SMS_RUNTIME_ROOT=str(tmp_path / run / "runtime"),
    )
    for k in ("api", "web", "postgres", "redis"):
        env[f"SMS_{k.upper()}_IMAGE"] = f"{project}-{k}:local"
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return scope, stream, env, project, run


def test_no_reserved_network_or_endpoint(topology) -> None:
    scope, _, env, project, run = topology
    assert scope.check_environment(env) == (project, run)
    for prefix in ("127.0.0", "169.254.4", "192.0.2", "0.0.0"):
        with pytest.raises(ValueError, match="network"):
            scope.check_environment(
                dict(
                    env,
                    SMS_INGRESS_SUBNET=f"{prefix}.0/24",
                    SMS_API_INGRESS_IPV4=f"{prefix}.2",
                    SMS_WEB_INGRESS_IPV4=f"{prefix}.3",
                )
            )
    for tail in ("0", "255"):
        with pytest.raises(ValueError, match="network"):
            scope.check_environment(dict(env, SMS_API_INGRESS_IPV4=f"172.27.3.{tail}"))


def test_only_distinct_and_owned_ingress(topology, monkeypatch) -> None:
    _, stream, _, project, run = topology

    def fake(*args):
        assert args[0:3] == ("container", "inspect", "--format")
        assert project + "_ingress" in args[3]
        return run + (" 172.27.3.12" if args[-1].endswith("origin") else " 172.27.3.11")

    monkeypatch.setattr(stream, "_docker", fake)
    assert stream.ingress_address(project) == "172.27.3.11"
    assert stream.ingress_address(project, second=True) == "172.27.3.12"
    with pytest.raises(ValueError, match="project"):
        stream.ingress_address(project + "x")
    for line in (
        "different 172.27.3.11",
        run + " 172.28.3.11",
        run + " 172.27.3.0",
        run + " 172.27.3.255",
        run + " 172.27.3.2",
        run + " 172.27.3.3",
    ):
        monkeypatch.setattr(stream, "_docker", lambda *_, sample=line: sample)
        with pytest.raises(ValueError, match="unowned"):
            stream.ingress_address(project)


def test_bridge_requires_both_internal_networks(topology, monkeypatch) -> None:
    scope, stream, _, project, run = topology

    def lookup(cmd, **kwargs):
        if cmd[2] == "ls":
            return "a\nb\n"
        assert cmd[2] == "inspect" and cmd[-2:] == ["a", "b"]
        return f"{run}\n{run}\n"

    monkeypatch.setattr(scope.subprocess, "check_output", lookup)
    monkeypatch.setattr(stream, "_docker", lambda *_: f"true {run}")
    cmd = stream._command(second=True)
    assert "no-new-privileges" in cmd and "--read-only" in cmd
    assert cmd[cmd.index("--name") + 1] == project + "-g2-origin"
    assert [cmd[i + 1] for i, k in enumerate(cmd) if k == "--network"] == [
        project + "_ingress",
        project + "_default",
    ]
    assert cmd[cmd.index("--pull") + 1] == "never"
    for name in ("_ingress", "_default"):
        monkeypatch.setattr(
            stream,
            "_docker",
            lambda *args, suffix=name: (
                f"false {run}" if args[-1].endswith(suffix) else f"true {run}"
            ),
        )
        with pytest.raises(RuntimeError, match="not isolated"):
            stream._command()
    monkeypatch.setattr(scope.subprocess, "check_output", lambda *args, **kwargs: "mismatch")
    with pytest.raises(ValueError, match="unowned container"):
        stream._command()


def test_truncated_loopback_stream_fails_closed(topology) -> None:
    _, mod, *_ = topology
    pipe = mod.Pipe(io.BytesIO())
    for raw in (b"\x01", mod.HEADER.pack(1, 3, mod.DATA) + b"a"):
        with pytest.raises(EOFError, match="incomplete"):
            pipe.receive(io.BytesIO(raw), remote=True)


def test_loopback_uses_only_fixed_targets_and_forwards_both_directions(topology, monkeypatch):
    _, mod, *_ = topology
    closed = threading.Event()

    class Capture(io.BytesIO):
        def write(self, data):
            n = super().write(data)
            if data == mod.HEADER.pack(2, 0, mod.CLOSE):
                closed.set()
            return n

    output = Capture()
    pipe = mod.Pipe(output)
    forwarded, client = socket.socketpair()

    def dial(addr, timeout):
        assert addr == ("web", 8080) and timeout == 3
        return forwarded

    with client, forwarded:
        client.settimeout(2)
        monkeypatch.setattr(mod.socket, "create_connection", dial)
        call = mod.HEADER.pack(2, 0, mod.OPEN + 1) + mod.HEADER.pack(2, 3, mod.DATA) + b"abc"
        pipe.receive(io.BytesIO(call), remote=True)
        assert client.recv(3) == b"abc"
        client.sendall(b"ok")
        client.shutdown(socket.SHUT_WR)
        assert closed.wait(timeout=3)
        assert output.getvalue() == mod.HEADER.pack(2, 2, mod.DATA) + b"ok" + mod.HEADER.pack(
            2, 0, mod.CLOSE
        )
        assert pipe.connections == {}

    def refuse(addr, timeout):
        raise OSError

    monkeypatch.setattr(mod.socket, "create_connection", refuse)
    pipe.receive(io.BytesIO(mod.HEADER.pack(3, 0, mod.OPEN)), remote=True)
    assert output.getvalue().endswith(mod.HEADER.pack(3, 0, mod.CLOSE))
    pipe.receive(io.BytesIO(mod.HEADER.pack(3, 0, mod.CLOSE)), remote=False)


@pytest.fixture
def tls_link(topology, tmp_path: Path, monkeypatch):
    """保留 TLS 验收主流程，仅替换本地转发、容器和凭据输入。"""
    _, _, env, project, _ = topology
    tls = importlib.import_module("verify_tls_termination_e2e")
    empty = tmp_path / "empty"
    empty.touch()
    config = tmp_path / "trusted.conf"
    monkeypatch.setenv("SMS_TRUSTED_PROXY_CONF", str(config))
    args = ["--project", project, "--web-port", env["WEB_PORT"], "--mock-password-file", str(empty)]
    monkeypatch.setattr(tls.sys, "argv", ["tls", *args])
    monkeypatch.setattr(tls, "_gateway", lambda _: "172.27.3.4")
    commands = Mock()
    commands.check_output.return_value = "direct"
    monkeypatch.setattr(tls, "subprocess", commands)
    monkeypatch.setattr(tls, "_start_proxy", Mock(return_value=(Mock(), 1234)))
    monkeypatch.setattr(tls, "_access_log_tail", lambda _: " ".join(tls.SIMULATED_CLIENTS))
    auth = Mock(return_value=(200, {"set-cookie": "test=; Secure"}, b'{"token":"mock"}'))
    monkeypatch.setattr(tls, "_https_request", auth)
    probe = Mock()
    probe.attach_mock(auth, "auth")
    monkeypatch.setattr(http.client, "HTTPConnection", Mock(return_value=probe))
    return tls, probe, auth, config


def test_tls_loopback_waits_before_login_and_after_restore(tls_link):
    tls, probe, auth, config = tls_link
    ok = SimpleNamespace(status=200)
    probe.getresponse.side_effect = [
        http.client.RemoteDisconnected(),
        ok,
        ConnectionRefusedError(),
        ok,
    ]
    assert tls.main() == 0
    assert probe.request.call_args_list == [call("HEAD", "/")] * 4
    assert all(c.args == ("127.0.0.1", 12802) for c in http.client.HTTPConnection.call_args_list)
    assert probe.close.call_count == 4
    order = [c[0] for c in probe.mock_calls if c[0] in ("request", "auth")]
    assert order == ["request"] * 2 + ["auth"] * 3 + ["request"] * 2
    assert [c.args[2].split("/")[-1] for c in auth.call_args_list] == ["login", "refresh", "logout"]
    proxy, _ = tls._start_proxy.return_value
    proxy.shutdown.assert_called_once()
    proxy.server_close.assert_called_once()
    assert config.read_text() == "direct"


def test_tls_loopback_rejects_http_errors_before_login(tls_link):
    tls, probe, auth, config = tls_link
    probe.getresponse.side_effect = [SimpleNamespace(status=503), SimpleNamespace(status=200)]
    with pytest.raises(RuntimeError, match="503"):
        tls.main()
    auth.assert_not_called()
    assert probe.request.call_count == 2 and config.read_text() == "direct"


def test_tls_loopback_has_bounded_wait(tls_link, monkeypatch):
    tls, probe, auth, config = tls_link
    clock = Mock()
    clock.monotonic.return_value = 0
    monkeypatch.setattr(tls, "time", clock, raising=False)

    def reply():
        if config.read_text() == "direct":
            return SimpleNamespace(status=200)
        clock.monotonic.return_value += 1
        raise http.client.RemoteDisconnected()

    probe.getresponse.side_effect = reply
    with pytest.raises(RuntimeError, match="timeout"):
        tls.main()
    auth.assert_not_called()
    assert probe.request.call_count == 16 and config.read_text() == "direct"


def test_tls_loopback_never_replays_auth(tls_link):
    tls, probe, auth, config = tls_link
    probe.getresponse.return_value.status = 200
    auth.side_effect = http.client.RemoteDisconnected()
    with pytest.raises(http.client.RemoteDisconnected):
        tls.main()
    auth.assert_called_once()
    assert probe.request.call_count == 2 and config.read_text() == "direct"


def test_tls_loopback_restore_failure_fails_gate(tls_link, capsys):
    tls, probe, _, _ = tls_link
    probe.getresponse.side_effect = [SimpleNamespace(status=200), SimpleNamespace(status=403)]
    with pytest.raises(RuntimeError, match="403"):
        tls.main()
    assert "TLS termination E2E passed" not in capsys.readouterr().out


def test_tls_loopback_requires_restore_config_before_modifying_web(tls_link):
    tls, _, auth, config = tls_link
    tls.subprocess.check_output.side_effect = OSError("direct config unavailable")
    with pytest.raises(OSError, match="direct config"):
        tls.main()
    tls.subprocess.run.assert_not_called()
    auth.assert_not_called()
    assert not config.exists()


def test_tls_loopback_only_accepts_one_ingress_address(tls_link, monkeypatch):
    tls, _, auth, config = tls_link
    monkeypatch.setattr(tls, "_gateway", lambda _: "172.27.3.4/32,172.27.3.5")
    with pytest.raises(ValueError):
        tls.main()
    tls.subprocess.run.assert_not_called()
    auth.assert_not_called()
    assert not config.exists()


def test_pacing_parser_requires_a_complete_raw_clock_trace(monkeypatch):
    monkeypatch.syspath_prepend(SCRIPTS)
    clock = importlib.import_module("notify_pacing")
    times = [15 + i * clock.INTERVAL for i in range(20)]
    lines = [clock.PREFIX + str(stamp) for stamp in times]
    assert clock.parse(["worker ready", *lines], 20)["monotonic_ns"] == times
    for bad in ("12.2", "-1", "1" * 21, "", "4 " + lines[-1], "１"):
        with pytest.raises(ValueError, match="invalid event"):
            clock.parse([*lines[:-1], clock.PREFIX + bad], 20)
    for sample in [
        lines[:-1],
        lines + [lines[-1]],
        lines[1:] + lines[:1],
        lines[:-1] + [lines[-2]],
    ]:
        with pytest.raises(ValueError):
            clock.parse(sample, 20)


def test_redis_probe_rejects_foreign_or_networked_instances(monkeypatch, tmp_path: Path) -> None:
    """未确认归属和网络隔离前不能执行任何容器内命令。"""
    import json

    monkeypatch.syspath_prepend(SCRIPTS)
    probe = importlib.import_module("verify_channel_redis")
    state = {
        "Id": "demo-identifier",
        "HostConfig": {"NetworkMode": "bridge"},
        "Config": {"Labels": {"org.sms.redis.probe": "other"}},
    }
    monkeypatch.setattr(probe.sp, "check_output", lambda *_: json.dumps([state]))
    monkeypatch.setattr(probe.sp, "run", lambda *args, **kwargs: pytest.fail("unowned exec"))
    with pytest.raises(RuntimeError, match="network exposed"):
        probe.Probe(tmp_path, "test-run", "control")
    state["HostConfig"]["NetworkMode"] = "none"
    with pytest.raises(RuntimeError, match="wrong owner"):
        probe.Probe(tmp_path, "test-run", "control")


def test_redis_probe_matrix_uses_exact_codes_and_stdin(tmp_path: Path, monkeypatch, capsys) -> None:
    import json
    from subprocess import CompletedProcess

    monkeypatch.syspath_prepend(SCRIPTS)
    probe = importlib.import_module("verify_channel_redis")
    probe.prepare(tmp_path)
    assert all(p.stat().st_mode & 0o777 == 0o400 for p in tmp_path.iterdir())
    with pytest.raises(FileExistsError):
        probe.prepare(tmp_path)
    state = {
        "Id": "owned-id",
        "HostConfig": {"NetworkMode": "none"},
        "Config": {"Labels": {"org.sms.redis.probe": "test-run"}},
    }
    monkeypatch.setattr(probe.sp, "check_output", lambda *_: json.dumps([state]))
    pwd = (tmp_path / "redis_control_channel_ctrl_password").read_bytes()
    reload_key = (tmp_path / "redis_control_reload_key").read_bytes()
    reply = b"OK\nNOPERM denied\n"
    checked = []

    def run(argv, *, input, capture_output, timeout):
        assert argv[:4] == ["docker", "exec", "-i", "owned-id"]
        assert capture_output and timeout == 15
        assert pwd not in " ".join(argv).encode() and reload_key not in " ".join(argv).encode()
        command = argv[-1]
        checked.append(command)
        if command.startswith("redis-cli"):
            assert input.startswith(b"AUTH channel_ctrl " + pwd + b"\n")
            return CompletedProcess(argv, 0, stdout=reply)
        if command.startswith("redis-acl-apply"):
            assert input == reload_key + b"\n"
            return CompletedProcess(argv, 1, stdout=b"")
        assert input == b""
        return CompletedProcess(argv, 0, stdout=b"synthetic")

    monkeypatch.setattr(probe.sp, "run", run)
    control = probe.Probe(tmp_path, "test-run", "control")
    control.fault()
    assert "redis-acl-apply active" in checked
    with pytest.raises(RuntimeError, match="unexpected Redis probe exit"):
        control.apply("active")
    control.matrix("channel_ctrl", {"SET ch_script:v1 x": "NOPERM"})
    reply = b"OK\nNOSCRIPT unavailable\n"
    control.matrix("channel_ctrl", {"EVALSHA fixture 1 ch_rl:probe x": "NOSCRIPT"})
    reply = b"WRONGPASS retired\n"
    assert control.query("channel_ctrl", "PING", denied=True) == []
    for invalid in [
        b"",
        b"NOPERM denied\n",
        b"OK\n",
        b"OK\nNOPERM denied\nextra\n",
        b"OK\nERR contains NOPERM\n",
        b"OK\nNOPERMISSION\n",
    ]:
        reply = invalid
        with pytest.raises(RuntimeError):
            control.matrix("channel_ctrl", {"SET ch_script:v1 x": "NOPERM"})
    reply = b"ERR not WRONGPASS\n"
    with pytest.raises(RuntimeError, match="retired"):
        control.query("channel_ctrl", "PING", denied=True)
    captured = capsys.readouterr()
    assert all(b not in (captured.out + captured.err).encode() for b in [pwd, reload_key])
