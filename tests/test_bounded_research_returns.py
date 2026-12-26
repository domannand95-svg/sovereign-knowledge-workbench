"""Workbench #5, research-returns import only (design contract v0.2, SHA-256 c26bf559...).

Written before the fix, so many of these fail at 018c55a. The caps are provisional test values:
passing shows that a limit works, not that its value is right. Every fixture is invented. Nothing
here measures or approves a memory or disk budget.

A line's size counts the bytes of its own line ending, on blank lines too. Only lines that are not
blank count towards the limit of 1,000. Line numbers are physical lines, starting at 1.
"""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tracemalloc
from collections import namedtuple
from contextlib import closing, contextmanager
from functools import lru_cache
from pathlib import Path

import pytest

from sovereign_workbench import cli, guarded_io, review_batches
from sovereign_workbench.cli import main
from sovereign_workbench.model import FileRecord
from sovereign_workbench.review_batches import (admit, connect, create_next, export_research_tickets,
                                                import_research_evidence_returns, import_review_csv,
                                                register_intake_root)
from test_bounded_family_evidence import Answering, count, string_of
from test_bounded_review_csv import database_files, every_row, link_folder, make_row
from test_bounded_review_csv import encode as encode_csv
from test_family_evidence_confirmation import watch_after
from test_review_csv_corrections import MODES, needs_312

KIB, MIB = 1024, 1024 * 1024
FILE_LIMIT, LINE_LIMIT, LINES_LIMIT = 8 * MIB, MIB, 1_000
DEPTH_LIMIT, VALUE_LIMIT, STRING_LIMIT = 16, 20_000, 256 * KIB  # for each line
ITEM_LIMIT, STORED_LIMIT = 1_000, 16 * MIB
LISTS = ("findings", "citations", "contradictory_evidence", "uncertainties")
COLUMNS = ("return_id", "ticket_id", "ticket_sha256", "source_id", "source_sha256", "question", "provider",
           "model", "completed_at", "findings_json", "citations_json", "contradictory_evidence_json",
           "uncertainties_json", "return_sha256", "authority", "imported_at")
COMMAND = "archive-research-import"
TABLE = "archive_research_evidence_returns"
TREE = "\N{DECIDUOUS TREE}"  # four bytes in UTF-8, and four as stored
ZHE = "\N{CYRILLIC CAPITAL LETTER ZHE}"  # two bytes
KANJI = "\N{CJK UNIFIED IDEOGRAPH-4E00}"  # three bytes
STAMP, EARLIER = "2026-12-17T01:02:03.456789Z", "2026-01-01T00:00:00.000001Z"
MARKER = "PRIVATE-EVIDENCE-TEXT"
# The limit in words, and its value.
NAMED = {"file": (r"\bfile\b", r"\b8388608\b|\b8 ?MiB\b"), "line": (r"\bline\b", r"\b1048576\b|\b1 ?MiB\b"),
         "lines": (r"\blines\b", r"\b1000\b"), "depth": (r"nest", r"\b16\b"),
         "values": (r"values?\b", r"\b20000\b"), "string": (r"string", r"\b262144\b|\b256 ?KiB\b"),
         "items": (r"items?\b|entries", r"\b1000\b"), "stored": (r"stor", r"\b16777216\b|\b16 ?MiB\b")}

FIRST, SECOND = "Which invented trial supports this?", "Какой вымышленный опыт это подтверждает?"
LONGEST = ZHE * 131_072  # as long as a review CSV field may be, and exactly at the string limit
TOO_LONG = KANJI * 131_072  # as long, but over the string limit in a return


# --- a database with tickets, and returns for them ---------------------------------------------

@pytest.fixture(scope="session")
def template(tmp_path_factory):
    """Four invented tickets exported by the product, and one return already imported."""
    base = tmp_path_factory.mktemp("research")
    (base / "archive").mkdir()
    questions = (FIRST, SECOND, LONGEST, TOO_LONG)
    with closing(connect(base / "state.db")) as database:
        register_intake_root(database, base / "archive", purpose="test", allowed_suffixes={".txt"})
        admit(database, base / "archive", [
            FileRecord(f"record-{i}.txt", hashlib.sha256(b"%d" % i).hexdigest(), 10, "text/plain", 1,
                       extraction_status="extracted") for i in range(len(questions))])
        create_next(database, limit=10)
        sources = database.execute("SELECT i.batch_id,i.source_id,s.relative_path,s.source_sha256 FROM "
                                   "review_batch_items i JOIN review_sources s USING(source_id) "
                                   "ORDER BY s.relative_path").fetchall()
        (base / "review.csv").write_bytes(encode_csv(
            [make_row(source, decision="NEEDS_RESEARCH", research_question=question)
             for source, question in zip(sources, questions, strict=True)]))
        assert import_review_csv(database, base / "review.csv") == len(questions)
        export_research_tickets(database, base / "tickets.jsonl")
        tickets = {ticket["question"]: ticket for ticket in
                   map(json.loads, (base / "tickets.jsonl").read_bytes().split(b"\n")[:-1])}
        (base / "earlier.jsonl").write_bytes(line(seal(tickets[FIRST], findings=["earlier"])))
        assert import_research_evidence_returns(database, base / "earlier.jsonl") == 1
    assert [item.name for item in base.glob("state.db*")] == ["state.db"]
    return base / "state.db", tickets, sources


@pytest.fixture
def desk(template, tmp_path):
    """A private copy of the database, and the first ticket."""
    shutil.copyfile(template[0], tmp_path / "state.db")
    return tmp_path / "state.db", template[1][FIRST]


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(review_batches, "_now", lambda: STAMP)


@pytest.fixture
def ticking(monkeypatch):
    """Every reading of the clock is different, as in real use."""
    ticks = iter(range(1_000_000))
    monkeypatch.setattr(review_batches, "_now", lambda: f"2026-12-17T02:00:00.{next(ticks):06}Z")


def digest(value):
    body = {key: item for key, item in value.items() if key != "return_sha256"}
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def seal(ticket, **changes):
    """A return for the ticket with a correct hash, whatever its fields hold."""
    value = {"contract_version": "sovereign.workbench.research-evidence-return.v1",
             **{name: ticket[name] for name in ("ticket_id", "ticket_sha256", "source_id", "source_sha256", "question")},
             "provider": "Invented provider", "model": "invented-model", "completed_at": "2026-12-01T00:00:00Z",
             **{name: [] for name in LISTS}, "authority": "NONE", **changes}
    return {**value, "return_sha256": digest(value)}


def typical(ticket, number=0):
    sentence = f"Invented plot {number} warmed more slowly under deeper compost. "
    return seal(ticket, findings=[{"claim": f"Claim {i}", "finding": sentence * 3, "confidence": i / 10} for i in range(3)],
                citations=[{"title": "Invented Trial Report", "url": f"https://example.invalid/{number}"}],
                contradictory_evidence=[sentence], uncertainties=["Only one invented season was recorded."])


def small(ticket, number):
    return seal(ticket, findings=[number])


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def line(value, ending=b"\n"):
    return encode(value) + ending


def written(tmp_path, content, name="returns.jsonl"):
    """Bytes as they are, or returns with one on each line."""
    path = tmp_path / name
    path.write_bytes(content if isinstance(content, bytes) else b"".join(map(line, content)))
    return path


def expected_row(value, stamp=STAMP):
    """The stored row, worked out separately from the code under test."""
    return (f"RR-{digest(value)[:24]}", *(value[name] for name in COLUMNS[1:9]),
            *(json.dumps(value[name], ensure_ascii=False, sort_keys=True) for name in LISTS),
            digest(value), "NONE", stamp)


def stored_size(row):
    return sum(len(item.encode()) for item in row)


def returns(db):
    """Rows seen by a separate connection, oldest first."""
    with closing(sqlite3.connect(db)) as database:
        return database.execute(f"SELECT * FROM {TABLE} ORDER BY rowid").fetchall()


def put_rows(db, rows, **options):
    """Store rows as they are, without the product's checks."""
    with closing(sqlite3.connect(db, **options)) as database:
        database.execute("PRAGMA ignore_check_constraints=ON")
        database.executemany(f"INSERT INTO {TABLE} VALUES({','.join('?' * len(COLUMNS))})", rows)
        database.commit()


