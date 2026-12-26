"""Appendix A4: one real CSV decision per source, varying only target privacy."""
import csv
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from sovereign_workbench import review_batches as batches
from sovereign_workbench.model import FileRecord
from test_dataset_allocation_file_size import COMMAND
from test_dataset_allocation_stored_bytes import Observed, digest, encode, fresh, rows, run


PROTECTED = ("TRAIN_ELIGIBLE", "HELD_OUT_LOCKED")
CASES = [(role, status) for role in PROTECTED for status in ("Reviewed", "Needs review")]
CASES += [("RESEARCH_ONLY", "Needs review"), ("EXCLUDED", "Needs review")]
REASON = "Training and held-out allocations require a privacy-reviewed source"
ERROR = f"{COMMAND}: physical line 2: {REASON}. Nothing was imported"


def allocation(row, role):
    item = dict(contract_version="sovereign.workbench.dataset-allocation.v1",
                source_id=row["source_id"], source_sha256=row["source_sha256"],
                source_family_id="family-" + row["source_sha256"], allocation=role,
                behavior_category="ORDINARY_CODING", reviewer="Reviewer", reason="Synthetic A4")
    item["allocation_sha256"] = digest(item)
    return item


def write(path, items):
    path.write_bytes(b"".join(encode(item) + b"\n" for item in items))
    assert [json.loads(line) for line in path.read_bytes().splitlines()] == items


def check_added(before, after, items):
    assert all(row in after for row in before)
    added = [row for row in after if row not in before]
    expected = []
    for item in items:
        sha = digest(item)
        expected.append(("DA-" + sha[:24], item["source_id"], item["source_sha256"],
                         item["source_family_id"], item["allocation"], item["behavior_category"],
                         item["reviewer"], item["reason"], sha))
    assert sorted(row[:-1] for row in added) == sorted(expected)
    assert all(row[-1] for row in added)


@pytest.fixture(scope="module")
def seeds(tmp_path_factory):
    home = tmp_path_factory.mktemp("privacy")
    root = home / "sources"
    root.mkdir()
    records = []
    for name in ("orchard", "harbour", "planet"):
        data = f"Synthetic record for {name}".encode()
        path = root / (name + ".txt")
        path.write_bytes(data)
        records.append(FileRecord(path.name, hashlib.sha256(data).hexdigest(), len(data),
                                  "text/plain", 1, extraction_status="extracted"))
    original = home / "undecided.db"
    review = home / "review.csv"
    with closing(batches.connect(original)) as db:
        batches.register_intake_root(db, root, purpose="test", allowed_suffixes={".txt"})
        assert batches.admit(db, root, records) == 3
        batch = batches.create_next(db, limit=3)
        batches.export_review_csv(db, batch["batch_id"], review)
    with review.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        decisions = sorted(reader, key=lambda row: row["source_id"])
        fields = reader.fieldnames
    assert len(decisions) == len({r["source_id"] for r in decisions}) == 3
    assert {r["source_sha256"] for r in decisions} == {record.sha256 for record in records}
    for row in decisions:
        row.update(decision="APPROVE", topic="Other", maturity="Research", authority="No authority",
                   confidence="HIGH", canonical_status="CANONICAL", privacy_status="Reviewed",
                   review_note="Synthetic privacy control", reviewer="Reviewer")
    sentinel = allocation(decisions[0], "EXCLUDED")
    source = home / "sentinel.jsonl"
    write(source, [sentinel])
    states = {}
    for status in ("Reviewed", "Needs review"):
        # Independent copies, never a second decision for the same source.
        state = home / (status + ".db")
        shutil.copyfile(original, state)
        decisions[2]["privacy_status"] = status
        with review.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(decisions)
        with closing(batches.connect(state)) as db:
            assert batches.import_review_csv(db, review) == 3
            assert db.execute(
                "SELECT source_id,decision,privacy_status FROM archive_review_decisions ORDER BY source_id"
            ).fetchall() == [(r["source_id"], "APPROVE", r["privacy_status"]) for r in decisions]
            assert batches.import_dataset_allocations(db, source) == 1
        check_added([], fresh(state), [sentinel])
        states[status] = state
    return states, decisions


