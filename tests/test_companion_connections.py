"""Synthetic loopback connections, no tokens or real databases."""
from contextlib import contextmanager
import socket
from threading import Event, Thread

from sovereign_workbench import companion


@contextmanager
def server(monkeypatch):
    entered = Event()
    released = Event()
    handler = companion.make_handler(companion.CompanionService(
        companion.CompanionConfig(None, None, "unused")))
    original = handler.handle
    def signal(self):
        entered.set()
        original(self)
    monkeypatch.setattr(handler, "handle", signal)
    cls = companion.ThreadingHTTPServer
    worker_method = cls.process_request_thread

    def worker_finished(self, *args):
        try:
            worker_method(self, *args)
        finally:
            released.set()

    monkeypatch.setattr(cls, "process_request_thread", worker_finished)
    monkeypatch.setattr(cls, "connection_limit", 1, raising=False)
    monkeypatch.setattr(cls, "request_timeout", 0.5, raising=False)
    with cls(("127.0.0.1", 0), handler) as httpd:
        worker = Thread(target=httpd.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        try:
            yield httpd.server_address, entered, released
        finally:
            httpd.shutdown()
            worker.join(2)


def test_full_refuses_before_starting_handler(monkeypatch):
    with server(monkeypatch) as (address, entered, released):
        with socket.create_connection(address, timeout=2) as first:
            assert entered.wait(1)
            with socket.create_connection(address, timeout=2) as second:
                assert second.recv(128).startswith(b"HTTP/1.0 503")
            assert first.recv(1) == b""


def test_idle_client_times_out_and_releases_slot(monkeypatch):
    with server(monkeypatch) as (address, entered, released):
        with socket.create_connection(address, timeout=2) as client:
            assert entered.wait(1)
            assert client.recv(1) == b""
        assert released.wait(1)
        with socket.create_connection(address, timeout=2) as next_client:
            next_client.sendall(b"OPTIONS / HTTP/1.0\r\n\r\n")
            assert next_client.recv(128).startswith(b"HTTP/1.0 204")


def test_header_deadline_applies_even_to_active_clients(monkeypatch):
    with server(monkeypatch) as (address, entered, released):
        with socket.create_connection(address, timeout=2) as client:
            assert entered.wait(1)
            for _ in range(15):
                if released.wait(0.1):
                    break
                try:
                    client.sendall(b"x")
                except OSError:
                    break
            assert released.wait(0.2)


def _plan_request(length):
    return (f"POST /v1/staging/plans HTTP/1.0\r\n"
            f"X-Companion-Contract: {companion.CONTRACT_VERSION}\r\n"
            f"Authorization: Bearer unused\r\n"
            f"Content-Length: {length}\r\n\r\n").encode()


def test_authenticated_body_deadline_releases_slot(monkeypatch):
    calls = []
    monkeypatch.setattr(companion.CompanionService, "plan",
                        lambda self, body: calls.append(body) or {})
    with server(monkeypatch) as (address, entered, released):
        with socket.create_connection(address, timeout=2) as client:
            client.sendall(_plan_request(64) + b"{}")
            assert entered.wait(1)
            for _ in range(12):
                if released.wait(0.1):
                    break
                try:
                    client.sendall(b" ")
                except OSError:
                    break
            assert released.wait(0.2)
        assert not calls
        with socket.create_connection(address, timeout=2) as client:
            client.sendall(_plan_request(2) + b"{}")
            assert client.recv(128).startswith(b"HTTP/1.0 201")
        assert calls == [{}]


def test_short_body_never_dispatches_valid_json_prefix(monkeypatch):
    calls = []
    monkeypatch.setattr(companion.CompanionService, "plan",
                        lambda self, body: calls.append(body) or {})
    with server(monkeypatch) as (address, entered, released):
        with socket.create_connection(address, timeout=2) as client:
            client.sendall(_plan_request(10) + b"{}")
            client.shutdown(socket.SHUT_WR)
            assert client.recv(128).startswith(b"HTTP/1.0 400")
        assert released.wait(1)
        assert not calls


def test_complete_body_disarms_timer_before_service_work(monkeypatch):
    def slow_plan(self, body):
        Event().wait(0.8)
        return body

    monkeypatch.setattr(companion.CompanionService, "plan", slow_plan)
    with server(monkeypatch) as (address, entered, released):
        with socket.create_connection(address, timeout=2) as client:
            client.sendall(_plan_request(2) + b"{}")
            assert client.recv(128).startswith(b"HTTP/1.0 201")