# --- running the import ----------------------------------------------------------------------

Result = namedtuple("Result", "code out error escaped")


def run(capsys, db, path):
    try:
        code, escaped = main([COMMAND, str(path), "--state-db", str(db)]), None
    except Exception as error:  # what a user would see as a traceback
        code, escaped = None, f"{type(error).__name__}: {str(error)[:200]}"
    captured = capsys.readouterr()
    return Result(code, captured.out, captured.err, escaped)


def added(before, values, stamp=STAMP):
    """The rows that importing these returns should add: one for each ID not stored yet."""
    rows, known = [], {row[0] for row in before}
    for row in (expected_row(value, stamp) for value in values):
        if row[0] not in known:
            known.add(row[0])
            rows.append(row)
    return rows


def succeeded(result, imported):
    assert result.escaped is None, f"traceback: {result.escaped}"
    assert (result.code, result.error) == (0, ""), (result.code, result.error[:300])
    assert json.loads(result.out) == {"imported": imported, "authority": "none"}


def accepted(capsys, db, path, values):
    before = returns(db)
    new = added(before, values)
    succeeded(run(capsys, db, path), len(new))
    assert returns(db) == [*before, *new]


def one_line(result):
    """Exit 3 on one plain line that repeats no evidence. Returns the line."""
    assert result.escaped is None, f"traceback: {result.escaped}"
    assert result.code == 3 and result.out == "", (result.code, result.out[:200])
    assert result.error.startswith("workbench failed closed: ") and result.error.count("\n") == 1
    assert "Traceback" not in result.error and MARKER not in result.error
    return result.error


def refused(capsys, db, path):
    before = every_row(db)
    result = run(capsys, db, path)
    assert every_row(db) == before
    return one_line(result)


def names_limit(message, kind):
    plain = message.replace(",", "").replace("_", "")
    for pattern in NAMED[kind]:
        assert re.search(pattern, plain, re.I), f"{kind} limit not named: {message[:300]}"


def names_import(message):
    assert re.search(r"research[ -](return|evidence|import)", message, re.I), f"import not named: {message[:300]}"


def names_line(message, number):
    assert re.search(rf"\bline {number}\b", message, re.I), f"line {number} not named: {message[:300]}"


@contextmanager
def watch_opens(monkeypatch):
    """Records each time the command opens the review database."""
    opens, original = [], cli.connect_review_batches
    with monkeypatch.context() as patch:
        patch.setattr(cli, "connect_review_batches", lambda path: opens.append(path) or original(path))
        yield opens


# --- fixtures that reach one limit -------------------------------------------------------------

ENDINGS = {"lf": b"\n", "crlf": b"\r\n", "cr": b"\r", "none": b""}


