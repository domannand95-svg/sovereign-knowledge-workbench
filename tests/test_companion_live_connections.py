"""Workbench #2 on the Companion with real simultaneous connections and its shipped limits."""
import socket
import threading
import time

import pytest

from sovereign_workbench import companion

OK = b"OPTIONS / HTTP/1.0\r\n\r\n"


@pytest.fixture
def running():
    handler = companion.make_handler(companion.CompanionService(companion.CompanionConfig(None, None, "unused")))
    with companion.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        yield server
        server.shutdown()
        worker.join(5)


def ask(server):
    with socket.create_connection(server.server_address, timeout=5) as client:
        client.sendall(OK)
        return client.recv(64)


def test_incomplete_request_does_not_hold_up_others(running):
    with socket.create_connection(running.server_address, timeout=5) as slow:
        slow.sendall(b"OPTIONS / HT")
        started = time.monotonic()
        assert all(ask(running).startswith(b"HTTP/1.0 204") for _ in range(20))
        assert time.monotonic() - started < running.request_timeout / 2


def test_flood_is_bounded_and_every_slot_returns_at_the_deadline(running):
    baseline = threading.active_count()
    limit = running.connection_limit
    assert (limit, running.request_timeout) == (16, 10.0)
    clients = []
    try:
        for _ in range(limit * 3):
            clients.append(socket.create_connection(running.server_address, timeout=15))
        assert all(c.recv(64).startswith(b"HTTP/1.0 503") for c in clients[limit:])
        # Each accepted connection has a handler and a deadline timer; refused ones have neither.
        assert threading.active_count() - baseline == 2 * limit
        # None of the held clients ever finishes; the shipped deadline must free them.
        started = time.monotonic()
        assert all(c.recv(64) == b"" for c in clients[:limit])
        assert time.monotonic() - started < running.request_timeout + 3
        assert ask(running).startswith(b"HTTP/1.0 204")
    finally:
        for client in clients:
            client.close()
