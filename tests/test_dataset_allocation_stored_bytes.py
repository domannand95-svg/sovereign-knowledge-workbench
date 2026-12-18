"""Appendix A stored bytes and logical rollback. All input limits are satisfied."""
import hashlib
import io
import json
import re
import shutil
import sqlite3
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime
from unittest.mock import patch

import pytest

from sovereign_workbench import cli, review_batches as batches
from test_dataset_allocation_file_size import COMMAND, reviewed


LIMIT = 6_291_456
TABLE = "archive_dataset_allocations"
SELECT = f"SELECT * FROM {TABLE} ORDER BY allocation_id"
STAMP = "2026-01-02T03:04:05.123456Z"
ENTRIES = ["path", "bytes", "cli"]


def encode(item):
    return json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def digest(item):
    payload = {key: value for key, value in item.items() if key != "allocation_sha256"}
    return hashlib.sha256(encode(payload)).hexdigest()


def allocation(sources, index, padding=3):
    item = dict(sources[index], source_family_id=f"F{index:03d}", reviewer=" \u00e9 ",
                reason=" \U0001f331" + "a" * padding + " ")
    item["allocation_sha256"] = digest(item)  # hash before trimming
    return item


def expected_row(item, timestamp):
    # Independent of production serialization, time and accounting functions.
    sha = digest(item)
    assert sha == item["allocation_sha256"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", timestamp)
    datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%S.%fZ")
    return ("DA-" + sha[:24], item["source_id"], item["source_sha256"],
            item["source_family_id"], "TRAIN_ELIGIBLE", "ORDINARY_CODING",
            "\u00e9", item["reason"][1:-1], sha, timestamp)


def cost(row):
    assert len(row) == 10 and all(isinstance(field, str) for field in row)
    return sum(len(field.encode("utf-8")) for field in row)


def boundary(sources, total, repeats):
    # 281 fixed bytes + 4 for the seedling + 24,291 ASCII = 24,576.
    items = [allocation(sources, i, 24_291) for i in range(256)]
    adjust = 254 if repeats else 255
    items[adjust] = allocation(sources, adjust, 24_291 + total - LIMIT)
    if repeats:
        # A skipped attempt inside the prefix AND a final row SQLite would ignore.
        items[1] = items[-1] = items[0]
    assert len({v["source_id"] for v in items}) == (254 if repeats else 256)
    lengths = []
    for i, item in enumerate(items):
        row = expected_row(item, STAMP)
        assert row[3] == f"F{0 if repeats and i in (1, 255) else i:03d}"
        assert [len(v.encode()) for v in row] == [
            27, 64, 64, 4, 14, 15, 2, 24_295 + (total - LIMIT if i == adjust else 0), 64, 27]
        assert cost(row) - sum(map(len, row)) == 4
        lengths.append(cost(row))
    assert sum(lengths[:-1]) <= LIMIT
    assert sum(lengths) == total
    print(f"expected={total} prefix={sum(lengths[:-1])} final={lengths[-1]} repeats={repeats}")
    return items


def write_file(path, items, *, malformed=False):
    # Blank just before the final record distinguishes physical line from attempt.
    lines = [encode(item) + b"\n" for item in items]
    lines.insert(-1, b"\r\n")
    if malformed:
        lines[-1] = b'{"private-invalid":\n'
    path.write_bytes(b"".join(lines))
    raw = path.read_bytes()
    physical = raw.splitlines(keepends=True)
    assert physical == lines and len(raw) < 7 * 1024 * 1024
    assert max(map(len, physical)) < 26_000
    records = [line for line in physical if line.strip()]
    assert len(records) == len(items) <= 256
    for index, (item, line) in enumerate(zip(items, records)):
        if malformed and index == len(records) - 1:
            with pytest.raises(json.JSONDecodeError):
                json.loads(line)
            continue
        obj = json.loads(line)
        assert obj == item
        # One object, nine text values, no nested containers.
        assert len(obj) == 9 and all(isinstance(v, str) for v in obj.values())
    print(f"file={len(raw)} max_line={max(map(len, physical))} nonblank={len(records)} "
          f"last_line={len(physical)}")
    return raw


def rows(db):
    return db.execute(SELECT).fetchall()


def fresh(path):
    with closing(sqlite3.connect(path)) as reader:
        return rows(reader)


class Observed(sqlite3.Connection):
    """Observe real execute calls and transaction boundaries without doing cleanup."""
    def arm(self, fault=None):
        self.fault = fault
        self.attempts = []
        self.completed = []
        self.transactions = []
        self.injected = False
        self.commit_refused_open = False
        self.set_trace_callback(self.trace_transaction)

    def trace_transaction(self, sql):
        word = sql.split(None, 1)[0].upper() if sql.strip() else ""
        if word in ("BEGIN", "ROLLBACK", "COMMIT", "END"):
            self.transactions.append(word)

    def commit(self):
        try:
            return super().commit()
        except sqlite3.IntegrityError:
            self.commit_refused_open = self.in_transaction
            raise

    def execute(self, sql, parameters=()):
        insert = sql.lstrip().upper().startswith("INSERT") and TABLE in sql.lower()
        if insert:
            self.attempts.append(tuple(parameters))
            if self.fault == "interrupt" and len(self.attempts) == 3:
                self.injected = True
                raise KeyboardInterrupt()
        try:
            cursor = super().execute(sql, parameters)
        except sqlite3.IntegrityError:
            if sql.strip().upper().startswith(("COMMIT", "END")):
                self.commit_refused_open = self.in_transaction
            raise
        if insert:
            self.completed.append((cursor.rowcount, self.in_transaction))
        return cursor


@pytest.fixture
def state(reviewed, tmp_path):
    seed, sources = reviewed
    path = tmp_path / "state.db"
    shutil.copyfile(seed, path)
    with closing(sqlite3.connect(path, factory=Observed)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        sentinel = expected_row(allocation(sources, 511), STAMP)
        db.arm()
        db.execute(f"INSERT INTO {TABLE} VALUES(?,?,?,?,?,?,?,?,?,?)", sentinel)
        db.commit()
        assert fresh(path) == [sentinel]
        db.arm()
        yield db, path, sources, tmp_path / "input.jsonl"


def run(entry, db, state_path, path, raw):
    out, err = io.StringIO(), io.StringIO()
    failure = result = None
    try:
        if entry == "cli":
            # Supply the seeded, instrumented connection. Keep the real CLI context manager.
            with patch.object(cli, "connect_review_batches", return_value=db), \
                    redirect_stdout(out), redirect_stderr(err):
                result = cli.main([COMMAND, str(path), "--state-db", str(state_path)])
        elif entry == "path":
            result = batches.import_dataset_allocations(db, path)
        else:
            result = batches.import_dataset_allocation_bytes(db, raw)
    except (ValueError, RuntimeError, sqlite3.Error, OSError, KeyboardInterrupt) as exc:
        failure = exc

    # No close, rollback or connection context between the call and these observations.
    active = db.in_transaction
    local = rows(db)
    durable = fresh(state_path)
    print(f"entry={entry} result={result} raised={type(failure).__name__} "
          f"attempts={len(db.attempts)} inserted={sum(n for n, _ in db.completed)} "
          f"tx={db.transactions} active={active} local={len(local)} fresh={len(durable)} "
          f"commit_refused_open={db.commit_refused_open} stderr={err.getvalue()[:300]!r}")
    return result, failure, out.getvalue(), err.getvalue(), active, local, durable


def verify_bindings(db, items):
    assert len(db.attempts) <= len(items)
    for item, bound in zip(items, db.attempts):
        assert bound == expected_row(item, bound[9])
    return sum(cost(bound) for bound in db.attempts)


def require(checks):
    failed = [label for label, ok in checks.items() if not ok]
    assert not failed, ", ".join(failed)


def refusal(entry, observation, before, *, line=None, budget=False, interrupt=False):
    result, failure, stdout, stderr, active, local, durable = observation
    checks = {
        "transaction ended": not active,
        "immediate rows restored": local == before,
        "fresh rows restored": durable == before,
    }
    if interrupt:
        checks["interruption not swallowed"] = isinstance(failure, KeyboardInterrupt) or (
            entry == "cli" and failure is None and result not in (None, 0))
        return checks
    if entry != "cli":
        checks["direct refusal"] = failure is not None and not isinstance(failure, KeyboardInterrupt)
        if budget:
            checks["budget error"] = isinstance(failure, ValueError)
        return checks

    checks.update({
        "exit 3": result == 3 and failure is None,
        "empty stdout": not stdout,
        "failure prefix": stderr.startswith("workbench failed closed:"),
        "command": COMMAND in stderr,
        "safe diagnostic": "Traceback" not in stderr and "private-" not in stderr and "a" * 32 not in stderr,
    })
    if line is not None:
        checks["physical line"] = re.search(rf"\bline\s*[:#]?\s*{line}\b", stderr, re.I)
    if budget:
        checks["stored-byte limit"] = (re.search(r"stor(?:ed|age)", stderr, re.I)
                                       and re.search(r"\b(?:6\s*MiB|6[,_ ]?291[,_ ]?456)\b", stderr, re.I))
    if not active and local == durable == before:
        checks["no import reported"] = re.search(
            r"\b(?:nothing (?:was )?imported|(?:no|zero|0) (?:rows|allocations|records) (?:were )?imported"
            r"|imported (?:nothing|no (?:rows|allocations|records)|zero|0))\b", stderr, re.I)
    return checks


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("total,repeats", [
    (6_291_455, False), (6_291_456, False), (6_291_457, False),
    (6_291_456, True), (6_291_457, True),
])
def test_budget(state, entry, total, repeats):
    db, state_path, sources, path = state
    items = boundary(sources, total, repeats)
    raw = write_file(path, items)
    before = fresh(state_path)
    outcome = run(entry, db, state_path, path, raw)
    charged = verify_bindings(db, items)
    print(f"observed attempted bytes={charged}")
    if total > LIMIT:
        # 255 real successes in the distinct case. The repeat variant has one
        # earlier ignored attempt. Neither may even submit attempt 256 to SQLite.
        prefix = [(1, True)] * 255
        if repeats:
            prefix[1] = (0, True)
        checks = refusal(entry, outcome, before, line=257, budget=True)
        checks.update({
            "first 255 results in transaction": db.completed[:255] == prefix,
            "one transaction rolled back": db.transactions == ["BEGIN", "ROLLBACK"],
            "no 256th execute": len(db.attempts) == 255,
            "prefix bytes only": charged == (6_266_881 if repeats else 6_266_880),
        })
        require(checks)
        return

    result, failure, stdout, stderr, active, local, durable = outcome
    assert failure is None and not active and not stderr
    assert charged == total and len(db.attempts) == 256
    assert db.transactions == ["BEGIN", "COMMIT"]
    expected = {}
    for bound, (rowcount, inside) in zip(db.attempts, db.completed, strict=True):
        assert inside and rowcount == int(bound[0] not in expected)
        expected.setdefault(bound[0], bound)
    assert len(expected) == (254 if repeats else 256)
    assert local == durable == sorted(before + list(expected.values()))
    if not repeats:
        assert sum(cost(row) for row in durable if row not in before) == total
    if entry == "cli":
        assert result == 0 and json.loads(stdout)["imported"] == len(expected)
    else:
        assert result == len(expected)

    if total == LIMIT and not repeats:
        # Exact replay: all 256 are attempted again but none should be inserted.
        db.arm()
        result, failure, stdout, stderr, active, local, again = run(entry, db, state_path, path, raw)
        assert not active and failure is None and result == 0 and not stderr
        if entry == "cli":
            assert json.loads(stdout)["imported"] == 0
        assert verify_bindings(db, items) == LIMIT
        assert db.completed == [(0, True)] * 256
        assert again == local == durable


def install_failure(db, kind):
    if kind == "sqlite":
        # Real statement failure on attempt three, leaving the earlier writes pending.
        def fail():
            db.injected = True
            raise sqlite3.OperationalError("private-injected")

        db.create_function("fail_insert", 0, fail)
        db.execute(f"""CREATE TEMP TRIGGER fail_third BEFORE INSERT ON {TABLE}
                       WHEN NEW.source_family_id='F002' BEGIN SELECT fail_insert(); END""")
    if kind == "commit":
        # A deferred FK rejects a real COMMIT. No successful or ambiguous commit is simulated.
        db.execute("CREATE TEMP TABLE parent(id INTEGER PRIMARY KEY)")
        db.execute("CREATE TEMP TABLE child(id INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)")
        db.execute(f"""CREATE TEMP TRIGGER defer_failure AFTER INSERT ON {TABLE}
                       BEGIN INSERT INTO child VALUES(1); END""")


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("kind", ["parse", "hash", "sqlite", "interrupt", "commit"])
def test_late_rollback(state, entry, kind):
    db, state_path, sources, path = state
    items = [allocation(sources, i) for i in range(3)]
    if kind == "hash":
        items[-1]["allocation_sha256"] = "0" * 64
        assert digest(items[-1]) != items[-1]["allocation_sha256"]
    raw = write_file(path, items, malformed=kind == "parse")
    before = fresh(state_path)
    install_failure(db, kind)
    db.arm(kind)
    outcome = run(entry, db, state_path, path, raw)
    # These are harness preconditions, separate from the expected refusal assertions.
    assert db.completed == [(1, True)] * (3 if kind == "commit" else 2)
    assert len(db.attempts) == (2 if kind in ("parse", "hash") else 3)
    verify_bindings(db, items)
    if kind in ("sqlite", "interrupt"):
        assert db.injected
    if kind == "commit":
        assert db.commit_refused_open
    checks = refusal(entry, outcome, before, line=None if kind == "commit" else 4,
                     interrupt=kind == "interrupt")
    checks["import rolled back"] = db.transactions == (
        ["BEGIN", "COMMIT", "ROLLBACK"] if kind == "commit" else ["BEGIN", "ROLLBACK"])
    require(checks)


@pytest.mark.parametrize("entry", ["path", "bytes"])
@pytest.mark.parametrize("finish", ["commit", "rollback"])
def test_caller_owns_transaction(state, entry, finish):
    db, state_path, sources, path = state
    raw = write_file(path, [allocation(sources, 0)], malformed=False)
    before = fresh(state_path)
    db.execute("CREATE TABLE caller_work(value TEXT)")
    db.execute("BEGIN")
    db.execute("INSERT INTO caller_work VALUES('pending')")
    db.arm()
    result, failure, _, _, active, local, durable = run(entry, db, state_path, path, raw)
    select = "SELECT value FROM caller_work"
    pending = [("pending",)]
    checks = {
        "caller refused": result is None and isinstance(failure, (ValueError, RuntimeError, sqlite3.Error)),
        "transaction still active": active,
        "no importer transaction control": not db.transactions,
        "no import attempted": not db.attempts,
        "existing allocations intact": local == durable == before,
        "caller can see sentinel": db.execute(select).fetchall() == pending,
    }
    with closing(sqlite3.connect(state_path)) as reader:
        checks["caller work still private"] = reader.execute(select).fetchall() == []
    if finish == "commit":
        db.commit()
    else:
        db.rollback()
    with closing(sqlite3.connect(state_path)) as reader:
        checks["caller controls final outcome"] = reader.execute(select).fetchall() == (
            pending if finish == "commit" else [])
        checks["no durable allocation change"] = rows(reader) == before
    require(checks)
