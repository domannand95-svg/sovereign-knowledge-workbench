"""Appendix A nesting convention (bounded_import.py, scan_json).

Start at zero. A root object or array counts as one open container. Each
nested object or array adds one. Scalars, keys and delimiters in strings
add no depth. Measure the peak separately for each physical JSON line.
"""
import hashlib
import json
import re
import shutil
import sqlite3
from contextlib import closing, nullcontext

import pytest

from sovereign_workbench.review_batches import connect
from test_dataset_allocation_file_size import COMMAND, invoke, reviewed, snapshot


TEXT = 'private-nesting "quoted" \\ [[[{{{ }}}]]]'


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def allocation(source, reason):
    item = dict(source, reason=reason)
    del item["allocation_sha256"]
    item["allocation_sha256"] = hashlib.sha256(encode(item)).hexdigest()
    return item


def shape(value):
    """Independent tree walk over JSON parsed in the fixture process only."""
    if not isinstance(value, (dict, list)):
        return 0, 1
    children = value.values() if isinstance(value, dict) else value
    parts = [shape(child) for child in children]
    return 1 + max((d for d, _ in parts), default=0), 1 + sum(n for _, n in parts)


def verify(path, expected):
    raw = path.read_bytes()
    lines = raw.splitlines(keepends=True)
    assert len(raw) < 4096 and max(map(len, lines)) < 1024
    records = [(i, json.loads(line)) for i, line in enumerate(lines, 1) if line.decode().strip()]
    assert 1 <= len(records) == len(expected) <= 2
    for (number, item), (original, depth) in zip(records, expected):
        assert item == original
        payload = {k: v for k, v in item.items() if k != "allocation_sha256"}
        assert hashlib.sha256(encode(payload)).hexdigest() == item["allocation_sha256"]
        actual, values = shape(item)
        assert actual == depth and values <= 12
        print(f"bytes={len(raw)} physical={number} depth={actual} values={values}")
    return records[-1][0]


def test_flat_allocation_ignores_quoted_delimiters(reviewed, tmp_path):
    seed, sources = reviewed
    item = allocation(sources[0], TEXT)
    path = tmp_path / "input.jsonl"
    path.write_bytes(encode(item) + b"\r\n")
    verify(path, [(item, 1)])
    db = tmp_path / "state.db"
    shutil.copyfile(seed, db)
    result, events = invoke(tmp_path, db, path)
    assert set(events) == {"JSON parse", "sqlite3.connect"}
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["imported"] == 1
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT reason, allocation_sha256 FROM archive_dataset_allocations").fetchall() == [
            (TEXT, item["allocation_sha256"])
        ]


@pytest.mark.parametrize("reason", [[TEXT], {"private-key": TEXT}], ids=["array", "object"])
def test_at_limit_reaches_parser_then_text_validation(reviewed, tmp_path, reason):
    seed, sources = reviewed
    item = allocation(sources[0], reason)
    path = tmp_path / "input.jsonl"
    path.write_bytes(encode(item))
    verify(path, [(item, 2)])
    db = tmp_path / "state.db"
    shutil.copyfile(seed, db)
    result, events = invoke(tmp_path, db, path)
    # Only the boundary record is present, so earlier records cannot trip this probe.
    assert "JSON parse" in events, "depth two must pass the early nesting check"
    # The frozen schema still requires text. This is not a successful import.
    assert result.returncode == 3
    assert "Dataset allocation reason must be non-empty text" in result.stderr


@pytest.mark.parametrize("existing", [False, True], ids=["absent", "existing"])
@pytest.mark.parametrize("array_first", [True, False], ids=["array-object", "object-array"])
def test_over_limit_before_any_parse_or_open(reviewed, tmp_path, existing, array_first):
    seed, sources = reviewed
    first = allocation(sources[0], TEXT)
    reason = [{"private-key": TEXT}] if array_first else {"private-key": [TEXT]}
    over = allocation(sources[1], reason)
    blanks = b"\n \t\r" if array_first else b"\n \t\r" + "\u3000\r\n".encode()
    path = tmp_path / "input.jsonl"
    path.write_bytes(encode(first) + b"\r\n" + blanks + encode(over) + b"\n")
    number = verify(path, [(first, 1), (over, 3)])
    assert number == (4 if array_first else 5)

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
    tokens = {v for item in (first, over) for v in item.values() if isinstance(v, str)}
    tokens.update(json.dumps(key) for key in first)
    tokens.update(("private-", "quoted", "[[[", "{{{", "\u3000"))
    checks = {
        "no JSON parsing": "JSON parse" not in events,
        "no SQLite open": "sqlite3.connect" not in events,
        "unchanged state directory": before == after,
        "exit 3": result.returncode == 3,
        "empty stdout": not result.stdout,
        "one stderr line": len(error.splitlines()) == 1,
        "failure prefix": error.startswith("workbench failed closed:"),
        "command": COMMAND in error,
        "nesting limit": re.search(r"\b(?:nesting|nested|depth)\b", error, re.I)
                         and re.search(r"\b2\b", error),
        "physical line": re.search(rf"\bline\s*[:#]?\s*{number}\b", error, re.I),
        "no traceback": "Traceback" not in error + result.stdout,
        "no input contents": not any(token in error for token in tokens),
    }
    failed = [name for name, passed in checks.items() if not passed]
    assert not failed, ", ".join(failed)