def at_limit(ticket, kind, offset=0):
    """(returns, file bytes) with one limit passed by ``offset`` and every other limit clear.

    For a limit on one line, that line is line 2. Line 1 is an ordinary return.
    """
    kind, _, form = kind.partition(" ")
    first = small(ticket, "first")
    if kind == "file":
        data = line(first)
        spare = FILE_LIMIT + offset - len(data)
        blank = b" " * 65_535 + b"\n"
        return [first], data + blank * (spare // len(blank)) + b" " * (spare % len(blank))
    if kind == "lines":
        values = [small(ticket, i) for i in range(LINES_LIMIT + offset)]
        return values, b"".join(map(line, values))
    if kind == "line":
        ending = ENDINGS[form or "lf"]
        value = seal(ticket, findings=[MARKER])
        long = encode(value)
        long += b" " * (LINE_LIMIT + offset - len(long) - len(ending)) + ending
        # Nothing can follow a line that has no ending.
        return [first, value], line(first) + long + (line(first) if ending else b"")
    if kind == "blank":
        ending = ENDINGS[form]
        blank = b" " * (LINE_LIMIT + offset - len(ending)) + ending
        return [first], line(first) + blank + (line(first) if ending else b"")
    if kind == "depth":
        inner = MARKER
        for level in range(DEPTH_LIMIT + offset - 2):  # the return and its list are two levels
            inner = [inner] if level % 2 else {"k": inner}
        value = seal(ticket, findings=[inner])
    elif kind == "values":
        value = seal(ticket, findings=[MARKER, []])
        value = seal(ticket, findings=[MARKER, [0] * (VALUE_LIMIT + offset - count(value)[0])])
    elif kind == "string":
        text, shown = string_of(STRING_LIMIT + offset, "ascii" if form in ("", "key") else form)
        value = seal(ticket, findings=[MARKER, {text: 1} if form == "key" else text])
        plain = seal(ticket, findings=[MARKER, {"HERE": 1} if form == "key" else "HERE"])
        plain["return_sha256"] = value["return_sha256"]
        return [first, value], line(first) + line(plain).replace(b"HERE", shown) + line(first)
    elif kind == "items":
        value = seal(ticket, **{form: [MARKER] + [0] * (ITEM_LIMIT + offset - 1)})
    else:
        raise KeyError(kind)
    return [first, value], line(first) + line(value) + line(first)


SCANNED = ["depth", "values", "string", "string escapes", "string two-byte", "string key"]
LINE_SIZES = [f"{kind} {ending}" for kind in ("line", "blank") for ending in ENDINGS]
EARLY = ["file", "lines", *LINE_SIZES, *SCANNED]
ITEMS = [f"items {name}" for name in LISTS]


def limit_named_by(kind):
    return {"blank": "line"}.get(kind.split()[0], kind.split()[0])


def check_isolated(data, kind, offset):
    """Only the named limit may be passed, whatever the code under test does."""
    lines = data.splitlines(keepends=True)  # for bytes: only LF, CRLF and CR
    full = [item for item in lines if item.decode().strip()]
    values = [json.loads(item) for item in full]
    strings = [m.end(1) - m.start(1) for item in full for m in re.finditer(rb'"((?:[^"\\]|\\.)*+)"', item)]
    found = {"file": len(data) - FILE_LIMIT, "line": max(map(len, lines)) - LINE_LIMIT,
             "lines": len(full) - LINES_LIMIT,
             "depth": max(count(value)[1] for value in values) - DEPTH_LIMIT,
             "values": max(count(value)[0] for value in values) - VALUE_LIMIT,
             "string": max(strings) - STRING_LIMIT,
             "items": max(len(value[name]) for value in values for name in LISTS) - ITEM_LIMIT,
             "stored": sum(stored_size(expected_row(value)) for value in values) - STORED_LIMIT}
    assert found.pop(limit_named_by(kind)) == offset
    assert all(other <= 0 for other in found.values()), found


# --- limits: one below, at, one over -----------------------------------------------------------

@pytest.mark.parametrize("offset", [-1, 0], ids=["below", "at"])
@pytest.mark.parametrize("kind", [*EARLY, *ITEMS])
def test_up_to_each_limit_is_accepted(desk, tmp_path, capsys, clock, kind, offset):
    db, ticket = desk
    values, data = at_limit(ticket, kind, offset)
    check_isolated(data, kind, offset)
    accepted(capsys, db, written(tmp_path, data), values)


@pytest.mark.parametrize("kind", [*EARLY, *ITEMS])
def test_one_over_each_limit_is_refused(desk, tmp_path, capsys, clock, kind):
    db, ticket = desk
    _, data = at_limit(ticket, kind, 1)
    check_isolated(data, kind, 1)
    error = refused(capsys, db, written(tmp_path, data))
    names_import(error)
    names_limit(error, limit_named_by(kind))
    if kind not in ("file", "lines"):
        names_line(error, 2)


def test_blank_lines_do_not_count_towards_the_thousand(desk, tmp_path, capsys, clock):
    db, ticket = desk
    values, _ = at_limit(ticket, "lines")
    blanks = [b"\n", b"  \t\r\n", "\N{NO-BREAK SPACE}\n".encode(), b"\r"]
    data = b"".join(blanks[i % 4] + line(value) for i, value in enumerate(values)) + b"\n" * 500
    accepted(capsys, db, written(tmp_path, data), values)


def test_repeated_lines_count_towards_the_thousand(desk, tmp_path, capsys):
    db, ticket = desk
    error = refused(capsys, db, written(tmp_path, line(small(ticket, 1)) * (LINES_LIMIT + 1)))
    names_limit(error, "lines")


def test_values_are_limited_on_each_line_not_across_the_file(desk, tmp_path, capsys, clock):
    db, ticket = desk
    values = [seal(ticket, findings=[i, [0] * 15_000]) for i in range(4)]
    accepted(capsys, db, written(tmp_path, values), values)


@pytest.mark.parametrize("question", [LONGEST, TOO_LONG], ids=["at the string limit", "over it"])
def test_a_very_long_question_is_held_to_the_string_limit(template, desk, tmp_path, capsys, clock, question):
    """A known incompatibility of the provisional string cap. It is not a final policy decision.

    Workbench accepts and exports a question of 131,072 characters. A return must repeat the question,
    so when that takes more than 256 KiB, the cap refuses a return that is accepted today. If
    the cap changes, change this test with it.
    """
    db, _ = desk
    value = typical(template[1][question])
    path = written(tmp_path, [value])
    if question == LONGEST:
        assert len(question.encode()) == STRING_LIMIT
        accepted(capsys, db, path, [value])
    else:
        error = refused(capsys, db, path)
        names_limit(error, "string")
        names_line(error, 1)


# --- the stored-byte budget ----------------------------------------------------------------------

def dense(ticket, number, pad, *, keyed=False, filler="a"):
    """A return full of numbers, which are written in 4 bytes and stored in 18.

    With keys, the colons grow by a byte too. ``pad`` is how many more bytes of text to store.
    """
    numbers = {f"{i:05}": 1e15 for i in range(19_900)} if keyed else [1e15] * 19_900
    width = len(filler.encode())
    return seal(ticket, findings=[number, numbers], uncertainties=[filler * (pad // width) + "a" * (pad % width)])


def dense_line(value):
    return line(value).replace(b"1000000000000000.0", b"1e15")


# The line that crosses, how many lines follow it, the text on each line, and whether numbers have keys.
# "earliest" is the earliest crossing found for these tests. It is not proved to be the earliest possible.
CROSSINGS = {"earliest": (27, 3, 42_000, True), "middle": (42, 41, 100, False), "final": (42, 0, 100, False)}


@lru_cache(maxsize=2)
def crossing(ticket_items, where, offset, filler="a"):
    """(returns, file bytes, line): the running total reaches the budget plus ``offset`` on that line."""
    ticket = dict(ticket_items)
    at, after, pad, keyed = CROSSINGS[where]
    values = [dense(ticket, i, pad, keyed=keyed) for i in range(at - 1)]
    total = sum(stored_size(expected_row(value)) for value in values)
    empty = stored_size(expected_row(dense(ticket, at, 0, keyed=keyed)))
    spare = STORED_LIMIT + offset - total - empty
    assert total <= STORED_LIMIT and 0 <= spare <= STRING_LIMIT, (total, spare)
    values.append(dense(ticket, at, spare, keyed=keyed, filler=filler))
    assert total + stored_size(expected_row(values[-1])) == STORED_LIMIT + offset
    data = b"".join(map(dense_line, values))
    rest = [small(ticket, f"after {i}") for i in range(after)]
    data += b"".join(map(line, rest))
    lines = data.splitlines(keepends=True)
    assert len(data) <= FILE_LIMIT and max(map(len, lines)) <= LINE_LIMIT and len(lines) == at + after
    assert all(count(value)[0] <= VALUE_LIMIT and count(value)[1] <= DEPTH_LIMIT for value in values)
    return values + rest, data, at


def crossing_at(ticket, *args):
    return crossing(tuple((k, v) for k, v in ticket.items() if isinstance(v, str)), *args)


@pytest.mark.parametrize("offset", [-1, 0], ids=["below", "at"])
@pytest.mark.parametrize("filler", ["a", ZHE, TREE], ids=["ascii", "two-byte", "four-byte"])
def test_up_to_the_stored_budget_is_accepted(desk, tmp_path, capsys, clock, filler, offset):
    """The bytes are read back from the database, so the count is of what was really stored."""
    db, ticket = desk
    values, data, _ = crossing_at(ticket, "final", offset, filler)
    before = returns(db)
    accepted(capsys, db, written(tmp_path, data), values)
    assert sum(map(stored_size, returns(db)[len(before):])) == STORED_LIMIT + offset


@pytest.mark.parametrize("where, filler", [("earliest", "a"), ("middle", "a"), ("final", "a"), ("final", ZHE),
                                           ("final", TREE)],
                         ids=["earliest shown", "middle", "final", "final two-byte", "final four-byte"])
def test_one_stored_byte_over_rolls_back_the_whole_file(desk, tmp_path, capsys, clock, where, filler):
    db, ticket = desk
    _, data, at = crossing_at(ticket, where, 1, filler)
    error = refused(capsys, db, written(tmp_path, data))
    names_import(error)
    names_limit(error, "stored")
    names_line(error, at)
    assert "nothing was imported" in error.casefold()


@pytest.mark.parametrize("where", CROSSINGS)
def test_the_budget_is_checked_before_the_insert_that_would_cross_it(desk, tmp_path, monkeypatch, clock, where):
    db, ticket = desk
    _, data, at = crossing_at(ticket, where, 1)
    before, path = returns(db), written(tmp_path, data)
    with faulty(monkeypatch) as fault:
        with closing(connect(db)) as database:
            with pytest.raises(ValueError):
                import_research_evidence_returns(database, path)
            assert not database.in_transaction
    assert fault.inserts == at - 1 and returns(db) == before


@pytest.mark.parametrize("kind", ["stored already", "repeated in the file"])
def test_repeats_count_towards_the_budget(desk, tmp_path, capsys, clock, kind):
    """Only a little would really be added, but the result must not depend on earlier imports."""
    db, ticket = desk
    values, data, at = crossing_at(ticket, "final", 1)
    if kind == "stored already":
        put_rows(db, [expected_row(value, EARLIER) for value in values[:-1]])
    else:
        same = dense(ticket, 0, 1_500)
        data = dense_line(same) * at
        assert (at - 1) * stored_size(expected_row(same)) <= STORED_LIMIT < at * stored_size(expected_row(same))
    error = refused(capsys, db, written(tmp_path, data))
    names_limit(error, "stored")
    names_line(error, at)


# --- early refusals: before parsing, and before the database is opened --------------------------

def test_a_large_file_is_refused_without_reading_it(desk, tmp_path, capsys):
    db, _ = desk
    path = written(tmp_path, b"\xff" * (64 * MIB))  # not text either, so reading it fails differently
    tracemalloc.start()
    try:
        error = refused(capsys, db, path)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    names_limit(error, "file")
    assert peak < 8 * MIB, f"{peak} bytes were allocated"


@pytest.mark.parametrize("kind, data", [
    ("depth", lambda: b"[" * 100_000 + b"]" * 100_000),
    ("depth", lambda: b"[" * 100_000),
    ("depth", lambda: b'{"k":' * 17 + b"1" + b"}" * 17),
    ("values", lambda: b"[" + b"[]," * 300_000 + b"[]]"),
    ("values", lambda: b"[" + b'"",' * 300_000 + b'""]'),
    ("values", lambda: b"[" + b"0," * 20_000 + b"0]"),
    ("string", lambda: b'["' + b"s" * 900_000 + b'"]'),
    ("string", lambda: b'["' + b"\\\\" * 400_000 + b'"]'),
], ids=["deep lists", "unclosed lists", "objects", "empty lists", "empty strings", "numbers", "string", "backslashes"])
def test_extreme_json_is_refused_before_any_line_is_parsed(desk, tmp_path, capsys, monkeypatch, kind, data):
    """The extreme line comes last, after a good one. Neither may be parsed."""
    db, ticket = desk
    path, parsed, original = written(tmp_path, line(typical(ticket)) + data()), [], json.loads
    with monkeypatch.context() as patch:
        patch.setattr(json, "loads", lambda *args, **kw: parsed.append(1) or original(*args, **kw))
        error = refused(capsys, db, path)
    names_limit(error, kind)
    names_line(error, 2)
    assert not parsed, "JSON was parsed before the file was refused"


EARLY_EXAMPLES = ["file", "lines", "line lf", "blank lf", "depth", "values", "string"]


@pytest.mark.parametrize("kind", EARLY_EXAMPLES)
def test_early_refusal_leaves_database_files_alone(desk, tmp_path, capsys, monkeypatch, kind):
    """Every file on disk is compared here, not only the rows."""
    db, ticket = desk
    path, before = written(tmp_path, at_limit(ticket, kind, 1)[1]), database_files(db)
    assert list(before) == ["state.db"]
    with watch_opens(monkeypatch) as opens:
        result = run(capsys, db, path)
    assert opens == [], "the database was opened"
    assert database_files(db) == before
    assert result.code == 3
    names_limit(result.error, limit_named_by(kind))


@pytest.mark.parametrize("kind", [*EARLY_EXAMPLES, "no such file"])
def test_early_refusal_creates_no_database(template, tmp_path, capsys, kind):
    path = tmp_path / "returns.jsonl"
    if kind != "no such file":
        written(tmp_path, at_limit(template[1][FIRST], kind, 1)[1])
    result = run(capsys, tmp_path / "new" / "state.db", path)
    assert not (tmp_path / "new").exists()
    assert result.code == 3


def test_an_early_limit_on_the_last_line_comes_before_other_problems(desk, tmp_path, capsys):
    db, ticket = desk
    wrong = {**typical(ticket), "return_sha256": "0" * 64}
    error = refused(capsys, db, written(tmp_path, line(wrong) + b"[" * 17 + b"]" * 17))
    names_limit(error, "depth")
    names_line(error, 2)


# --- validation: the order of the checks, and the line each names ------------------------------------

TEXT = ("ticket_id", "ticket_sha256", "source_id", "source_sha256", "question", "provider", "model",
        "completed_at", "return_sha256")
CHECKS = [({"extra": 1}, "fields do not match the frozen contract"),
          ({"contract_version": "v9"}, "Unsupported research evidence return contract"),
          ({"authority": "EXECUTE"}, "must have no authority"),
          *(({name: " "}, f"{name} must be non-empty text") for name in TEXT),
          *(({name: {}}, f"{name} must be a list") for name in LISTS),
          ({"ticket_id": "RQ-short"}, "ticket identifier is invalid"),
          ({"ticket_id": "RQ-" + "0" * 16}, "does not resolve to exactly one reviewed ticket"),
          *(({name: "other"}, f"{name} does not match its frozen ticket")
            for name in ("ticket_sha256", "source_id", "source_sha256", "question")),
          ({"return_sha256": "0" * 64}, "package hash is invalid")]


def failing_from(ticket, step):
    """A return that fails this check and every later one."""
    value = typical(ticket)
    for changes, _ in reversed(CHECKS[step:]):
        value.update(changes)
    return value


@pytest.mark.parametrize("step", range(len(CHECKS)), ids=[message for _, message in CHECKS])
def test_checks_run_in_the_same_order(desk, tmp_path, step):
    db, ticket = desk
    path = written(tmp_path, [failing_from(ticket, step)])
    with closing(connect(db)) as database, pytest.raises(ValueError, match=re.escape(CHECKS[step][1])):
        import_research_evidence_returns(database, path)


def test_the_first_bad_line_is_reported(desk, tmp_path):
    db, ticket = desk
    wrong = {**typical(ticket), "return_sha256": "0" * 64}
    for data, message in ((line(wrong) + b"{}x\n", "package hash"), (b"{}x\n" + line(wrong), "line 1 is not valid JSON")):
        with closing(connect(db)) as database, pytest.raises(ValueError, match=message):
            import_research_evidence_returns(database, written(tmp_path, data))


@pytest.mark.parametrize("step", range(len(CHECKS)), ids=[message for _, message in CHECKS])
def test_a_failed_check_names_the_line_and_says_nothing_was_imported(desk, tmp_path, capsys, step):
    db, ticket = desk
    data = line(typical(ticket), b"\r\n") + b"\r\n \n" + line(failing_from(ticket, step))
    error = refused(capsys, db, written(tmp_path, data))
    names_import(error)
    names_line(error, 4)
    assert CHECKS[step][1] in error and "nothing was imported" in error.casefold()


@pytest.mark.parametrize("start, number", [
    (b"", 1), (b"\n", 2), (b"\r\n", 2), (b"\r", 2), (b"\r\r\n\n", 4), (b" \n\t\r\n", 3),
    ("\N{NO-BREAK SPACE}\n\N{LINE SEPARATOR}\n\x0b\x0c\x1c\n".encode(), 4),
], ids=["first", "lf", "crlf", "cr", "mixed", "spaces", "other space characters"])
def test_line_numbers_count_physical_lines(desk, tmp_path, start, number):
    db, _ = desk
    with closing(connect(db)) as database:
        with pytest.raises(ValueError, match=rf"line {number} is not valid JSON"):
            import_research_evidence_returns(database, written(tmp_path, start + b"{}x\n"))


# --- what is accepted today stays accepted ----------------------------------------------------------

@pytest.mark.parametrize("ending", [b"\n", b"\r\n", b"\r"], ids=["lf", "crlf", "cr"])
@pytest.mark.parametrize("last", [True, False], ids=["final newline", "no final newline"])
def test_every_line_ending_works(desk, tmp_path, capsys, clock, ending, last):
    db, ticket = desk
    values = [typical(ticket, i) for i in range(3)]
    data = ending.join(map(encode, values)) + (ending if last else b"")
    accepted(capsys, db, written(tmp_path, data), values)


def test_mixed_endings_and_blank_lines_work(desk, tmp_path, capsys, clock):
    db, ticket = desk
    values = [typical(ticket, i) for i in range(4)]
    data = (b"\r\n\n" + line(values[0], b"\r") + line(values[1], b"\r\n") + b" \t\r"
            + "\N{NO-BREAK SPACE}\N{LINE SEPARATOR}\n".encode() + line(values[2]) + b"  " + encode(values[3]) + b"  ")
    accepted(capsys, db, written(tmp_path, data), values)


@pytest.mark.parametrize("character", ["\N{LINE SEPARATOR}", "\N{PARAGRAPH SEPARATOR}", "\x85", "\x7f"],
                         ids=["U+2028", "U+2029", "U+0085", "U+007F"])
def test_other_separators_inside_text_do_not_split_lines(desk, tmp_path, capsys, clock, character):
    db, ticket = desk
    values = [seal(ticket, findings=[f"a{character}b"], provider=f"c{character}d"), typical(ticket)]
    data = b"".join(map(line, values))
    assert character.encode() in data
    accepted(capsys, db, written(tmp_path, data), values)


@pytest.mark.parametrize("data", [b"", b"\n", b" \r\n\r\t"], ids=["empty", "one blank", "blanks"])
def test_a_file_with_no_returns_imports_nothing(desk, tmp_path, capsys, data):
    accepted(capsys, desk[0], written(tmp_path, data), [])


@pytest.mark.parametrize("text, stored", [
    ('[1e15]', '[1000000000000000.0]'), ('[1E2, -0.0, 1.50]', '[100.0, -0.0, 1.5]'),
    ('[12345678901234567890123]', '[12345678901234567890123]'), ('[1e999, -1e999, NaN]', '[Infinity, -Infinity, NaN]'),
    (r'["Ж\/\t\u001f"]', r'["Ж/\t\u001f"]'), (r'["🌳"]', f'["{TREE}"]'),
    ('[{"b":1,"a":{"d":2,"c":3}}]', '[{"a": {"c": 3, "d": 2}, "b": 1}]'), ('[{"a":1,"a":2}]', '[{"a": 2}]'),
    ('[null,true,"",{},[[]]]', '[null, true, "", {}, [[]]]'),
], ids=["exponent", "numbers", "long integer", "not finite", "escapes", "surrogate pair", "key order", "repeated key", "plain"])
@pytest.mark.parametrize("name", LISTS)
def test_values_are_read_and_stored_as_today(desk, tmp_path, capsys, clock, name, text, stored):
    db, ticket = desk
    value = seal(ticket, **{name: json.loads(text)})
    data = line({**value, name: "HERE"}).replace(b'"HERE"', text.encode())
    before = returns(db)
    succeeded(run(capsys, db, written(tmp_path, data)), 1)
    row = returns(db)[-1]
    assert len(returns(db)) == len(before) + 1 and row == expected_row(value)
    assert row[9 + LISTS.index(name)] == stored


def test_free_text_is_kept_as_written(desk, tmp_path, capsys, clock):
    """None of these three is checked beyond not being blank."""
    db, ticket = desk
    value = seal(ticket, provider=f"  {ZHE} ", model="\t?", completed_at="yesterday, about noon")
    accepted(capsys, db, written(tmp_path, [value]), [value])


def test_the_last_of_two_top_level_keys_still_wins(desk, tmp_path, capsys, clock):
    db, ticket = desk
    value = typical(ticket)
    accepted(capsys, db, written(tmp_path, b'{"authority":"EXECUTE","findings":7,' + line(value)[1:]), [value])


def test_layout_within_a_line_does_not_matter(desk, tmp_path, capsys, clock):
    db, ticket = desk
    value = seal(ticket, findings=[ZHE + TREE])
    accepted(capsys, db, written(tmp_path, b"\t" + json.dumps(value, separators=(" , ", " : ")).encode() + b" \n"), [value])


def test_returns_for_several_tickets_import_together(template, desk, tmp_path, capsys, clock):
    db, _ = desk
    values = [typical(template[1][question], i) for i, question in enumerate((FIRST, SECOND, FIRST))]
    accepted(capsys, db, written(tmp_path, values), values)


def test_a_ticket_still_counts_after_a_later_decision(template, desk, tmp_path, capsys, clock):
    db, ticket = desk
    source = next(source for source in template[2] if source[1] == ticket["source_id"])
    (tmp_path / "later.csv").write_bytes(encode_csv([make_row(source, review_note="later")]))
    with closing(connect(db)) as database:
        assert import_review_csv(database, tmp_path / "later.csv") == 1
    value = typical(ticket)
    accepted(capsys, db, written(tmp_path, [value]), [value])


def test_repeats_add_nothing_and_are_not_counted(desk, tmp_path, capsys, clock):
    db, ticket = desk
    first, second, third = (typical(ticket, i) for i in range(3))
    put_rows(db, [expected_row(first, EARLIER)])
    values = [second, first, second, third, third]
    path = written(tmp_path, values)
    accepted(capsys, db, path, values)  # two added, and the first keeps its earlier time
    before = returns(db)
    succeeded(run(capsys, db, path), 0)
    assert returns(db) == before


def test_a_file_shaped_like_the_real_ones_imports(desk, tmp_path, capsys, clock):
    """The real files found were at most 833 bytes, with one line."""
    db, ticket = desk
    value = seal(ticket, findings=["An invented finding. "])
    value = seal(ticket, findings=["An invented finding. " + "x" * (832 - len(encode(value)))])
    path = written(tmp_path, [value])
    assert path.stat().st_size == 833
    accepted(capsys, db, path, [value])


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "utf-32"])
def test_other_encodings_are_still_refused(desk, tmp_path, capsys, encoding):
    db, ticket = desk
    refused(capsys, db, written(tmp_path, line(typical(ticket)).decode().encode(encoding)))


@pytest.mark.parametrize("data", [b"{", b"{}x", b'{"a":1,}', b"\xff\xfe\xfd", b'{"a":"\t"}', b'{"a":"open', b"[1 2]",
                                  b"'a'", b"9" * 5_000, b"5", b"null", b'"text"', b"[]", b"[{}]", b"{}",
                                  b'{"a"\r:1}'],
                         ids=["unfinished", "extra", "trailing comma", "not utf-8", "raw tab", "open string", "no comma",
                              "single quotes", "huge integer", "number", "null", "string", "list", "list of objects",
                              "empty object", "cr between tokens"])
def test_a_bad_last_line_is_refused_and_nothing_is_kept(desk, tmp_path, capsys, data):
    db, ticket = desk
    refused(capsys, db, written(tmp_path, line(typical(ticket)) + data))


@pytest.mark.parametrize("name", ["findings", "provider", "ticket_id"])
def test_text_that_cannot_be_encoded_is_still_refused(desk, tmp_path, capsys, name):
    db, ticket = desk
    lone = b'"RQ-\\ud800aaaaaaaaaaaaaaa"'
    data = line({**typical(ticket), name: "HERE"}).replace(b'"HERE"', b"[" + lone + b"]" if name == "findings" else lone)
    refused(capsys, db, written(tmp_path, data))


# --- one transaction of its own ---------------------------------------------------------------------

@pytest.mark.parametrize("mode", MODES)
def test_success_is_committed_in_every_connection_mode(desk, tmp_path, clock, mode):
    db, ticket = desk
    values = [typical(ticket, i) for i in range(3)]
    before, path = returns(db), written(tmp_path, values)
    with closing(sqlite3.connect(db, **mode)) as database:
        assert import_research_evidence_returns(database, path) == 3
        assert not database.in_transaction
        assert returns(db) == [*before, *map(expected_row, values)]  # seen by another connection


MINE = "INSERT INTO archive_import_exclusions VALUES('mine','r','p',1,1,'OVER_SIZE_LIMIT',1,'now')"


def mine(db):
    with closing(sqlite3.connect(db)) as database:
        return database.execute("SELECT COUNT(*) FROM archive_import_exclusions WHERE exclusion_id='mine'").fetchone()[0]


@pytest.mark.parametrize("content", ["good", "bad", "empty"])
@pytest.mark.parametrize("ending", ["COMMIT", "ROLLBACK"])
@pytest.mark.parametrize("mode", [*MODES, pytest.param({"autocommit": False}, id="autocommit-false", marks=needs_312)])
def test_a_callers_open_transaction_is_refused_and_left_alone(desk, tmp_path, mode, ending, content):
    db, ticket = desk
    before = returns(db)
    path = written(tmp_path, {"good": [typical(ticket)], "bad": [failing_from(ticket, 2)], "empty": []}[content])
    with closing(sqlite3.connect(db, **mode)) as database:
        if not database.in_transaction:  # autocommit=False always has one open
            database.execute("BEGIN IMMEDIATE")
        database.execute(MINE)
        changes = database.total_changes
        with pytest.raises((ValueError, RuntimeError), match="(?i)transaction"):
            import_research_evidence_returns(database, path)
        assert database.in_transaction and database.total_changes == changes
        assert mine(db) == 0, "the caller's work was committed for them"
        database.execute(ending)
    assert mine(db) == (ending == "COMMIT") and returns(db) == before


def bad_line(ticket, kind):
    if kind == "bad JSON":
        return b"{}x\n"
    if kind == "too many items":
        return line(seal(ticket, citations=[0] * (ITEM_LIMIT + 1)))
    return line({"wrong hash": failing_from(ticket, len(CHECKS) - 1), "wrong field": failing_from(ticket, 0)}[kind])


@pytest.mark.parametrize("kind", ["bad JSON", "wrong field", "wrong hash", "too many items"])
@pytest.mark.parametrize("mode", MODES)
def test_a_late_bad_line_rolls_back_the_whole_file(desk, tmp_path, mode, kind):
    db, ticket = desk
    before = every_row(db)
    path = written(tmp_path, line(typical(ticket, 1)) + line(typical(ticket, 2)) + bad_line(ticket, kind))
    with closing(sqlite3.connect(db, **mode)) as database:
        with pytest.raises(ValueError):
            import_research_evidence_returns(database, path)
        assert not database.in_transaction, "the import left its transaction open"
        database.commit()  # a caller's later commit must not save part of the import
    assert every_row(db) == before


class Faulty(sqlite3.Connection):
    """Counts the inserts, and raises at one chosen point.

    a number  after SQLite has really run that insert, with the transaction still open
    commit    in place of the commit, which never runs; the transaction is still open
    """
    at = error = None
    inserts = 0

    def _finish(self, commit):
        if self.at == "commit" and self.in_transaction:
            raise self.error
        return commit()

    def execute(self, sql, *args):
        if sql.strip().rstrip(";").upper() in ("COMMIT", "END", "COMMIT TRANSACTION"):
            return self._finish(lambda: super(Faulty, self).execute(sql, *args))
        result = super().execute(sql, *args)
        if f"INTO {TABLE}" in sql:
            self.log.inserts += 1
            if self.at == self.log.inserts:
                raise self.error
        return result

    def commit(self):
        return self._finish(super().commit)


class Log:
    inserts = 0


@contextmanager
def faulty(monkeypatch, at=None, error=None):
    original, log = review_batches.connect_state, Log()

    def opened(path):
        original(path).close()  # keep the real path checks
        database = sqlite3.connect(path, factory=Faulty)
        database.at, database.error, database.log = at, error, log
        return database

    with monkeypatch.context() as patch:
        patch.setattr(review_batches, "connect_state", opened)
        yield log


def imports_whole_afterwards(db, path, values):
    with closing(connect(db)) as database:
        assert import_research_evidence_returns(database, path) == len(values)
    assert [row[:-1] for row in returns(db)[-len(values):]] == [expected_row(value)[:-1] for value in values]


@pytest.mark.parametrize("at", [1, 2, 3, "commit"])
@pytest.mark.parametrize("error", [sqlite3.OperationalError, KeyboardInterrupt], ids=["sqlite-error", "interrupt"])
def test_direct_failure_part_way_rolls_back_the_whole_file(desk, tmp_path, monkeypatch, at, error):
    """"commit" stands for a commit that has definitely not run, and for nothing else."""
    db, ticket = desk
    values = [typical(ticket, i) for i in range(3)]
    before, path = every_row(db), written(tmp_path, values)
    with faulty(monkeypatch, at, error("forced")):
        with closing(connect(db)) as database:
            with pytest.raises(error, match="forced"):
                import_research_evidence_returns(database, path)
            assert not database.in_transaction, "the import left its transaction open"
            database.at = None
            database.commit()
    assert every_row(db) == before
    imports_whole_afterwards(db, path, values)


def test_command_interrupted_part_way_rolls_back_the_whole_file(desk, tmp_path, capsys, monkeypatch):
    db, ticket = desk
    before, path = every_row(db), written(tmp_path, [typical(ticket, i) for i in range(3)])
    with faulty(monkeypatch, 2, KeyboardInterrupt()):
        with pytest.raises(KeyboardInterrupt):  # an interruption, not a refusal
            main([COMMAND, str(path), "--state-db", str(db)])
    assert "failed closed" not in capsys.readouterr().err
    assert every_row(db) == before


def block(db, kind, value=None):
    """Make SQLite itself refuse one insert, or refuse the commit."""
    with closing(sqlite3.connect(db)) as database:
        if kind == "insert":
            database.execute(f"CREATE TRIGGER forced BEFORE INSERT ON {TABLE} WHEN NEW.return_id='{expected_row(value)[0]}' "
                             "BEGIN SELECT RAISE(ABORT,'forced'); END")
        else:  # a broken reference that SQLite only checks when committing
            database.executescript(
                "CREATE TABLE forced_parent(id INTEGER PRIMARY KEY);"
                "CREATE TABLE forced_child(id INTEGER REFERENCES forced_parent(id) DEFERRABLE INITIALLY DEFERRED);"
                f"CREATE TRIGGER forced AFTER INSERT ON {TABLE} BEGIN INSERT INTO forced_child VALUES(1); END;")
        database.commit()


@pytest.mark.parametrize("position", [0, 1, 2], ids=["first", "middle", "last"])
@pytest.mark.parametrize("mode", MODES)
def test_an_insert_refused_by_sqlite_rolls_back_the_whole_file(desk, tmp_path, mode, position):
    db, ticket = desk
    values = [typical(ticket, i) for i in range(3)]
    block(db, "insert", values[position])
    before, path = returns(db), written(tmp_path, values)
    with closing(sqlite3.connect(db, **mode)) as database:
        with pytest.raises(sqlite3.IntegrityError, match="forced"):
            import_research_evidence_returns(database, path)
        assert not database.in_transaction, "the import left its transaction open"
        database.execute("BEGIN IMMEDIATE")  # the caller can carry on, and saves only its own work
        database.execute(MINE)
        database.execute("COMMIT")
    assert mine(db) == 1 and returns(db) == before


def test_a_commit_refused_by_sqlite_rolls_back_the_whole_file(desk, tmp_path):
    db, ticket = desk
    block(db, "commit")
    before, path = every_row(db), written(tmp_path, [typical(ticket, i) for i in range(3)])
    with closing(connect(db)) as database:
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"):
            import_research_evidence_returns(database, path)
        assert not database.in_transaction, "the import left its transaction open"
    assert every_row(db) == before


def test_a_full_database_leaves_nothing(desk, tmp_path):
    db, ticket = desk
    values = [seal(ticket, findings=[f"{i} " + "x" * 50_000]) for i in range(5)]
    before, path = every_row(db), written(tmp_path, values)
    with closing(connect(db)) as database:
        pages = database.execute("PRAGMA page_count").fetchone()[0]
        database.execute(f"PRAGMA max_page_count={pages + 20}")
        with pytest.raises(sqlite3.OperationalError, match="full"):
            import_research_evidence_returns(database, path)
        assert not database.in_transaction
    assert every_row(db) == before
    imports_whole_afterwards(db, path, values)


@pytest.mark.parametrize("kind, reason", [("insert", "forced"), ("commit", "FOREIGN KEY constraint failed")])
def test_sqlite_refusal_is_reported_plainly(desk, tmp_path, capsys, kind, reason):
    db, ticket = desk
    values = [typical(ticket, i) for i in range(3)]
    block(db, kind, values[1])
    error = refused(capsys, db, written(tmp_path, values))
    names_import(error)
    assert reason in error and "nothing was imported" in error.casefold()
    if kind == "insert":
        names_line(error, 2)


def test_a_file_that_is_not_a_database_is_reported_plainly(desk, tmp_path, capsys):
    db = tmp_path / "other.db"
    db.write_bytes(b"not a database, and long enough to be read as a header" * 40)
    db.chmod(0o600)
    before = db.read_bytes()
    result = run(capsys, db, written(tmp_path, [typical(desk[1])]))
    assert db.read_bytes() == before
    names_import(one_line(result))


# --- when the commit reports an error -----------------------------------------------------------------
#
# Owner's rules, 17 December 2026. Normal success, with the usual count, only when a fresh strictly
# read-only connection finds the whole batch in one read transaction. A new row must match all 16
# stored fields. Only a row that was there before may keep another import time. Otherwise: "nothing
# was imported by this attempt" when it certainly did not commit, or else "import outcome could not
# be confirmed." The write is never tried again.

NOT_CONFIRMED, NOT_IMPORTED = "import outcome could not be confirmed.", "nothing was imported"
NOT_BY_THIS_ATTEMPT = "nothing was imported by this attempt"


def deny_returns(action, table, *_):
    return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and table == TABLE else sqlite3.SQLITE_OK


def is_read(sql):
    return TABLE in sql and re.match(r"\s*(SELECT|WITH)\b", sql, re.I)


class Fault:
    """One commit fault (see Answering), what can be read after it, and every statement SQLite ran."""

    def __init__(self, kind, after="readable"):
        self.kind, self.after, self.fired, self.statements = kind, after, False, []
        self.reads, self.before_second_read = 0, None

    def limit(self, database):
        """SQLite itself refuses to read the table, on every connection or on all but fresh ones."""
        if self.after == "unreadable" or (self.after == "fresh only" and isinstance(database, Answering)):
            database.set_authorizer(deny_returns)

    def note(self, sql):
        self.statements.append(sql)

    def note_fresh(self, sql):
        """SQLite calls this just before it runs a statement, so before that statement reads anything."""
        self.statements.append(sql)
        if is_read(sql):
            self.reads += 1
            if self.reads == 2 and self.before_second_read:
                self.before_second_read()

    def writes(self):
        return [sql for sql in self.statements if TABLE in sql
                and re.match(r"\s*(INSERT|REPLACE|UPDATE|DELETE)\b", sql, re.I)]


@contextmanager
def commit_fault(monkeypatch, kind, after="readable"):
    """Every connection made inside is watched, whichever module opens it."""
    fault, original = Fault(kind, after), sqlite3.connect

    def opened(*args, **options):
        if fault.fired:
            if after == "unopenable":
                raise sqlite3.OperationalError("unable to open database file")
            database = original(*args, **options)
            fault.limit(database)
            database.set_trace_callback(fault.note_fresh)
        else:
            database = original(*args, **{**options, "factory": Answering})
            database.fault = fault
            database.set_trace_callback(fault.note)
        return database

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", opened)
        yield fault
    assert fault.fired, "the fault was never reached"


def failed(result):
    """An error on one line that names the import. Returns it in lower case."""
    message = one_line(result)
    names_import(message)
    return message.casefold()


# "n" returns are new. "o" returns are stored already, with an earlier import time.
BATCHES = {"all new": "n1 n2 n3", "all repeats": "o1 o2", "mixed": "n1 o1 n2 o2",
           "repeated in the file": "n1 n2 n1", "everything": "n1 o1 n1 o1 n2"}


def batch(db, ticket, name):
    """Stores the old returns. Gives the file's returns in order, and the new ones once each."""
    words = BATCHES[name].split()
    made = {word: typical(ticket, word) for word in sorted(words)}
    put_rows(db, [expected_row(value, EARLIER) for word, value in made.items() if word[0] == "o"])
    return [made[word] for word in words], [made[word] for word in dict.fromkeys(words) if word[0] == "n"]


def tried_once(fault, values):
    writes = fault.writes()
    assert len(writes) == len(values) and all(re.match(r"\s*INSERT\s+OR\s+IGNORE\b", sql, re.I) for sql in writes)


@pytest.mark.parametrize("after", ["readable", "fresh only"])
@pytest.mark.parametrize("name", BATCHES)
def test_a_confirmed_batch_is_a_normal_success(desk, tmp_path, capsys, monkeypatch, ticking, name, after):
    """The fault: SQLite commits, then the error arrives as if the answer had been lost.

    The clock moves between lines, so a return repeated in the file has its first line's time. "fresh
    only" stops the importing connection reading the rows, so only a new one can confirm them.
    Nothing is established about real disk faults, power loss or a killed process.
    """
    db, ticket = desk
    values, new = batch(db, ticket, name)
    before, path = returns(db), written(tmp_path, values)
    with commit_fault(monkeypatch, "lost", after) as fault:
        result = run(capsys, db, path)
    now = returns(db)
    assert now[:len(before)] == before  # the fault did what it says, and old times are kept
    assert [row[:-1] for row in now[len(before):]] == [expected_row(value)[:-1] for value in new]
    succeeded(result, len(new))
    tried_once(fault, values)


@pytest.mark.parametrize("after", ["unopenable", "unreadable"])
@pytest.mark.parametrize("name", BATCHES)
def test_a_batch_that_cannot_be_checked_is_not_confirmed(desk, tmp_path, capsys, monkeypatch, clock, name, after):
    db, ticket = desk
    values, _ = batch(db, ticket, name)
    path = written(tmp_path, values)
    with commit_fault(monkeypatch, "lost", after) as fault:
        result = run(capsys, db, path)
        with pytest.raises(sqlite3.DatabaseError, match="unable to open|prohibited"):
            returns(db)  # it really cannot be read at this point
    message = failed(result)
    assert NOT_CONFIRMED in message and NOT_IMPORTED not in message
    tried_once(fault, values)


@pytest.mark.parametrize("after", ["readable", "fresh only", "unopenable"])
@pytest.mark.parametrize("name", BATCHES)
def test_a_commit_that_did_not_run_speaks_only_for_this_attempt(desk, tmp_path, capsys, monkeypatch, clock, name, after):
    """The transaction is still open, so nothing was committed. Old rows may be stored all the same."""
    db, ticket = desk
    values, new = batch(db, ticket, name)
    before, path = returns(db), written(tmp_path, values)
    with commit_fault(monkeypatch, "refused", after) as fault:
        result = run(capsys, db, path)
    assert returns(db) == before
    tried_once(fault, values)
    if not new and after != "unopenable":
        succeeded(result, 0)  # every return is confirmed as stored already
        return
    message = failed(result)
    assert NOT_BY_THIS_ATTEMPT in message and NOT_CONFIRMED not in message


@pytest.mark.parametrize("kind", ["hidden", "ended"])
@pytest.mark.parametrize("name", [name for name in BATCHES if name != "all repeats"])
def test_a_batch_no_other_connection_can_see_is_not_a_success(desk, tmp_path, capsys, monkeypatch, clock, name, kind):
    """"hidden" catches a check made on the importing connection, which still sees its own rows.

    Neither leaves proof that the commit did not run, so neither may say that nothing was imported.
    """
    db, ticket = desk
    values, _ = batch(db, ticket, name)
    before, path = returns(db), written(tmp_path, values)
    with commit_fault(monkeypatch, kind) as fault:
        result = run(capsys, db, path)
    assert returns(db) == before
    message = failed(result)
    assert NOT_CONFIRMED in message and NOT_IMPORTED not in message
    tried_once(fault, values)


@pytest.mark.parametrize("problem", ["missing", "another import time"])
@pytest.mark.parametrize("name, position", [(name, i) for name, new in (
    ("all new", 3), ("mixed", 2), ("repeated in the file", 2), ("everything", 2)) for i in range(new)])
def test_one_unconfirmed_new_row_leaves_the_whole_batch_unconfirmed(desk, tmp_path, capsys, monkeypatch, clock, name,
                                                                    position, problem):
    """SQLite rolls the batch back. Someone else then stores it, exactly except for one new row.

    For a return repeated in the file, the later line is ignored by SQLite, but that does not make it
    a row that was there before.
    """
    db, ticket = desk
    values, new = batch(db, ticket, name)
    theirs = [expected_row(value) for value in new]
    if problem == "missing":
        del theirs[position]
    else:
        theirs[position] = (*theirs[position][:-1], "2026-12-17T23:59:59.000001Z")
    before, path, connect_now = returns(db), written(tmp_path, values), sqlite3.connect

    def someone_else():
        with closing(connect_now(db)) as database:
            database.executemany(f"INSERT INTO {TABLE} VALUES({','.join('?' * len(COLUMNS))})", theirs)
            database.commit()

    with commit_fault(monkeypatch, "ended") as fault, watch_after(monkeypatch, fault, someone_else) as opens:
        result = run(capsys, db, path)
    assert opens, "no fresh connection was used"
    assert returns(db) == [*before, *theirs]
    message = failed(result)
    assert NOT_CONFIRMED in message and NOT_IMPORTED not in message
    tried_once(fault, values)


def other(column, row):
    if column == "return_id":
        return "RR-" + "0" * 24
    if column.endswith("_json"):
        return '["other"]'
    return EARLIER if column == "imported_at" else f"other {row[COLUMNS.index(column)][:8]}"


@pytest.mark.parametrize("column", COLUMNS)
def test_a_new_row_must_match_all_sixteen_fields(desk, tmp_path, capsys, monkeypatch, clock, column):
    """The batch is committed. One field of the second row is then changed before it is read back."""
    db, ticket = desk
    values, new = batch(db, ticket, "mixed")
    row, path, connect_now = expected_row(new[1]), written(tmp_path, values), sqlite3.connect

    def change():
        with closing(connect_now(db)) as database:
            database.execute("PRAGMA ignore_check_constraints=ON")
            database.execute(f"DROP TRIGGER {TABLE}_no_update")
            assert database.execute(f"UPDATE {TABLE} SET {column}=? WHERE return_id=?",
                                    (other(column, row), row[0])).rowcount == 1
            database.commit()

    with commit_fault(monkeypatch, "lost") as fault, watch_after(monkeypatch, fault, change) as opens:
        result = run(capsys, db, path)
    assert opens, "no fresh connection was used"
    message = failed(result)
    assert NOT_CONFIRMED in message and NOT_IMPORTED not in message
    tried_once(fault, values)


@pytest.mark.parametrize("column", COLUMNS)
def test_a_repeat_may_differ_only_in_its_import_time(desk, tmp_path, capsys, monkeypatch, clock, column):
    """SQLite ignores the line because the ID or the hash is stored already. That proves no more."""
    db, ticket = desk
    values = [typical(ticket, 1), typical(ticket, 2)]
    old = list(expected_row(values[1], STAMP))
    old[COLUMNS.index(column)] = other(column, old)
    put_rows(db, [tuple(old)])
    before, path = returns(db), written(tmp_path, values)
    with commit_fault(monkeypatch, "lost") as fault:
        result = run(capsys, db, path)
    assert returns(db) == [*before, expected_row(values[0])]
    tried_once(fault, values)
    if column == "imported_at":
        succeeded(result, 1)
        return
    message = failed(result)
    assert NOT_CONFIRMED in message and NOT_IMPORTED not in message


def test_a_different_repeat_whose_commit_did_not_run_is_not_a_success(desk, tmp_path, capsys, monkeypatch, clock):
    """Same ID, other findings. Which of the two messages is used is not pinned."""
    db, ticket = desk
    value = typical(ticket)
    old = list(expected_row(value, EARLIER))
    old[COLUMNS.index("findings_json")] = '["other"]'
    put_rows(db, [tuple(old)])
    path = written(tmp_path, [value])
    with commit_fault(monkeypatch, "refused"):
        result = run(capsys, db, path)
    assert returns(db)[-1] == tuple(old)
    message = failed(result)
    assert (NOT_CONFIRMED in message) != (NOT_BY_THIS_ATTEMPT in message)


@pytest.mark.parametrize("first", [0, 1])
def test_the_batch_is_confirmed_in_one_read_transaction(desk, tmp_path, capsys, monkeypatch, clock, first):
    """The batch is rolled back. Someone else stores one exact row before the check, and the other during it.

    At no moment before the check began was the whole batch stored. Reading the rows in separate
    transactions would join two different moments and call that a success. Both orders are tried,
    because the rows may be read in either.
    """
    db, ticket = desk
    values = [typical(ticket, i) for i in range(2)]
    rows, connect_now = [expected_row(value) for value in values], sqlite3.connect
    before, path = returns(db), written(tmp_path, values)

    def store(row):
        with closing(connect_now(db)) as database:
            database.execute(f"INSERT INTO {TABLE} VALUES({','.join('?' * len(COLUMNS))})", row)
            database.commit()

    with commit_fault(monkeypatch, "ended") as fault:
        fault.before_second_read = lambda: store(rows[1 - first])
        with watch_after(monkeypatch, fault, lambda: store(rows[first])):
            result = run(capsys, db, path)
    assert fault.reads, "nothing was read back"
    assert returns(db) == [*before, rows[first], *([rows[1 - first]] if fault.reads > 1 else [])]
    message = failed(result)
    assert NOT_CONFIRMED in message and NOT_IMPORTED not in message


@pytest.mark.parametrize("name", BATCHES)
def test_confirmation_never_falls_back_to_an_ordinary_open(desk, tmp_path, capsys, monkeypatch, clock, name):
    """Only the read-only open fails. An ordinary one would work and would find the whole batch."""
    db, ticket = desk
    values, _ = batch(db, ticket, name)
    path = written(tmp_path, values)
    with commit_fault(monkeypatch, "lost") as fault, watch_after(monkeypatch, fault, refuse_read_only=True) as opens:
        result = run(capsys, db, path)
    assert opens and set(opens) == {"read-only"}, opens
    message = failed(result)
    assert NOT_CONFIRMED in message and NOT_IMPORTED not in message
    tried_once(fault, values)


@pytest.mark.parametrize("name", BATCHES)
def test_a_confirmed_batch_was_read_only_through_read_only_opens(desk, tmp_path, capsys, monkeypatch, clock, name):
    db, ticket = desk
    values, new = batch(db, ticket, name)
    path = written(tmp_path, values)
    with commit_fault(monkeypatch, "lost") as fault, watch_after(monkeypatch, fault) as opens:
        result = run(capsys, db, path)
    assert opens and set(opens) == {"read-only"}, opens
    succeeded(result, len(new))


# --- a real process, and paths ----------------------------------------------------------------------

def child(db, path):
    environment = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, sys.path)))
    return subprocess.run([sys.executable, "-B", "-m", "sovereign_workbench.cli", COMMAND, str(path),
                           "--state-db", str(db)], env=environment, capture_output=True, text=True,
                          encoding="utf-8", timeout=60)


