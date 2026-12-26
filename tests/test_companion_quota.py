"""Authenticated request ceiling for the shared companion token.

Synthetic loopback requests only. Every client holds the same bearer token,
so a loopback source address is chosen by the caller and is not an
independent client identity.
"""
import http.client
import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from threading import Thread

import pytest

from sovereign_workbench import companion
from sovereign_workbench.companion import (CONTRACT_VERSION, CompanionConfig, CompanionService,
                                           make_handler)


@contextmanager
def running(tmp_path, limit, monkeypatch):
    monkeypatch.setattr(CompanionService, "health", lambda self: {"status": "ok"})
    config = CompanionConfig(tmp_path / "jobs.db", tmp_path / "staging.db", "test-token",
                             rate_limit_per_minute=limit)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(CompanionService(config)))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def get(port, *, source="127.0.0.1", token="test-token", contract=CONTRACT_VERSION):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5,
                                            source_address=(source, 0))
    try:
        connection.request("GET", "/v1/health", headers={
            "Authorization": f"Bearer {token}", "X-Companion-Contract": contract})
        return connection.getresponse().status
    finally:
        connection.close()


def other_sources(count):
    sources = [f"127.0.0.{index}" for index in range(2, 2 + count)]
    with socket.create_server(("127.0.0.1", 0)) as listener:
        for source in sources:
            try:
                socket.create_connection(listener.getsockname(), timeout=5, source_address=(source, 0)).close()
            except OSError:
                pytest.skip("additional loopback source addresses unavailable")
    return sources


def test_other_loopback_sources_share_one_authenticated_ceiling(tmp_path, monkeypatch):
    sources = other_sources(3)
    with running(tmp_path, 3, monkeypatch) as port:
        assert [get(port) for _ in range(3)] == [200, 200, 200]
        assert [get(port, source=source) for source in sources] == [429, 429, 429]


def test_unauthenticated_requests_never_use_the_ceiling(tmp_path, monkeypatch):
    sources = other_sources(2)
    with running(tmp_path, 2, monkeypatch) as port:
        refused = [get(port, source=source, token="wrong") for source in ["127.0.0.1", *sources]]
        assert refused == [401, 401, 401]
        assert get(port, contract="other") == 412
        assert [get(port), get(port), get(port)] == [200, 200, 429]


def test_exhausted_ceiling_leaves_authorization_decisions_unchanged(tmp_path, monkeypatch):
    with running(tmp_path, 1, monkeypatch) as port:
        assert get(port) == 200
        assert get(port) == 429
        assert get(port, token="wrong") == 401
        assert get(port, contract="other") == 412


def test_legitimate_concurrency_up_to_the_ceiling(tmp_path, monkeypatch):
    with running(tmp_path, 8, monkeypatch) as port:
        with ThreadPoolExecutor(8) as pool:
            statuses = list(pool.map(lambda _: get(port), range(8)))
        assert statuses == [200] * 8
        assert get(port) == 429


def test_ceiling_recovers_after_the_window(tmp_path, monkeypatch):
    now = [1000.0]
    real = companion.time.monotonic
    with running(tmp_path, 2, monkeypatch) as port:
        offset = real() - now[0]
        monkeypatch.setattr(companion.time, "monotonic", lambda: now[0] + offset)
        try:
            assert [get(port), get(port), get(port)] == [200, 200, 429]
            now[0] += 59.0
            assert get(port) == 429
            now[0] += 1.0
            assert [get(port), get(port), get(port)] == [200, 200, 429]
        finally:
            monkeypatch.setattr(companion.time, "monotonic", real)
