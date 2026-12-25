"""邮件单一收件人与 TLS 协议。全程仅使用内存和本机 socketpair。"""

from __future__ import annotations

import socket
import ssl
import sys
from dataclasses import replace
from pathlib import Path
from threading import Thread
from time import monotonic
from uuid import uuid4

import pytest

from app.channels import mail, smtp
from app.channels import mail_supervisor as parent
from app.channels.invocation import Material, PolicyError, Unconfirmed
from app.channels.transport import MailSocket, mail_tls_context
from tests.support.notify_transport import no_sockets as no_sockets
from tests.support.notify_transport import permit
from tests.test_callback_delivery import _write_test_certificate_chain

RELAY = smtp.Relay("relay.invalid", "notify@relay.invalid", "mock", "mock")
TO = "oncall@recipient.invalid"


def test_idna_and_exact_recipient():
    assert (
        mail.address("duty@例子.测试", frozenset({"xn--fsqu00a.xn--0zwm56d"}))
        == "duty@xn--fsqu00a.xn--0zwm56d"
    )
    assert mail.address("a+ops@ORG.INVALID", frozenset({"org.invalid"})) == "a+ops@org.invalid"
    for addr in (
        "Name <" + TO + ">",
        TO + ",x@a.invalid",
        TO + ";copy",
        TO + "\n",
        "a..b@a.invalid",
        "a@sub.org.invalid",
        "a@org.invalid.",
        "a@org。invalid",
        "a@127.0.0.1",
        "a@[::1]",
        "a@org.invalid\r\nBcc:a",
        "a@org.invalid\0",
        "a@org.invalid\u202e",
    ):
        with pytest.raises(PolicyError):
            mail.address(addr, frozenset({"org.invalid"}))
    with pytest.raises(PolicyError):
        mail.address(TO, frozenset())


def test_bounded_mime_and_extra_headers():
    raw = mail.mime(TO, RELAY.sender, "消息" * 200)
    assert b"To: oncall@recipient.invalid\r\n" in raw and raw.count(b"\r\nTo: ") == 1
    for header in ("Cc", "Bcc", "Resent-Cc", "Resent-To", "Resent-From", "To", "From", "Sender"):
        with pytest.raises(PolicyError):
            mail.validate(f"{header}: {TO}\r\n".encode() + raw, TO, RELAY.sender)
    with pytest.raises(PolicyError):
        mail.validate(raw, "other@recipient.invalid", RELAY.sender)
    for bad in ("\r", "a\nb", "a\tb", "\x1f", "字" * 80000):
        with pytest.raises(PolicyError):
            mail.mime(TO, RELAY.sender, bad)


class Script(smtp.Synthetic):
    def __init__(self, drop: bool = False) -> None:
        super().__init__()
        self.sent: list[bytes] = []
        self.drop = drop

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def recv(self, n: int) -> bytes:
        if self.drop and len(self.sent) == 6:
            return b""
        return super().recv(n)


@pytest.mark.parametrize("drop", [True, False])
def test_one_recipient_no_retry_after_data(drop):
    stream = Script(drop)

    def invoke():
        smtp.transaction(stream, MailSocket(monotonic() + 5), RELAY, TO, "单个地址")

    if drop:
        with pytest.raises(Unconfirmed):
            invoke()
    else:
        invoke()
    assert [s for s in stream.sent if s.startswith(b"RCPT")] == [f"RCPT TO:<{TO}>\r\n".encode()]
    assert stream.sent[4] == b"DATA\r\n" and len(stream.sent) == 6
    assert stream.sent[-1].endswith(b"\r\n.\r\n")
    assert b"To: " + TO.encode() + b"\r\n" in stream.sent[-1]


def test_reply_size_and_codes():
    for n in (4096, 4097):
        stream = smtp.Synthetic()
        stream._replies = iter([b"250 " + b"a" * (n - 6)])
        if n == 4096:
            assert len(smtp._reply(stream, MailSocket(monotonic() + 2), 250)) == 1
        else:
            with pytest.raises(Unconfirmed):
                smtp._reply(stream, MailSocket(monotonic() + 2), 250)
    for raw in (b"250 yes\r\n250 more", b"520 fail", b"250 \x00", b"250 ok\n", b"251 next"):
        stream = smtp.Synthetic()
        stream._replies = iter([raw])
        with pytest.raises(Unconfirmed):
            smtp._reply(stream, MailSocket(monotonic() + 2), 250)


