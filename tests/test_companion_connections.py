"""Synthetic loopback connections, no tokens or real databases."""
from contextlib import contextmanager
import socket
from threading import Event, Thread

from sovereign_workbench import companion


@contextmanager
def server(monkeypatch):
    entered = Event()
    handler = companion.make_handler(companion.CompanionService(
        companion.CompanionConfig(None, None, "unused")))
    original = handler.handle
    def signal(self):
        entered.set()
        original(self)
    monkeypatch.setattr(handler, "handle", signal)
    cls = companion.ThreadingHTTPServer
    monkeypatch.setattr(cls, "connection_limit", 1, raising=False)
    monkeypatch.setattr(cls, "request_timeout", 0.5, raising=False)
    with cls(("127.0.0.1", 0), handler) as httpd:
        worker = Thread(target=httpd.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        try:
            yield httpd.server_address, entered
        finally:
            httpd.shutdown()
            worker.join(2)


def test_full_refuses_before_starting_handler(monkeypatch):
    with server(monkeypatch) as (address, entered):
        with socket.create_connection(address, timeout=2) as first:
            assert entered.wait(1)
            with socket.create_connection(address, timeout=2) as second:
                assert second.recv(128).startswith(b"HTTP/1.0 503")
            assert first.recv(1) == b""


def test_idle_client_times_out_and_releases_slot(monkeypatch):
    with server(monkeypatch) as (address, entered):
        with socket.create_connection(address, timeout=2) as client:
            assert entered.wait(1)
            assert client.recv(1) == b""
        with socket.create_connection(address, timeout=2) as next_client:
            next_client.sendall(b"OPTIONS / HTTP/1.0\r\n\r\n")
            assert next_client.recv(128).startswith(b"HTTP/1.0 204")
