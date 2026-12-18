"""A7/I16: observe the real allocation command and durable state after exit."""
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from test_dataset_allocation_file_size import COMMAND, reviewed


def run_allocate(db, path):
    # Run the checkout's module with the current interpreter's dependency paths.
    result = subprocess.run(
        [sys.executable, "-B", "-m", "sovereign_workbench.cli", COMMAND,
         str(path), "--state-db", str(db)],
        cwd=Path(__file__).resolve().parents[1] / "src",
        env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)),
        capture_output=True, text=True, encoding="utf-8",
    )
    print(f"{db.name} exit={result.returncode} stdout={result.stdout!r} stderr={result.stderr!r}")
    return result


def copy_database(source, target):
    with closing(sqlite3.connect(source)) as reader, closing(sqlite3.connect(target)) as writer:
        reader.backup(writer)


def allocations(db):
    with closing(sqlite3.connect(db)) as reader:
        return reader.execute("SELECT * FROM archive_dataset_allocations ORDER BY allocation_id").fetchall()


def test_late_invalid_json_real_cli(reviewed, tmp_path):
    seed, items = reviewed
    sentinel, new = items[:2]
    db = tmp_path / "state.db"
    control = tmp_path / "control.db"
    path = tmp_path / "input.jsonl"
    copy_database(seed, db)
    path.write_bytes(json.dumps(sentinel).encode() + b"\n")
    seeded = run_allocate(db, path)
    assert seeded.returncode == 0 and json.loads(seeded.stdout)["imported"] == 1
    before = allocations(db)
    assert len(before) == 1 and before[0][8] == sentinel["allocation_sha256"]

    # Prove the identical first line imports against a copy of the committed seed.
    copy_database(db, control)
    assert allocations(control) == before
    first = json.dumps(new).encode() + b"\n"
    path.write_bytes(first)
    accepted = run_allocate(control, path)
    assert accepted.returncode == 0 and json.loads(accepted.stdout)["imported"] == 1
    added = [row for row in allocations(control) if row not in before]
    assert len(added) == 1 and added[0][8] == new["allocation_sha256"]

    path.write_bytes(first + b'\n{"private-malformed":\n')
    result = run_allocate(db, path)
    assert result.returncode == 3
    assert result.stdout == ""
    assert result.stderr == (
        "workbench failed closed: archive-dataset-allocate: physical line 3: "
        "invalid JSON. Nothing was imported\n"
    )
    # This checks durable rows only, not insert execution or rollback timing.
    after = allocations(db)
    assert after == before
    print("Fresh connection after exit: complete sentinel row unchanged, no new allocations.")