@pytest.mark.parametrize(
    ("initial", "expected"),
    [
        (ssl.TLSVersion.MINIMUM_SUPPORTED, ssl.TLSVersion.TLSv1_2),
        (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_2),
        (ssl.TLSVersion.TLSv1_3, ssl.TLSVersion.TLSv1_3),
    ],
)
def test_mail_tls_floor_keeps_stricter_defaults(monkeypatch, initial, expected):
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.minimum_version = initial
    monkeypatch.setattr(ssl, "create_default_context", lambda: client)
    context = mail_tls_context()
    assert context.minimum_version == expected
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED


def test_mail_tls_refuses_conflicting_limits(monkeypatch):
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.minimum_version = ssl.TLSVersion.TLSv1_3
    client.maximum_version = ssl.TLSVersion.TLSv1_2
    monkeypatch.setattr(ssl, "create_default_context", lambda: client)
    with pytest.raises(PolicyError):
        mail_tls_context()


@pytest.mark.parametrize("mode", ["ok", "floor", "name", "ca", "insecure", "legacy", "drop"])
def test_tls_socketpair_no_plaintext_fallback(tmp_path: Path, mode: str):
    ca, cert, key, *_ = _write_test_certificate_chain(tmp_path)
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert, key)
    client = mail_tls_context()
    if mode == "floor":
        server.maximum_version = client.minimum_version
    if mode != "ca":
        client.load_verify_locations(cafile=str(ca))
    if mode == "insecure":
        client.check_hostname = False
    if mode == "legacy":
        client.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
    hostname = "other.invalid" if mode == "name" else "callback.internal"
    left, right = socket.socketpair()
    observed = []
    errors = []
    handshake_expected = mode in ("ok", "floor", "drop")

    def serve():
        try:
            with right, server.wrap_socket(right, server_side=True) as sock:
                sock.settimeout(3)
                observed.append("handshake")
                sock.sendall(b"220 ready\r\n")
                with sock.makefile("rb") as src:
                    for start, result in (
                        (b"EHLO ", b"250-local\r\n250 AUTH PLAIN"),
                        (b"AUTH PLAIN ", b"235 ok"),
                        (b"MAIL FROM:", b"250 ok"),
                        (f"RCPT TO:<{TO}>".encode(), b"250 ok"),
                        (b"DATA", b"354 go"),
                    ):
                        assert src.readline().startswith(start)
                        observed.append(start.split()[0].decode())
                        sock.sendall(result + b"\r\n")
                    while True:
                        line = src.readline()
                        assert line
                        if line == b".\r\n":
                            break
                    observed.append("end")
                    if mode != "drop":
                        sock.sendall(b"250 accepted\r\n")
        except OSError:
            if handshake_expected:
                errors.append("server failure")
        except AssertionError:
            errors.append("protocol")

    clock = MailSocket(monotonic() + 4)
    thread = Thread(target=serve, daemon=True)
    thread.start()
    try:
        if handshake_expected:
            tls = clock.secure(left, client, hostname)
            if mode == "floor":
                assert (
                    tls.version()
                    == {
                        ssl.TLSVersion.TLSv1_2: "TLSv1.2",
                        ssl.TLSVersion.TLSv1_3: "TLSv1.3",
                    }[client.minimum_version]
                )
            if mode == "drop":
                with pytest.raises((Unconfirmed, OSError)):
                    smtp.transaction(tls, clock, RELAY, TO, "单个地址")
            else:
                smtp.transaction(tls, clock, RELAY, TO, "单个地址")
        else:
            with pytest.raises((PolicyError, ssl.SSLCertVerificationError)):
                clock.secure(left, client, hostname)
    finally:
        clock.close()
        thread.join(5)
    assert not thread.is_alive() and not errors
    assert observed == (
        ["handshake", "EHLO", "AUTH", "MAIL", "RCPT", "DATA", "end"] if handshake_expected else []
    )