def test_a_real_process_refuses_on_one_line(desk, tmp_path):
    db, ticket = desk
    done = child(db, written(tmp_path, line(typical(ticket)) + b"[" * 100_000))
    assert "Traceback" not in done.stderr, done.stderr[-300:]
    assert done.returncode == 3 and done.stdout == "" and done.stderr.count("\n") == 1
    names_limit(done.stderr, "depth")


def test_a_real_process_imports(desk, tmp_path):
    db, ticket = desk
    values = [typical(ticket, i) for i in range(2)]
    done = child(db, written(tmp_path, values))
    assert (done.returncode, done.stderr) == (0, "") and json.loads(done.stdout)["imported"] == 2
    assert [row[:-1] for row in returns(db)[-2:]] == [expected_row(value)[:-1] for value in values]


@pytest.mark.parametrize("given", ["r.jsonl", "./r.jsonl", "../r.jsonl", "folder/../r.jsonl",
                                   "../here/folder/../../here/r.jsonl",
                                   "with space/r\N{LATIN SMALL LETTER E WITH ACUTE}turns.jsonl"],
                         ids=["plain", "dot", "parent", "folder-parent", "several-parents", "space-unicode"])
def test_ordinary_relative_paths_work(desk, tmp_path, monkeypatch, capsys, clock, given):
    db, ticket = desk
    here, value = tmp_path / "here", typical(ticket)
    for folder in (here / "folder", here / "with space"):
        folder.mkdir(parents=True)
    Path(os.path.normpath(here / given)).write_bytes(line(value))
    monkeypatch.chdir(here)
    accepted(capsys, db, given.replace("/", os.sep), [value])


