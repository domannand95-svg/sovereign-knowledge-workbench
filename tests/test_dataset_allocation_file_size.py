"""Appendix A, A1/A2 only. The 8 MiB file cap is provisional."""
import csv
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing, nullcontext
from pathlib import Path

import pytest

from sovereign_workbench.model import FileRecord
from sovereign_workbench.review_batches import (
    admit, connect, create_next, export_review_csv, import_review_csv, register_intake_root,
)

COMMAND = "archive-dataset-allocate"
COUNT = 512


@pytest.fixture(scope="module")
def reviewed(tmp_path_factory):
    base = tmp_path_factory.mktemp("reviewed")
    root = base / "synthetic"
    root.mkdir()
    seed = base / "seed.db"
    review = base / "review.csv"
    records = [FileRecord(f"record{i:04}.txt", hashlib.sha256(str(i).encode()).hexdigest(),
                          10, "text/plain", 1, extraction_status="extracted")
               for i in range(COUNT)]
    with closing(connect(seed)) as db:
        register_intake_root(db, root, purpose="test", allowed_suffixes={".txt"})
        assert admit(db, root, records) == COUNT
        batch = create_next(db, limit=COUNT)
        export_review_csv(db, batch["batch_id"], review)
        with review.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            rows = list(reader)
        assert len(rows) == COUNT
        with review.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=reader.fieldnames)
            writer.writeheader()
            for row in rows:
                row.update(decision="APPROVE", topic="Other", maturity="Research",
                           authority="No authority", confidence="HIGH", privacy_status="Reviewed",
                           canonical_status="CANONICAL", review_note="Reviewed", reviewer="Tester")
                writer.writerow(row)
        assert import_review_csv(db, review) == COUNT
    allocations = []
    for i, row in enumerate(rows):
        item = dict(contract_version="sovereign.workbench.dataset-allocation.v1",
                    source_id=row["source_id"], source_sha256=row["source_sha256"],
                    source_family_id=f"private-family-{i}", allocation="TRAIN_ELIGIBLE",
                    behavior_category="ORDINARY_CODING", reviewer="private-reviewer",
                    reason=f"private-reason-{i}")
        canonical = json.dumps(item, sort_keys=True, separators=(",", ":")).encode()
        item["allocation_sha256"] = hashlib.sha256(canonical).hexdigest()
        allocations.append(item)
    assert len({a["source_id"] for a in allocations}) == COUNT
    return seed, allocations


def write_fixture(path, allocations, size):
    # Distribute insignificant whitespace outside strings. No large stored fields,
    # repeated allocations, blank lines or dependency on how line endings are counted.
    width, extra = divmod(size, COUNT)
    with path.open("wb") as stream:
        for i, item in enumerate(allocations):
            assert len(item) == 9 and all(isinstance(v, str) for v in item.values())
            raw = json.dumps(item).encode()
            assert len(raw) < 1024
            line = raw.ljust(width + (i < extra) - 1) + b"\n"
            assert len(line) <= 16_385 and json.loads(line) == item
            stream.write(line)
    assert path.stat().st_size == size
    print(f"fixture bytes={path.stat().st_size} rows={COUNT} max_line={width + bool(extra)}")


# Run the real CLI in a child so audit/profile hooks never affect the pytest process.
# Observe rather than block: capture the actual exit, diagnostic and filesystem effects.
PROBE = """
import json, sys
from pathlib import Path
sys.path[:] = json.loads(sys.argv[1])
from sovereign_workbench import cli
events = set()
def audit(event, args):
    if event == 'sqlite3.connect':
        events.add('sqlite3.connect')
def profile(frame, event, arg):
    if event == 'call' and frame.f_code in parsers:
        events.add('JSON parse')
parsers = {json.loads.__code__, json.JSONDecoder.decode.__code__, json.JSONDecoder.raw_decode.__code__}
sys.addaudithook(audit)
sys.setprofile(profile)
try:
    result = cli.main(sys.argv[3:])
finally:
    sys.setprofile(None)
    Path(sys.argv[2]).write_text(json.dumps(sorted(events)), encoding='utf-8')
sys.exit(result)
"""