def test_bound_process_rejects_stale_kill_and_reuse(monkeypatch):
    job = parent.Supervisor()
    code = """from app.channels import mail_child,smtp
def fixed(mock):
    assert mock is True
    return smtp.Relay("relay.invalid","notify@relay.invalid","fixture","mock")
smtp.Relay.load=fixed
mail_child.main()
"""
    monkeypatch.setattr(parent, "_ARGV", (sys.executable, "-B", "-c", code))
    try:
        token = permit(channel="email", bucket=mail.BUCKET)
        draft = Material(TO, "授权的内容")
        assert job.issue(token, draft, True).outcome == "accepted_by_provider"
        with pytest.raises(PolicyError):
            job.issue(token, draft, True)
        assert job.peer
        ident = job.peer.identity
        for fake in (
            replace(ident, pid=ident.pid + 1),
            replace(ident, nonce="stale"),
            replace(ident, started="wrong"),
            replace(ident, attempt=uuid4()),
        ):
            with pytest.raises(RuntimeError):
                job._terminate(fake)
            assert job._alive(ident)
        assert (
            job.issue(permit(channel="email", bucket=mail.BUCKET), draft, True).outcome
            == "accepted_by_provider"
        )
        assert job.peer.identity == ident
    finally:
        job.close()
    assert job.peer is None


@pytest.mark.parametrize("reaped", [False, True])
def test_failed_start_id_owns_slot_until_reaped(monkeypatch, reaped: bool) -> None:
    """进程对象创建成功，读取启动标识失败。禁止误杀、发帧或提前替换。"""
    import subprocess

    pending = []

    class Unidentified:
        def __init__(self, *args, **kwargs) -> None:
            self.pid = 2**30 + len(pending)
            self.finished = reaped
            pending.append(self)

        def poll(self) -> int | None:
            return 1 if self.finished else None

        def wait(self, *, timeout: float) -> int:
            if not self.finished:
                raise subprocess.TimeoutExpired("fixture", timeout)
            return 1

        def kill(self) -> None:
            pytest.fail("unverified identity")

    def missing(pid):
        raise FileNotFoundError()

    def forbidden(*args, **kwargs):
        pytest.fail("unverified process used")

    monkeypatch.setattr(parent.subprocess, "Popen", Unidentified)
    monkeypatch.setattr(parent, "start_id", missing)
    monkeypatch.setattr(parent, "write", forbidden)
    monkeypatch.setattr(parent.os, "pidfd_open", forbidden, raising=False)
    job = parent.Supervisor()
    try:
        for _ in range(2):
            token = permit(channel="email", bucket=mail.BUCKET)
            assert job.issue(token, Material(TO, "合成内容"), True) is parent.UNKNOWN
        assert len(pending) == (2 if reaped else 1)
        if reaped:
            assert job.peer is None
        else:
            assert job.peer is not None and job.peer.process is pending[0]
            assert not job.peer.identity.nonce
            with pytest.raises(RuntimeError, match="identity mismatch"):
                job._terminate(job.peer.identity)
            assert job.peer is not None
    finally:
        for process in pending:
            process.finished = True
        job.close()
    assert job.peer is None


def test_linux_start_id_validates_kernel_record(monkeypatch) -> None:
    from types import SimpleNamespace

    from app.channels import mail_pipe

    monkeypatch.setattr(mail_pipe, "sys", SimpleNamespace(platform="linux"))
    raw = "142 (name) with spaces) S " + "0 " * 18 + "394 0 0"
    monkeypatch.setattr(mail_pipe, "Path", lambda _: SimpleNamespace(read_text=lambda **_: raw))
    assert mail_pipe.start_id(142) == "394"
    for broken in (raw.replace("394", "x"), raw.replace("142", "143"), "142 (name) S", "142 ("):
        entry = SimpleNamespace(read_text=lambda payload=broken, **_: payload)
        monkeypatch.setattr(mail_pipe, "Path", lambda _, value=entry: value)
        with pytest.raises(ValueError, match="unverified"):
            mail_pipe.start_id(142)
