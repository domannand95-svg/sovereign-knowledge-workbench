"""Appendix A A1/A2: physical allocation lines, including their actual terminator."""
import hashlib
import json
import re
import shutil
import sqlite3
from contextlib import closing, nullcontext

import pytest

from sovereign_workbench.review_batches import connect
from test_dataset_allocation_file_size import COMMAND, invoke, reviewed, snapshot


pytestmark = [
    pytest.mark.parametrize("ending", [b"\n", b"\r\n", b"\r", b""],
                            ids=["LF", "CRLF", "CR", "unterminated"]),
    pytest.mark.parametrize("blank", [False, True], ids=["allocation", "blank"]),
]


def encode(item):
    return json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def make_input(path, allocations, size, ending, blank):
    # Include a valid record before the long line. Count blank physical lines too.
    first, target, last = (dict(row) for row in allocations[:3])
    first["reason"] = "private-first-\u00e9"
    target["reason"] = "private-target-\u96ea\U0001f331"
    for item in (first, target):
        del item["allocation_sha256"]
        item["allocation_sha256"] = hashlib.sha256(encode(item)).hexdigest()

    prefix = [encode(first) + b"\r\n", b" \n"]
    if blank:
        prefix.append(b"\t\r")
    number = len(prefix) + 1
    # U+3000 is whitespace under the existing str.strip() blank-line rule.
    body = "\u3000".encode("utf-8") if blank else encode(target)
    line = body.ljust(size - len(ending), b" ") + ending
    suffix = [encode(last) + b"\n"] if ending else []
    path.write_bytes(b"".join(prefix + [line] + suffix))

    # Read back bytes without text-mode translation. bytes.splitlines keeps CRLF
    # together and does not invent a terminator for a final unterminated line.
    raw = path.read_bytes()
    physical = raw.splitlines(keepends=True)
    assert len(raw) < 70_000 and physical == prefix + [line] + suffix
    actual = physical[number - 1]
    assert len(actual) == size
    assert actual[len(actual.rstrip(b"\r\n")):] == ending
    assert len(actual.decode("utf-8")) < size
    assert (not actual.decode("utf-8").strip()) == blank
    expected = [first] + ([] if blank else [target]) + ([last] if ending else [])
    assert [json.loads(row) for row in physical if row.decode("utf-8").strip()] == expected
    assert len({row["source_id"] for row in expected}) == len(expected) <= 3
    for row in expected:
        assert len(row) == 9 and all(isinstance(v, str) for v in row.values())
        assert len(encode(row)) < 1024
        payload = {k: v for k, v in row.items() if k != "allocation_sha256"}
        assert hashlib.sha256(encode(payload)).hexdigest() == row["allocation_sha256"]
    print(f"raw={len(raw)} physical_line={number} bytes={len(actual)} ending={ending!r} blank={blank}")
    return number, expected


@pytest.mark.parametrize("size", [65_535, 65_536])
def test_accept_line(reviewed, tmp_path, size, ending, blank):
    seed, allocations = reviewed
    path = tmp_path / "input.jsonl"
    _, expected = make_input(path, allocations, size, ending, blank)
    db = tmp_path / "state.db"
    shutil.copyfile(seed, db)
    result, events = invoke(tmp_path, db, path)
    assert result.returncode == 0, result.stderr
    assert set(events) == {"JSON parse", "sqlite3.connect"}
    assert json.loads(result.stdout)["imported"] == len(expected)
    with closing(sqlite3.connect(db)) as con:
        stored = con.execute("SELECT allocation_sha256, reason FROM archive_dataset_allocations").fetchall()
    assert sorted(stored) == sorted((row["allocation_sha256"], row["reason"]) for row in expected)


@pytest.mark.parametrize("existing", [False, True], ids=["absent", "existing"])
def test_refuse_line_before_parse_or_open(reviewed, tmp_path, existing, ending, blank):
    seed, allocations = reviewed
    path = tmp_path / "input.jsonl"
    number, expected = make_input(path, allocations, 65_537, ending, blank)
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
    contents = {value for item in expected for value in item.values()}
    contents.update(json.dumps(key) for key in expected[0])
    contents.update(("private-", "\u3000", " " * 16, "\u96ea", "\U0001f331"))
    checks = {
        "no JSON parsing": "JSON parse" not in events,
        "no SQLite open": "sqlite3.connect" not in events,
        "unchanged state directory": before == after,
        "exit 3": result.returncode == 3,
        "one diagnostic": len(error.splitlines()) == 1 and not result.stdout,
        "failure prefix": error.startswith("workbench failed closed:"),
        "command": COMMAND in error,
        "line cap": re.search(r"\b(?:64\s*KiB|65[,_ ]?536\s*bytes?)\b", error, re.I),
        "physical line": re.search(rf"\bline\s*[:#]?\s*{number}\b", error, re.I),
        "no traceback": "Traceback" not in error + result.stdout,
        "no input contents": not any(token in error for token in contents),
    }
    failed = [name for name, passed in checks.items() if not passed]
    assert not failed, ", ".join(failed)