def invoke(tmp_path, db, path):
    report = tmp_path / "events.json"
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", PROBE, json.dumps(sys.path), str(report),
         COMMAND, str(path), "--state-db", str(db)], capture_output=True, text=True,
    )
    assert report.exists(), result.stderr
    events = json.loads(report.read_text(encoding="utf-8"))
    print(f"exit={result.returncode} events={events} stdout={result.stdout.strip()!r} "
          f"stderr={result.stderr.strip()!r}")
    return result, events


@pytest.mark.parametrize("size", [8_388_607, 8_388_608])
def test_accept_file_size(reviewed, tmp_path, size):
    seed, allocations = reviewed
    path = tmp_path / "input.jsonl"
    write_fixture(path, allocations, size)
    db = tmp_path / "state.db"
    shutil.copyfile(seed, db)
    result, events = invoke(tmp_path, db, path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["imported"] == COUNT
    assert set(events) == {"sqlite3.connect", "JSON parse"}  # positive controls
    with closing(sqlite3.connect(db)) as connection:
        rows = connection.execute("SELECT * FROM archive_dataset_allocations").fetchall()
    assert len(rows) == COUNT
    assert {row[8] for row in rows} == {a["allocation_sha256"] for a in allocations}
    assert sum(len(v.encode()) for row in rows for v in row) < 1024 * 1024


def snapshot(directory):
    # On POSIX, closing a raw descriptor can release the connection owner's
    # SQLite locks. Read bytes in a separate process with no SQLite connection.
    reader = """
import base64, json, sys
from pathlib import Path
print(json.dumps({p.name: base64.b64encode(p.read_bytes()).decode("ascii")
                  for p in Path(sys.argv[1]).iterdir()}))
"""
    return json.loads(subprocess.check_output(
        [sys.executable, "-I", "-B", "-c", reader, str(directory)]
    ))


@pytest.mark.parametrize("existing", [False, True], ids=["absent", "existing"])
def test_refuse_one_byte_over_before_parse_or_open(reviewed, tmp_path, existing):
    seed, allocations = reviewed
    path = tmp_path / "input.jsonl"
    write_fixture(path, allocations, 8_388_609)
    state = tmp_path / "state"
    state.mkdir()
    db = state / "state.db"
    if existing:
        shutil.copyfile(seed, db)
    # Keep real WAL and SHM files live throughout the comparison.
    with closing(connect(db)) if existing else nullcontext():
        before = snapshot(state)
        if existing:
            assert {"state.db", "state.db-wal", "state.db-shm"} <= before.keys()
        else:
            assert before == {}
        result, events = invoke(tmp_path, db, path)
        after = snapshot(state)

    changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    print(f"before={sorted(before)} after={sorted(after)} changed={changed}")
    error = result.stderr
    # Bare field names like "allocation" also occur in ordinary CLI diagnostics.
    contents = {s for item in allocations for s in item.values()}
    contents.update(json.dumps(key) for key in allocations[0])
    checks = {
        "no SQLite open": "sqlite3.connect" not in events,
        "no JSON parsing": "JSON parse" not in events,
        "database and sidecars unchanged": not changed,
        "exit 3": result.returncode == 3,
        "command named": COMMAND in error,
        "file size named": re.search(r"\bfile\b.*\b(size|bytes?|limit|MiB)\b", error, re.I),
        "cap named": re.search(r"\b(8[,_ ]?388[,_ ]?608|8\s*MiB)\b", error, re.I),
        "no traceback": "Traceback" not in error + result.stdout,
        "no input contents": not any(s in error for s in contents),
    }
    failed = [name for name, passed in checks.items() if not passed]
    assert not failed, ", ".join(failed)
