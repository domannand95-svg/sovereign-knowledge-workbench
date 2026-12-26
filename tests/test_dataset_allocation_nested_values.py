"""Depth-two companion to the flat allocation value-count boundaries."""
import json
import re
import shutil
from contextlib import closing, nullcontext

import pytest

from sovereign_workbench.review_batches import connect
from test_dataset_allocation_file_size import COMMAND, invoke, reviewed, snapshot
from test_dataset_allocation_nesting import shape


def write_pair_member(path, first, scalar_count, expected_values):
    # One root + one nested object + its scalar values + one empty array.
    # The array is last, so skipping even that single container hides overflow.
    members = {f"private-member-{i}": 7000 + i for i in range(scalar_count)}
    target = {"private-nested": members, "private-empty": []}
    path.write_bytes(json.dumps(first).encode() + b"\r\n\n \t\r" + json.dumps(target).encode() + b"\n")

    # Verify the saved bytes in the fixture process, outside the CLI probe.
    raw = path.read_bytes()
    lines = raw.splitlines(keepends=True)
    assert len(raw) < 4096 and max(map(len, lines)) < 2048
    records = [(i, json.loads(line)) for i, line in enumerate(lines, 1) if line.decode().strip()]
    assert len(records) == 2 and records[0] == (1, first)
    assert shape(records[0][1]) == (1, 10)
    number, actual = records[1]
    assert number == 4 and actual == target
    assert len(actual["private-nested"]) == scalar_count and actual["private-empty"] == []
    depth, values = shape(actual)
    assert (depth, values) == (2, expected_values)
    print(f"bytes={len(raw)} physical={number} depth={depth} scalars={scalar_count} values={values}")
    return number


def test_nested_32_reaches_schema_validation(reviewed, tmp_path):
    seed, items = reviewed
    path = tmp_path / "input.jsonl"
    write_pair_member(path, items[0], 29, 32)
    db = tmp_path / "state.db"
    shutil.copyfile(seed, db)
    result, events = invoke(tmp_path, db, path)
    # Only the target has the wrong fields. Counting keys would reject it early.
    assert "JSON parse" in events
    assert result.returncode == 3
    assert "Dataset allocation fields do not match the frozen contract" in result.stderr


@pytest.mark.parametrize("existing", [False, True], ids=["absent", "existing"])
def test_nested_33_before_any_parse_or_open(reviewed, tmp_path, existing):
    seed, items = reviewed
    path = tmp_path / "input.jsonl"
    number = write_pair_member(path, items[0], 30, 33)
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
    tokens.add("private-")
    tokens.update(str(i) for i in range(7000, 7030))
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