@pytest.mark.parametrize("given", ["link/r.jsonl", "link/../r.jsonl", "link/inner/../r.jsonl"],
                         ids=["parent", "before-dotdot", "above-dotdot"])
def test_linked_folders_are_refused(desk, tmp_path, monkeypatch, capsys, given):
    db, ticket = desk
    here, elsewhere = tmp_path / "here", tmp_path / "other"
    here.mkdir()
    (elsewhere / "real" / "inner").mkdir(parents=True)
    for folder in (here, elsewhere, elsewhere / "real"):
        written(folder, [typical(ticket)], "r.jsonl")
    link_folder(here / "link", elsewhere / "real")
    monkeypatch.chdir(here)
    refused(capsys, db, given.replace("/", os.sep))


def test_linked_file_is_refused(desk, tmp_path, capsys):
    db, ticket = desk
    try:
        (tmp_path / "link.jsonl").symlink_to(written(tmp_path, [typical(ticket)]))
    except OSError:
        pytest.skip("this account cannot create file symlinks")
    refused(capsys, db, tmp_path / "link.jsonl")


def test_folder_is_refused(desk, tmp_path, capsys):
    (tmp_path / "folder").mkdir()
    refused(capsys, desk[0], tmp_path / "folder")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO needs POSIX")
def test_fifo_is_refused_promptly(desk, tmp_path):
    os.mkfifo(tmp_path / "pipe.jsonl")
    try:
        done = child(desk[0], tmp_path / "pipe.jsonl")
    except subprocess.TimeoutExpired:
        pytest.fail("the import waited on the pipe")
    assert done.returncode == 3 and "Traceback" not in done.stderr


def test_file_that_grows_while_being_read_is_refused(desk, tmp_path, capsys, monkeypatch):
    db, ticket = desk
    path, original = written(tmp_path, [typical(ticket)]), guarded_io._open_regular

    @contextmanager
    def growing(target, limit):
        with original(target, limit) as opened:
            with path.open("ab") as stream:
                stream.write(b" ")
            yield opened

    monkeypatch.setattr(guarded_io, "_open_regular", growing)
    refused(capsys, db, path)
