"""Appendix A: count non-blank allocation inputs, including valid repeats."""
import hashlib
import json
import re
import shutil
import sqlite3
from contextlib import closing, nullcontext

import pytest

from sovereign_workbench.review_batches import connect
from test_dataset_allocation_file_size import COMMAND, invoke, reviewed, snapshot


def write_input(path, allocations, count):
    # Distinct records at both accepted boundaries detect an early stop. Record
    # 10,001 is a repeat that would add nothing to the database.
    items = allocations[:3]
    encoded = []
    for item in items:
        assert len(item) == 9 and all(isinstance(v, str) for v in item.values())
        payload = {k: v for k, v in item.items() if k != "allocation_sha256"}
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        assert hashlib.sha256(canonical.encode()).hexdigest() == item["allocation_sha256"]
        encoded.append(json.dumps(item, separators=(",", ":")).encode())
    first, second, third = encoded
    assert len({item["source_id"] for item in items}) == 3

    with path.open("wb") as stream:
        stream.write(b"\r\n" + (first + b"\n") * 5000)
        stream.write(b" \t\r" + (first + b"\r\n") * 4998)
        stream.write("\u3000\n".encode() + second + b"\n")
        if count >= 10_000:
            stream.write(third + b"\r\n")
        if count == 10_001:
            stream.write(b"\n\t \r\n" + first + b"\r")
        stream.write(b" \n\n")

    # Independently enumerate the on-disk bytes. Keep physical line numbers
    # through empty lines and Unicode whitespace skipped by str.strip().
    raw = path.read_bytes()
    physical = raw.splitlines(keepends=True)
    records = [(i, line.rstrip(b"\r\n")) for i, line in enumerate(physical, 1)
               if line.decode("utf-8").strip()]
    assert len(raw) < 6 * 1024 * 1024 and max(map(len, physical)) < 1024
    assert len(records) == count < len(physical)
    assert [line for _, line in records] == [first] * 9998 + [second, third, first][:count - 9998]
    assert [json.loads(line) for line in encoded] == items
    assert any(line in (b"\n", b"\r\n", b"\r") for line in physical)
    assert any(line.startswith(b" \t") for line in physical)
    offending = records[10_000][0] if count > 10_000 else None
    if offending is not None:
        assert offending == 10_006 < len(physical)
    print(f"bytes={len(raw)} nonblank={len(records)} physical={len(physical)} "
          f"distinct={len(set(line for _, line in records))} offending={offending}")
    return offending


@pytest.mark.parametrize("count", [9999, 10_000])
def test_accept_repeated_allocations(reviewed, tmp_path, count):
    seed, allocations = reviewed
    path = tmp_path / "input.jsonl"
    write_input(path, allocations, count)
    db = tmp_path / "state.db"
    shutil.copyfile(seed, db)
    result, events = invoke(tmp_path, db, path)
    assert result.returncode == 0, result.stderr
    assert set(events) == {"JSON parse", "sqlite3.connect"}
    expected = allocations[:count - 9997]
    assert json.loads(result.stdout)["imported"] == len(expected)
    with closing(sqlite3.connect(db)) as con:
        rows = con.execute("SELECT allocation_sha256 FROM archive_dataset_allocations").fetchall()
    assert sorted(rows) == sorted((item["allocation_sha256"],) for item in expected)


@pytest.mark.parametrize("existing", [False, True], ids=["absent", "existing"])
def test_refuse_nonblank_overflow_before_parse_or_open(reviewed, tmp_path, existing):
    seed, allocations = reviewed
    path = tmp_path / "input.jsonl"
    offending = write_input(path, allocations, 10_001)
    state = tmp_path / "state"
    state.mkdir()
    db = state / "state.db"
    if existing:
        shutil.copyfile(seed, db)
    with closing(connect(db)) if existing else nullcontext():
        before = snapshot(state)
        if existing:
            assert {"state.db", "state.db-wal", "state.db-shm"} <= before.keys()
        else:
            assert not before
        result, events = invoke(tmp_path, db, path)
        after = snapshot(state)

    changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    print(f"before={sorted(before)} after={sorted(after)} changed={changed}")
    error = result.stderr
    contents = {v for item in allocations[:3] for v in item.values()}
    contents.update(json.dumps(key) for key in allocations[0])
    contents.update(("private-", "\u3000", " \t"))
    checks = {
        "no JSON parsing": "JSON parse" not in events,
        "no SQLite open": "sqlite3.connect" not in events,
        "unchanged state directory": before == after,
        "exit 3": result.returncode == 3,
        "empty stdout": not result.stdout,
        "one stderr line": len(error.splitlines()) == 1,
        "failure prefix": error.startswith("workbench failed closed:"),
        "command": COMMAND in error,
        "line count limit": re.search(r"\b10[,_ ]?000\b", error) and
                            re.search(r"\b(?:lines|line[- ](?:count|limit))\b", error, re.I),
        "physical line": re.search(rf"\bline\s*[:#]?\s*{offending // 1000}[,_ ]?{offending % 1000:03d}\b",
                                   error, re.I),
        "no traceback": "Traceback" not in error + result.stdout,
        "no input contents": not any(token in error for token in contents),
    }
    failed = [name for name, passed in checks.items() if not passed]
    assert not failed, ", ".join(failed)
