"""Small deterministic input and lifecycle controls for the two serial review servers."""
import ctypes
import json
import os
import socket
import threading
from types import SimpleNamespace

import pytest

from sovereign_workbench import exception_review_web, local_review_web


@pytest.fixture(params=[local_review_web, exception_review_web], ids=["local", "exception"])
def review(request, tmp_path):
    db = tmp_path / "unused.db"
    db.touch()
    server, _ = request.param.make_server(db, "Synthetic", "fixture")
    with server:
        yield server, request.param


def post(size):
    return (b"POST /api/decision HTTP/1.0\r\nAuthorization: Bearer fixture\r\n"
            + f"Content-Length: {size}\r\n\r\n".encode())


class ControlledSocket(socket.socket):
    """Real socket file interface with a scripted clock and no network traffic."""

    def __init__(self, chunks):
        super().__init__()
        self.now = 0.0
        self.chunks = iter(chunks)
        self.waits = []
        self.output = bytearray()

    def recv_into(self, buf, *args):
        self.waits.append(self.gettimeout())
        elapsed, data = next(self.chunks, (0, b""))
        self.now += elapsed
        # Include delivery on the exact boundary to exercise the post-read check.
        assert len(data) <= len(buf)
        buf[:len(data)] = data
        return len(data)

    def sendall(self, data, *args):
        self.output.extend(data)


def controlled(review, monkeypatch, chunks):
    server, module = review
    parsed = []
    monkeypatch.setattr(module, "json", SimpleNamespace(
        loads=lambda data: parsed.append(len(data)) or json.loads(data),
        dumps=json.dumps, JSONDecodeError=json.JSONDecodeError))
    with ControlledSocket(chunks) as client:
        server.clock = lambda: client.now
        with monkeypatch.context() as m:
            m.setattr(server, "socket", SimpleNamespace(accept=lambda: (client, ("127.0.0.1", 1))))
            accepted, addr = server.get_request()
        initial = accepted.gettimeout()
        server.finish_request(accepted, addr)
        return initial, client.waits, client.output, parsed


def test_header_deadline(review, monkeypatch):
    initial, waits, out, _ = controlled(review, monkeypatch, [
        (6, b"GET / HTTP/1.0\r\n"), (4, b"\r\n")])
    assert b"200 OK" not in out
    assert initial == 10
    assert waits == [10, 4]


def test_body_shares_header_deadline(review, monkeypatch):
    initial, waits, _, parsed = controlled(review, monkeypatch, [
        (7, post(2)), (2, b"{"), (1, b"}")])
    assert not parsed
    assert initial == 10
    assert waits == [10, 3, 1]


def test_in_budget_body(review, monkeypatch):
    _, waits, _, parsed = controlled(review, monkeypatch, [
        (7, post(2)), (1, b"{"), (1, b"}")])
    assert parsed == [2]
    assert waits == [10, 3, 2]


def test_short_body_rejected_before_json(review, monkeypatch):
    _, _, out, parsed = controlled(review, monkeypatch, [(1, post(3)), (1, b"{}")])
    assert not parsed
    assert b"400 Bad Request" in out


@pytest.mark.parametrize("size", [65536, 65537])
def test_body_ceiling(review, monkeypatch, size):
    chunks = [(1, post(size)), (0, b"{}" + b" " * 4094)] + [(0, b" " * 4096)] * 15
    _, waits, out, parsed = controlled(review, monkeypatch, chunks)
    assert parsed == ([65536] if size == 65536 else [])
    assert b"400 Bad Request" in out  # empty object has no decision fields
    if size > 65536:
        assert len(waits) == 1


def resource_counts():
    if os.name == "nt":
        kernel = ctypes.windll.kernel32
        n = ctypes.c_ulong()
        assert kernel.GetProcessHandleCount(ctypes.c_void_p(-1), ctypes.byref(n))
        return threading.active_count(), "process handles", n.value
    return threading.active_count(), "process fds", len(os.listdir("/proc/self/fd"))


def test_serial_lifecycle(review, monkeypatch):
    server, module = review
    assert server.server_address[0] == "127.0.0.1"
    server.timeout = 2
    active = []
    accepted = []
    original = server.finish_request

    def handle(sock, addr):
        accepted.append((sock, sock.gettimeout()))
        active.append(threading.get_ident())
        try:
            assert active == [owner]
            original(sock, addr)
        finally:
            active.pop()

    owner = threading.get_ident()
    monkeypatch.setattr(server, "finish_request", handle)

    def exchange(request, status):
        with socket.create_connection(server.server_address, timeout=2) as client:
            client.sendall(request)
            client.shutdown(socket.SHUT_WR)
            server.handle_request()
            response = bytearray()
            while part := client.recv(8192):
                response.extend(part)
            assert response.startswith(b"HTTP/1.0 " + status)
        assert not active and accepted[-1][0].fileno() == -1

    ok = b"GET / HTTP/1.0\r\n\r\n"
    exchange(ok, b"200")
    baseline = resource_counts()
    for request, status in [(post(3) + b"{}", b"400"), (ok, b"200")]:
        exchange(request, status)
        after = resource_counts()
        print(module.__name__, status, "baseline", baseline, "after", after,
              "active", len(active), "closed fd", accepted[-1][0].fileno())
        assert after == baseline
    assert [timeout for _, timeout in accepted] == [10, 10, 10]