def prepare(seeds, tmp_path, role, status):
    states, decisions = seeds
    state = tmp_path / "mixed.db"
    shutil.copyfile(states[status], state)
    before = fresh(state)
    assert before == fresh(states[status]) and len(before) == 1
    target = allocation(decisions[2], role)
    items = [allocation(decisions[1], role), target] if role in PROTECTED else [target]
    path = tmp_path / "allocations.jsonl"
    write(path, items)
    return state, path, items, before


def invoke(entry, state, path):
    if entry == "path":
        with closing(batches.connect(state)) as db:
            try:
                return batches.import_dataset_allocations(db, path), None
            except ValueError as error:
                print("path ValueError", str(error), "active before close", db.in_transaction)
                return None, error
    child = subprocess.run(
        [sys.executable, "-B", "-m", "sovereign_workbench.cli", COMMAND, str(path),
         "--state-db", str(state)], cwd=Path(batches.__file__).resolve().parents[1],
        env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)),
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    print(f"real CLI {state.name} exit={child.returncode} stdout={child.stdout!r} stderr={child.stderr!r}")
    if child.returncode == 0:
        return json.loads(child.stdout)["imported"], None
    assert child.returncode == 3
    return None, child


def exercise(seeds, tmp_path, entry, role, status):
    state, path, items, before = prepare(seeds, tmp_path, role, status)
    blocked = role in PROTECTED and status == "Needs review"
    if blocked:
        control = tmp_path / "first.db"
        shutil.copyfile(state, control)
        assert fresh(control) == before
        prefix = tmp_path / "first.jsonl"
        prefix.write_bytes(path.read_bytes().splitlines(keepends=True)[0])
        assert invoke(entry, control, prefix) == (1, None)
        check_added(before, fresh(control), items[:1])
        print("Identical line 1 imported alone against a copy")
    count, failure = invoke(entry, state, path)
    after = fresh(state)
    # This comparison concerns durable state only. Execution is checked separately.
    print("A4-RESULT", json.dumps(dict(entry=entry, role=role, status=status,
          input_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
          count=count, before=before, after=after), sort_keys=True))
    if blocked:
        assert count is None and failure is not None
        assert after == before
    else:
        assert failure is None and count == len(items)
        check_added(before, after, items)
    return failure


@pytest.mark.parametrize("entry", ["path", "real"])
@pytest.mark.parametrize("role,status", CASES)
def test_privacy(seeds, tmp_path, entry, role, status):
    failure = exercise(seeds, tmp_path, entry, role, status)
    if failure is not None:
        if entry == "path":
            assert isinstance(failure, ValueError) and str(failure) == ERROR
        else:
            assert failure.returncode == 3 and failure.stdout == ""
            assert failure.stderr == f"workbench failed closed: {ERROR}\n"


@pytest.mark.parametrize("entry", ["path", "cli"])
@pytest.mark.parametrize("role", PROTECTED)
def test_privacy_rollback_observed(seeds, tmp_path, entry, role):
    state, path, items, before = prepare(seeds, tmp_path, role, "Needs review")
    with closing(sqlite3.connect(state, factory=Observed)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.arm()
        result, failure, stdout, stderr, active, local, durable = run(
            entry, db, state, path, path.read_bytes()
        )
        assert db.transactions == ["BEGIN", "ROLLBACK"]
        assert len(db.attempts) == 1 and db.completed == [(1, True)]
        check_added([], db.attempts, items[:1])
        assert not active and local == durable == before
        if entry == "path":
            assert isinstance(failure, ValueError) and str(failure) == ERROR
        else:
            assert failure is None and result == 3 and stdout == ""
            assert stderr == f"workbench failed closed: {ERROR}\n"
