import hashlib
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from sovereign_workbench import companion, staging


def setup_service(tmp_path):
    file = tmp_path / "sample"
    file.write_bytes(b"data")
    service = companion.CompanionService(companion.CompanionConfig(
        tmp_path / "jobs", tmp_path / "state", "test", staging_pairs=((file, tmp_path),)))
    return service, dict(source_path=str(file), staging_root=str(tmp_path))


def test_busy_preview_refuses_before_second_read(tmp_path, monkeypatch):
    service, body = setup_service(tmp_path)
    entered, release = Event(), Event()
    original = companion.build_plan
    calls = []

    def hold(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(companion, "build_plan", hold)
    with ThreadPoolExecutor(1) as workers:
        first = workers.submit(service.plan, body)
        try:
            assert entered.wait(5)
            with pytest.raises(companion.CompanionError) as error:
                service.plan(body)
            assert error.value.status == 429
            assert len(calls) == 1
        finally:
            release.set()
        assert first.result()["source_size"] == 4


def test_failed_preview_releases_capacity_and_client_cannot_raise_limit(tmp_path):
    service, body = setup_service(tmp_path)
    with pytest.raises((ValueError, companion.CompanionError)):
        service.plan(dict(body, max_bytes=101 * 1024**2))
    with pytest.raises(OSError):
        service.plan(dict(body, max_bytes=3))
    assert service.plan(body)["source_size"] == 4


def test_preview_hash_has_bounded_memory(tmp_path):
    file = tmp_path / "sample"
    data = b"x" * (4 * 1024**2 + 1)
    file.write_bytes(data)
    tracemalloc.start()
    try:
        plan = staging.build_plan(file, tmp_path)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert plan["source_sha256"] == hashlib.sha256(data).hexdigest()
    assert plan["source_size"] == len(data)
    assert peak < 1024**2
