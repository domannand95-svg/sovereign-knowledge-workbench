"""Small deterministic input and lifecycle controls for the two review servers."""
import ctypes
import json
import os
import socket
import threading
import time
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


def ask(server, request):
    with socket.create_connection(server.server_address, timeout=5) as client:
        client.sendall(request)
        response = bytearray()
        while part := client.recv(8192):
            response.extend(part)
    return bytes(response)


def settled(baseline):
    """Workers finish just after the client sees its answer."""
    for _ in range(100):
        now = resource_counts()
        if now[0] <= baseline[0] and now[2] <= baseline[2] + 2:
            return now
        time.sleep(0.05)
    raise AssertionError(f"not released: {baseline} -> {now}")


@pytest.fixture
def running(review):
    server, module = review
    worker = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    worker.start()
    yield server
    server.shutdown()
    worker.join(5)


OK = b"GET / HTTP/1.0\r\n\r\n"


@pytest.mark.parametrize("held", [b"", b"GET / HT", post(100) + b"{"], ids=["silent", "header", "body"])
def test_incomplete_request_does_not_hold_up_others(running, held):
    assert running.server_address[0] == "127.0.0.1"
    with socket.create_connection(running.server_address, timeout=5) as slow:
        slow.sendall(held)
        started = time.monotonic()
        for _ in range(5):
            assert ask(running, OK).startswith(b"HTTP/1.0 200")
        # Reaches the decision code, past the shared lock, while the other body is unfinished.
        assert ask(running, post(3) + b"{} ").startswith(b"HTTP/1.0 400")
        assert time.monotonic() - started < running.request_timeout / 2
        slow.setblocking(False)
        with pytest.raises(BlockingIOError):
            slow.recv(1)  # still held, not answered


def test_connection_flood_is_bounded_and_released(running):
    ask(running, OK)
    time.sleep(0.2)
    baseline = resource_counts()
    limit = running.connection_limit
    clients = []
    try:
        for _ in range(limit * 3):
            clients.append(socket.create_connection(running.server_address, timeout=5))
        refused = [c.recv(64) for c in clients[limit:]]
        assert all(r.startswith(b"HTTP/1.0 503") for r in refused)
        during = resource_counts()
        assert during[0] - baseline[0] == limit
        # The test's own client sockets are counted too. Windows keeps several handles per thread.
        assert during[2] - baseline[2] <= len(clients) + (8 if os.name == "nt" else 3) * limit
    finally:
        for client in clients:
            client.close()
    settled(baseline)
    assert ask(running, OK).startswith(b"HTTP/1.0 200")


def test_silent_connection_ends_at_the_deadline(running, monkeypatch):
    monkeypatch.setattr(running, "request_timeout", 0.5)
    with socket.create_connection(running.server_address, timeout=5) as client:
        started = time.monotonic()
        assert client.recv(1) == b""
        assert time.monotonic() - started < 3


def test_state_is_never_locked_while_sending_or_reading(review, monkeypatch):
    server, _ = review
    seen = []

    class Client(ControlledSocket):
        def recv_into(self, buf, *args):
            seen.append(server.state_lock.locked())
            return super().recv_into(buf, *args)

        def sendall(self, data, *args):
            seen.append(server.state_lock.locked())
            super().sendall(data, *args)

    with Client([(0, post(2)), (0, b"{}")]) as client:
        with monkeypatch.context() as m:
            m.setattr(server, "socket", SimpleNamespace(accept=lambda: (client, ("127.0.0.1", 1))))
            accepted, address = server.get_request()
        server.finish_request(accepted, address)
        assert client.output.startswith(b"HTTP/1.0 400")
    assert len(seen) == 3 and not any(seen)
