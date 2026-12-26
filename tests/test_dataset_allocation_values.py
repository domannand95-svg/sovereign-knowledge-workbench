"""Appendix A: one value per container (including root) and scalar, excluding keys."""
import json
import re
import shutil
import sqlite3
from contextlib import closing, nullcontext

import pytest

from sovereign_workbench.review_batches import connect
from test_dataset_allocation_file_size import COMMAND, invoke, reviewed, snapshot


def value_count(value):
    """Walk the decoded fixture tree outside the CLI, independently of scan_json."""
    if isinstance(value, dict):
        return 1 + sum(value_count(v) for v in value.values())
    if isinstance(value, list):
        return 1 + sum(value_count(v) for v in value)
    return 1


def write_input(path, first, total, shape):
    # Delimiters, escaped quotes, a backslash and literal-like text stay in one string.
    scalars = ['private-value "quoted" \\ [{},:] true, null', -12.5, True, False, None]
    scalars.extend(range(1000, 1000 + total - 1 - len(scalars)))
    target = ({f"private-key-{i}": v for i, v in enumerate(scalars)}
              if shape == "object" else scalars)
    # A real allocation first also catches accidental accumulation across lines.
    blanks = b"\n \t\r" if shape == "object" else b"\n \t\r" + "\u3000\r\n".encode()
    path.write_bytes(json.dumps(first).encode() + b"\r\n" + blanks + json.dumps(target).encode() + b"\n")

    raw = path.read_bytes()
    lines = raw.splitlines(keepends=True)
    assert len(raw) < 4096 and max(map(len, lines)) < 2048
    records = [(i, json.loads(line)) for i, line in enumerate(lines, 1) if line.decode().strip()]
    assert len(records) == 2 and records[0] == (1, first)
    assert value_count(records[0][1]) == 10
    number, decoded = records[1]
    assert number == (4 if shape == "object" else 5)
    assert decoded == target
    for _, record in records:
        children = record.values() if isinstance(record, dict) else record
        assert all(not isinstance(v, (dict, list)) for v in children)  # depth one
    actual = value_count(decoded)
    assert actual == total
    print(f"bytes={len(raw)} nonblank=2 depth=1 first=10 physical={number} shape={shape} values={actual}")
    return number


def test_valid_allocation_control(reviewed, tmp_path):
    seed, items = reviewed
    path = tmp_path / "input.jsonl"
    path.write_bytes(json.dumps(items[0]).encode() + b"\r\n")
    assert value_count(json.loads(path.read_bytes())) == 10
    db = tmp_path / "state.db"
    shutil.copyfile(seed, db)
    result, events = invoke(tmp_path, db, path)
    assert set(events) == {"JSON parse", "sqlite3.connect"}
    assert result.returncode == 0 and json.loads(result.stdout)["imported"] == 1
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT allocation_sha256 FROM archive_dataset_allocations").fetchall() == [
            (items[0]["allocation_sha256"],)
        ]


@pytest.mark.parametrize("shape", ["object", "array"])
@pytest.mark.parametrize("total", [31, 32])
def test_within_limit_reaches_schema_validation(reviewed, tmp_path, shape, total):
    seed, items = reviewed
    path = tmp_path / "input.jsonl"
    write_input(path, items[0], total, shape)
    db = tmp_path / "state.db"
    shutil.copyfile(seed, db)
    result, events = invoke(tmp_path, db, path)
    # Only the second record has the wrong shape. Passing the count check
    # must still let that record reach the frozen allocation field check.
    assert "JSON parse" in events
    assert result.returncode == 3
    assert "Dataset allocation fields do not match the frozen contract" in result.stderr


@pytest.mark.parametrize("shape", ["object", "array"])
@pytest.mark.parametrize("existing", [False, True], ids=["absent", "existing"])
def test_over_limit_before_any_parse_or_open(reviewed, tmp_path, shape, existing):
    seed, items = reviewed
    path = tmp_path / "input.jsonl"
    number = write_input(path, items[0], 33, shape)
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
    tokens = set(items[0].values()) | {json.dumps(key) for key in items[0]}
    tokens.update(("private-", "quoted", "[{},:]", "-12.5", "\u3000"))
    tokens.update(str(i) for i in range(1000, 1027))
    checks = {
        "no JSON parsing": "JSON parse" not in events,
        "no SQLite open": "sqlite3.connect" not in events,
        "unchanged state directory": before == after,
        "exit 3": result.returncode == 3,
        "empty stdout": not result.stdout,
        "one stderr line": len(error.splitlines()) == 1,
        "failure prefix": error.startswith("workbench failed closed:"),
        "command": COMMAND in error,
        "value limit": re.search(r"\b32\b", error) and re.search(r"\bvalues?\b", error, re.I),
        "physical line": re.search(rf"\bline\s*[:#]?\s*{number}\b", error, re.I),
        "no traceback": "Traceback" not in error + result.stdout,
        "no input contents": not any(token in error for token in tokens),
    }
    failed = [name for name, passed in checks.items() if not passed]
    assert not failed, ", ".join(failed)
