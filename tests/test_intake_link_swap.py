"""Workbench #6: a checked file replaced by a real link to a file outside the archive."""
import hashlib
import os
import sqlite3
from pathlib import Path

import pytest

from sovereign_workbench import family_review, guarded_io
from sovereign_workbench.intake import scan_files
from sovereign_workbench.review_batches import connect

SECRET = b"OUTSIDE-SECRET" * 4


@pytest.fixture
def files(tmp_path):
    root = tmp_path / "archive"
    root.mkdir()
    inside, outside = root / "note.md", tmp_path / "outside.md"
    inside.write_bytes(b"INSIDE-CONTENT" * 4)  # same length, so size alone cannot tell them apart
    outside.write_bytes(SECRET)
    probe = tmp_path / "probe"
    try:
        probe.symlink_to(outside)
    except OSError:
        pytest.skip("creating symlinks unavailable")
    probe.unlink()
    return root, inside, outside


@pytest.fixture
def swap(files, monkeypatch):
    """Swap at a chosen point inside the guarded read, and record every byte it returns."""
    root, inside, outside = files
    state = {"when": None, "done": False, "read": bytearray()}

    def replace():
        if not state["done"]:
            state["done"] = True
            inside.unlink()
            inside.symlink_to(outside)

    real_stat, real_open, real_fdopen = os.stat, os.open, os.fdopen

    def is_target(path):
        return not isinstance(path, int) and Path(path).name == inside.name

    class FakeOs:
        def __getattr__(self, name):
            return getattr(os, name)

        def stat(self, path, *args, **kwargs):
            if is_target(path) and state["when"] == "before check":
                replace()
            return real_stat(path, *args, **kwargs)

        def open(self, path, flags, *args, **kwargs):
            if is_target(path) and state["when"] == "after check":
                replace()
            return real_open(path, flags, *args, **kwargs)

        def fdopen(self, *args, **kwargs):
            stream = real_fdopen(*args, **kwargs)
            if stream.mode != "rb":
                return stream
            real_read = stream.read

            class Recorder:
                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    stream.close()

                def fileno(self):
                    return stream.fileno()

                def read(self, *size):
                    data = real_read(*size)
                    state["read"] += data
                    if state["when"] == "after read":
                        stream.close()
                        replace()
                    return data

            return Recorder()

    monkeypatch.setattr(guarded_io, "os", FakeOs())
    return state


@pytest.mark.parametrize("when", ["before check", "after check"])
def test_intake_never_reads_the_outside_file(files, swap, when):
    swap["when"] = when
    with pytest.raises(OSError):
        scan_files(files[0])
    assert swap["done"] and files[1].is_symlink()
    assert not swap["read"]


def test_intake_swap_after_the_read_keeps_the_original_bytes(files, swap):
    original = files[1].read_bytes()
    swap["when"] = "after read"
    record, = scan_files(files[0])
    assert swap["done"] and files[1].read_bytes() == SECRET
    assert (record.sha256, record.extracted_text) == (hashlib.sha256(original).hexdigest(), original.decode())
    assert bytes(swap["read"]) == original


@pytest.mark.parametrize("when", ["before check", "after check"])
def test_family_review_never_reads_or_stores_the_outside_file(files, swap, when, tmp_path):
    root, inside, _ = files
    state_db = tmp_path / "state" / "review.sqlite3"
    database = connect(state_db)
    try:
        # Even with the outside file's own hash recorded, nothing outside may be read.
        columns = [row[1:4] for row in database.execute("PRAGMA table_info(review_sources)")]
        known = {"source_id": "s1", "root": str(root), "relative_path": inside.name,
                 "source_sha256": hashlib.sha256(SECRET).hexdigest(), "extraction_status": "extracted",
                 "state": "pending"}
        names = [name for name, _, _ in columns]
        values = [known.get(name, 0 if kind == "INTEGER" else "x") for name, kind, _ in columns]
        database.execute("PRAGMA foreign_keys=OFF")
        database.execute(f"INSERT INTO review_sources ({','.join(names)}) VALUES ({','.join('?' * len(names))})", values)
        database.commit()
        swap["when"] = when
        with pytest.raises(OSError):
            family_review.build_family_proposals(database)
        assert swap["done"] and not swap["read"]
        dump = "\n".join(str(row) for (name,) in database.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            for row in database.execute(f'SELECT * FROM "{name}"'))
        assert "OUTSIDE-SECRET" not in dump
    finally:
        database.close()


def test_link_present_from_the_start_is_not_listed_or_read(files, swap):
    root, inside, outside = files
    inside.unlink()
    inside.symlink_to(outside)
    assert scan_files(root) == []
    with pytest.raises(OSError):
        family_review._verified_text(str(root), inside.name, hashlib.sha256(SECRET).hexdigest())
    assert not swap["read"]
