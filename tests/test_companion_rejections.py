"""Exercise the real companion request gates without opening a socket."""
from types import SimpleNamespace

import pytest

from sovereign_workbench import companion


@pytest.fixture
def endpoint(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(companion, "time", SimpleNamespace(monotonic=lambda: clock.now))
    config = companion.CompanionConfig(
        tmp_path / "jobs.db", tmp_path / "staging.db", "synthetic",
        rate_limit_per_minute=3, token_ttl_seconds=600,
    )
    service = companion.CompanionService(config, started_at=clock.now)
    handler = companion.make_handler(service)

    def request(token="synthetic", contract=companion.CONTRACT_VERSION, origin=None):
        replies = []
        req = object.__new__(handler)
        req.command = "GET"
        req.headers = {"X-Companion-Contract": contract}
        if token is not None:
            req.headers["Authorization"] = f"Bearer {token}"
        if origin:
            req.headers["Origin"] = origin
        req._send = lambda status, body: replies.append((int(status), body))
        req._finish_input = lambda: None
        req._dispatch = lambda: (200, {"ok": True})
        req._handle()
        reply, = replies
        return reply

    return clock, handler, request


def test_full_rejection_window_preserves_valid_quota(endpoint):
    clock, handler, request = endpoint
    for i in range(100):
        clock.now = 1000.0 + i / 4
        assert request(f"invalid-{i}") == (401, {"error": "Valid companion token required"})
    assert list(handler._auth_failures) == [1000.0, 1000.25, 1000.5]
    assert [request()[0] for _ in range(3)] == [200, 200, 200]
    assert request() == (429, {"error": "Companion request limit exceeded"})
    assert request(None) == (401, {"error": "Valid companion token required"})
    assert len(handler._auth_failures) == 3


def test_rejection_slots_expire_individually_without_extending_the_window(endpoint):
    clock, handler, request = endpoint
    for offset in (0, 1, 2, 59.75, 60):
        clock.now = 1000.0 + offset
        assert request(None)[0] == 401
    assert list(handler._auth_failures) == [1001, 1002, 1060]
    clock.now = 1120
    assert request("wrong")[0] == 401
    assert list(handler._auth_failures) == [1120]


def test_rejections_cannot_reset_existing_valid_usage(endpoint):
    clock, handler, request = endpoint
    assert request()[0] == 200
    clock.now += 10
    for _ in range(10):
        assert request("wrong")[0] == 401
    assert [request()[0] for _ in range(3)] == [200, 200, 429]
    clock.now += 50
    assert request()[0] == 200
    assert request()[0] == 429
    assert list(handler._auth_failures) == [1010] * 3


def test_only_authentication_rejections_enter_failure_window(endpoint):
    clock, handler, request = endpoint
    assert request(origin="https://example.invalid")[0] == 403
    assert request(contract="other")[0] == 412
    assert request()[0] == 200
    assert not handler._auth_failures
    clock.now += 600
    for _ in range(5):
        assert request() == (401, {"error": "Companion token expired; restart required"})
    assert list(handler._auth_failures) == [1600] * 3
