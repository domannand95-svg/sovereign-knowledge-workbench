"""Workbench #5, family-evidence import only (design contract v0.2, SHA-256 c26bf559...).

Written before the fix, so many of these fail at dc8099b. The caps are provisional test values:
passing shows that a limit works, not that its value is right. Every fixture is invented. Nothing
here measures or approves a memory or disk budget.

Nesting, value count and string size are limits on the file's text, checked before any JSON value
exists, so they are tested through the command. Contract v0.2 sets nothing for a Python caller who
passes data that is already parsed; only the item and stored-byte limits are tested there.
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
from pathlib import Path

import pytest

from sovereign_workbench import cli, family_review, guarded_io, review_batches
from sovereign_workbench.cli import main
from sovereign_workbench.family_review import (build_family_proposals, generate_research_tickets,
                                               import_evidence_return)
from sovereign_workbench.review_batches import connect
from test_bounded_review_csv import database_files, every_row, link_folder
from test_family_review import _setup
from test_review_csv_corrections import MODES, needs_312

KIB, MIB = 1024, 1024 * 1024
FILE_LIMIT, DEPTH_LIMIT, VALUE_LIMIT, STRING_LIMIT = MIB, 16, 20_000, 256 * KIB
ITEM_LIMIT, STORED_LIMIT = 1_000, 2 * MIB
LISTS = ("findings", "citations", "uncertainties")
COMMAND = "archive-family-evidence-import"
TABLE = "archive_family_evidence_returns"
TREE = "\N{DECIDUOUS TREE}"  # four bytes in UTF-8, twelve as stored
ZHE = "\N{CYRILLIC CAPITAL LETTER ZHE}"  # two bytes in UTF-8, six as stored
STAMP = "2026-12-17T01:02:03.456789Z"
SHORT_STAMP = "2026-12-17T01:02:03Z"  # what _now() gives when the microseconds are zero
MARKER = "PRIVATE-EVIDENCE-TEXT"
# The limit in words, and its value.
NAMED = {"file": (r"\bfile\b", r"\b1048576\b|\b1 ?MiB\b"), "depth": (r"nest", r"\b16\b"),
         "values": (r"values?\b", r"\b20000\b"), "string": (r"string", r"\b262144\b|\b256 ?KiB\b"),
         "items": (r"items?\b|entries", r"\b1000\b"), "stored": (r"stor", r"\b2097152\b|\b2 ?MiB\b")}


# --- a database with one ticket, and returns for it ------------------------------------------

@pytest.fixture(scope="session")
def template(tmp_path_factory):
    """One invented family with a ticket, and one return already imported."""
    base = tmp_path_factory.mktemp("family")
    with closing(_setup(base)) as database:
        build_family_proposals(database)
        family_id = database.execute("SELECT family_id FROM archive_document_families").fetchone()[0]
        ticket = generate_research_tickets(database, family_id)[0]
        import_evidence_return(database, seal(ticket, findings=["earlier"]))
    assert [item.name for item in base.glob("state.db*")] == ["state.db"]
    return base / "state.db", ticket


@pytest.fixture
def family(template, tmp_path):
    source, ticket = template
    shutil.copyfile(source, tmp_path / "state.db")
    return tmp_path / "state.db", ticket


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(family_review, "_now", lambda: STAMP)


def digest(value):
    body = {key: item for key, item in value.items() if key != "return_sha256"}
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def seal(ticket, **changes):
    """A return for the ticket with a correct hash, whatever its fields hold."""
    value = {"contract_version": "sovereign.workbench.family-evidence-return.v1",
             "ticket_id": ticket["ticket_id"], "ticket_sha256": ticket["ticket_sha256"],
             "findings": [], "citations": [], "uncertainties": [], "authority": "NONE", **changes}
    return {**value, "return_sha256": digest(value)}


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def written(tmp_path, value, name="return.json"):
    path = tmp_path / name
    path.write_bytes(value if isinstance(value, bytes) else encode(value))
    return path


def expected_row(value, stamp=STAMP):
    """The stored row, worked out separately from the code under test."""
    return (f"FER-{digest(value)[:24]}", value["ticket_id"], value["ticket_sha256"],
            *(json.dumps(value[name], sort_keys=True) for name in LISTS), digest(value), "NONE", stamp)


def stored_size(row):
    return sum(len(item.encode()) for item in row)


def returns(db):
    """Rows seen by a separate connection, oldest first."""
    with closing(sqlite3.connect(db)) as database:
        return database.execute(f"SELECT * FROM {TABLE} ORDER BY rowid").fetchall()


# --- invented returns of three kinds ---------------------------------------------------------

def finding(i, text):
    return {"claim": f"Claim {i}", "finding": text, "stance": ("SUPPORTS", "CONTRADICTS", "UNCLEAR")[i % 3],
            "confidence": (i % 10) / 10, "citation": i}


def citation(i, title, quote):
    return {"id": i, "title": title, "locator": f"p. {i + 1}", "url": f"https://example.invalid/{i}",
            "retrieved": "2026-12-01", "quote": quote}


def typical(ticket):
    sentence = "The invented trial beds warmed more slowly when the compost layer was deeper. "
    return seal(ticket, findings=[finding(i, sentence * 4) for i in range(5)],
                citations=[citation(i, f"Invented Trial Report {i}", sentence * 2) for i in range(8)],
                uncertainties=["The invented sample is small.", "Only one season was recorded."])


def large(ticket):
    sentence = "An invented observation from plot {} disagrees with the earlier invented table. "
    return seal(ticket, findings=[finding(i, sentence.format(i) * 10) for i in range(300)],
                citations=[citation(i, f"Invented Source {i}", sentence.format(i) * 5) for i in range(700)],
                uncertainties=[sentence.format(i) for i in range(200)])


SCRIPTS = {"Russian": "Вымышленный опыт не подтвердил первоначальный вывод. ",
           "Japanese": "架空の試験では最初の結論は確認されませんでした。",
           "Arabic": "لم تؤكد التجربة الخيالية الاستنتاج الأول. ",
           "French": "L\N{RIGHT SINGLE QUOTATION MARK}essai imaginaire n\N{RIGHT SINGLE QUOTATION MARK}a pas confirmé la thèse. ",
           "Symbols": TREE + "\N{SNOWFLAKE}e\N{COMBINING ACUTE ACCENT} "}


def multilingual(ticket):
    names = list(SCRIPTS)
    return seal(ticket, findings=[finding(i, SCRIPTS[names[i % 5]] * 12) for i in range(60)],
                citations=[citation(i, names[i % 5], SCRIPTS[names[i % 5]] * 8) for i in range(120)],
                uncertainties=list(SCRIPTS.values()))


# --- running the import ----------------------------------------------------------------------

Result = namedtuple("Result", "code out error escaped")


def run(capsys, db, path):
    try:
        code, escaped = main([COMMAND, str(path), "--state-db", str(db)]), None
    except Exception as error:  # what a user would see as a traceback
        code, escaped = None, f"{type(error).__name__}: {str(error)[:200]}"
    captured = capsys.readouterr()
    return Result(code, captured.out, captured.err, escaped)


def accepted(capsys, db, path, value, stamp=STAMP):
    before = returns(db)
    result = run(capsys, db, path)
    assert result.escaped is None and result.code == 0, (result.escaped, result.error[:300])
    row = expected_row(value, stamp)
    assert json.loads(result.out) == {"return_id": row[0], "authority": "none"}
    assert returns(db) == [*before, row]
    return row


def refused(capsys, db, path):
    """Exit 3 on one plain line, with no row added or changed. Returns the line."""
    before = every_row(db) if db.exists() else None
    result = run(capsys, db, path)
    assert result.escaped is None, f"traceback: {result.escaped}"
    assert result.code == 3 and result.out == "", (result.code, result.out[:200])
    assert result.error.startswith("workbench failed closed: ") and result.error.count("\n") == 1
    assert "Traceback" not in result.error and MARKER not in result.error
    if before is not None:
        assert every_row(db) == before
    return result.error


def names_limit(message, kind):
    plain = message.replace(",", "").replace("_", "")
    for pattern in NAMED[kind]:
        assert re.search(pattern, plain, re.I), f"{kind} limit not named: {message[:300]}"


def names_import(message):
    assert re.search(r"family[ -]evidence", message, re.I), f"import not named: {message[:300]}"


@contextmanager
def watch_opens(monkeypatch):
    """Records each time the command opens the review database."""
    opens, original = [], cli.connect_review_batches
    with monkeypatch.context() as patch:
        patch.setattr(cli, "connect_review_batches", lambda path: opens.append(path) or original(path))
        yield opens


# --- fixtures that reach one limit -------------------------------------------------------------

def count(value):
    """(values, nesting) as the contract counts them: object keys are not values."""
    if not isinstance(value, (dict, list)):
        return 1, 0
    inner = [count(item) for item in (value.values() if isinstance(value, dict) else value)]
    return 1 + sum(n for n, _ in inner), 1 + max((d for _, d in inner), default=0)


def string_of(size, form):
    """A string and how it is written, taking exactly ``size`` bytes between the quotes."""
    if form == "escapes":
        units, rest = divmod(size, 6)
        return "A" * units + "a" * rest, b"\\u0041" * units + b"a" * rest
    units, rest = divmod(size, 2) if form == "two-byte" else (0, size)
    text = ZHE * units + "a" * rest
    return text, text.encode()


def storing(ticket, total, character=ZHE, stamp=STAMP):
    """A return whose stored row is exactly ``total`` bytes, in a file well under 1 MiB."""
    full = "".join([character] * (STRING_LIMIT // len(character.encode())))
    value = seal(ticket, findings=[full, full, full[:len(full) // 2 - 1]], uncertainties=[""])
    spare = total - stored_size(expected_row(value, stamp))
    assert 0 <= spare <= STRING_LIMIT
    value = seal(ticket, findings=value["findings"], uncertainties=["a" * spare])
    assert stored_size(expected_row(value, stamp)) == total
    return value


def at_limit(ticket, kind, offset=0):
    """(value, file bytes) with one limit passed by ``offset`` and every other limit clear."""
    if kind == "file":
        value = seal(ticket, findings=[MARKER])
        data = encode(value)
        return value, data + b" " * (FILE_LIMIT + offset - len(data))
    if kind == "depth":
        inner = MARKER
        for level in range(DEPTH_LIMIT + offset - 2):  # the return and its list are two levels
            inner = [inner] if level % 2 else {"k": inner}
        value = seal(ticket, findings=[inner])
    elif kind == "values":
        value = seal(ticket, findings=[MARKER, []])
        zeros = VALUE_LIMIT + offset - count(value)[0]
        value = seal(ticket, findings=[MARKER, [0] * zeros])
    elif kind.startswith("string"):
        form = kind.partition(" ")[2] or "ascii"
        text, shown = string_of(STRING_LIMIT + offset, "ascii" if form == "key" else form)
        item = {text: 1} if form == "key" else text
        value = seal(ticket, findings=[MARKER, item])
        plain = seal(ticket, findings=[MARKER, {"HERE": 1} if form == "key" else "HERE"])
        plain["return_sha256"] = value["return_sha256"]
        return value, encode(plain).replace(b"HERE", shown)
    elif kind.startswith("items"):
        name = kind.partition(" ")[2]
        value = seal(ticket, **{name: [MARKER] + [0] * (ITEM_LIMIT + offset - 1)})
    elif kind == "stored":
        value = storing(ticket, STORED_LIMIT + offset)
    else:
        raise KeyError(kind)
    return value, encode(value)


EARLY = ["file", "depth", "values", "string", "string escapes", "string two-byte", "string key",
         *(f"items {name}" for name in LISTS)]


def check_isolated(value, data, kind, offset):
    """Only the named limit may be passed, whatever the code under test does."""
    values, depth = count(value)
    strings = [m.end(1) - m.start(1) for m in re.finditer(rb'"((?:[^"\\]|\\.)*+)"', data)]
    found = {"file": len(data) - FILE_LIMIT, "depth": depth - DEPTH_LIMIT, "values": values - VALUE_LIMIT,
             "string": max(strings) - STRING_LIMIT,
             "items": max(len(value[name]) for name in LISTS) - ITEM_LIMIT,
             "stored": stored_size(expected_row(value)) - STORED_LIMIT}
    assert found.pop(kind.split()[0]) == offset
    assert all(other <= 0 for other in found.values()), found


# --- limits: one below, at, one over -----------------------------------------------------------

@pytest.mark.parametrize("offset", [-1, 0], ids=["below", "at"])
@pytest.mark.parametrize("kind", [*EARLY, "stored"])
def test_up_to_each_limit_is_accepted(family, tmp_path, capsys, clock, kind, offset):
    db, ticket = family
    value, data = at_limit(ticket, kind, offset)
    check_isolated(value, data, kind, offset)
    accepted(capsys, db, written(tmp_path, data), value)


@pytest.mark.parametrize("kind", [*EARLY, "stored"])
def test_one_over_each_limit_is_refused(family, tmp_path, capsys, clock, kind):
    db, ticket = family
    value, data = at_limit(ticket, kind, 1)
    check_isolated(value, data, kind, 1)
    names_limit(refused(capsys, db, written(tmp_path, data)), kind.split()[0])


def test_only_lists_have_an_item_limit(family, tmp_path, capsys, clock):
    db, ticket = family
    value = seal(ticket, findings={str(i): i for i in range(ITEM_LIMIT + 1)}, citations="c" * 2000,
                 uncertainties=[[0] * (ITEM_LIMIT + 1)])
    accepted(capsys, db, written(tmp_path, value), value)


# --- early refusals: before parsing, and before the database is opened --------------------------

def test_a_large_file_is_refused_without_reading_it(family, tmp_path, capsys):
    db, _ = family
    path = written(tmp_path, b"\xff" * (32 * MIB))  # not text either, so reading it fails differently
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
def test_extreme_json_is_refused_before_it_is_parsed(family, tmp_path, capsys, monkeypatch, kind, data):
    db, _ = family
    path, parsed, original = written(tmp_path, data()), [], json.loads
    with monkeypatch.context() as patch:
        patch.setattr(json, "loads", lambda *args, **kw: parsed.append(1) or original(*args, **kw))
        error = refused(capsys, db, path)
    names_limit(error, kind)
    assert not parsed, "the JSON was parsed before it was refused"


@pytest.mark.parametrize("kind", ["file", "depth", "values", "string", "items findings"])
def test_early_refusal_leaves_database_files_alone(family, tmp_path, capsys, monkeypatch, kind):
    """Every file on disk is compared here, not only the rows."""
    db, ticket = family
    path = written(tmp_path, at_limit(ticket, kind, 1)[1])
    before = database_files(db)
    assert list(before) == ["state.db"]
    with watch_opens(monkeypatch) as opens:
        result = run(capsys, db, path)
    assert opens == [], "the database was opened"
    assert database_files(db) == before
    assert result.code == 3
    names_limit(result.error, kind.split()[0])


@pytest.mark.parametrize("kind", ["file", "depth", "values", "string", "items findings"])
def test_early_refusal_creates_no_database(template, tmp_path, capsys, kind):
    path = written(tmp_path, at_limit(template[1], kind, 1)[1])
    result = run(capsys, tmp_path / "new" / "state.db", path)
    assert [item.name for item in tmp_path.iterdir()] == ["return.json"]
    assert result.code == 3


def test_the_item_limit_comes_before_the_ticket_lookup(family, tmp_path, capsys):
    db, ticket = family
    value = seal({"ticket_id": "FRT-unknown", "ticket_sha256": "0" * 64}, citations=[0] * (ITEM_LIMIT + 1))
    names_limit(refused(capsys, db, written(tmp_path, value)), "items")


# --- checks that need an open database ----------------------------------------------------------

WRONG = {"ticket_id": "FRT-unknown", "ticket_sha256": "0" * 64}


def late(ticket, kind):
    """A return that passes every early check, and the reason it is then refused."""
    if kind == "unknown ticket":
        return seal(WRONG), "ticket hash mismatch"
    if kind == "wrong ticket hash":
        return seal({**ticket, "ticket_sha256": "0" * 64}), "ticket hash mismatch"
    if kind == "wrong ticket and return hash":
        return {**seal(WRONG), "return_sha256": "0" * 64}, "ticket hash mismatch"
    if kind == "wrong return hash":
        return {**seal(ticket), "return_sha256": "0" * 64}, "return hash mismatch"
    if kind == "changed after hashing":
        return {**seal(ticket), "findings": ["changed"]}, "return hash mismatch"
    raise KeyError(kind)


LATE = ["unknown ticket", "wrong ticket hash", "wrong ticket and return hash", "wrong return hash",
        "changed after hashing"]


@pytest.mark.parametrize("kind", LATE)
def test_ticket_is_checked_then_the_return_hash_with_the_database_open(family, tmp_path, capsys, monkeypatch, kind):
    """Only rows are compared. Opening the database may change its files, so that is not claimed."""
    db, ticket = family
    value, reason = late(ticket, kind)
    with watch_opens(monkeypatch) as opens:
        error = refused(capsys, db, written(tmp_path, value))
    assert reason in error and len(opens) == 1


@pytest.mark.parametrize("change", [{"authority": "ADMIN"}, {"authority": None}, {"extra": 1}, "missing"],
                         ids=["authority", "null authority", "extra field", "missing field"])
def test_fields_are_checked_before_the_ticket(family, tmp_path, capsys, change):
    """Whether this check needs the database open is not asserted: the contract does not say."""
    db, _ = family
    value = seal(WRONG, **(change if isinstance(change, dict) else {}))
    if change == "missing":
        del value["citations"]
    assert "Invalid non-authoritative family evidence return" in refused(capsys, db, written(tmp_path, value))


@pytest.mark.parametrize("kind", [*LATE, "stored"])
def test_a_refusal_after_opening_says_nothing_was_imported(family, tmp_path, capsys, clock, kind):
    db, ticket = family
    value = at_limit(ticket, "stored", 1)[0] if kind == "stored" else late(ticket, kind)[0]
    error = refused(capsys, db, written(tmp_path, value))
    names_import(error)
    assert "nothing was imported" in error.casefold()


# --- the stored-bytes budget --------------------------------------------------------------------

@pytest.mark.parametrize("stamp", [STAMP, SHORT_STAMP], ids=["27-character time", "20-character time"])
@pytest.mark.parametrize("character", [ZHE, TREE], ids=["two-byte", "four-byte"])
def test_counted_bytes_are_the_bytes_stored(family, tmp_path, capsys, monkeypatch, character, stamp):
    db, ticket = family
    monkeypatch.setattr(family_review, "_now", lambda: stamp)
    exact, over = (storing(ticket, STORED_LIMIT + extra, character, stamp) for extra in (0, 1))
    assert len(encode(over)) < FILE_LIMIT
    accepted(capsys, db, written(tmp_path, exact), exact, stamp)
    with closing(sqlite3.connect(db)) as database:
        columns = [row[1] for row in database.execute(f"PRAGMA table_info({TABLE})")]
        assert len(columns) == 9
        read_back = database.execute(
            f"SELECT {'+'.join(f'length(CAST({name} AS BLOB))' for name in columns)} FROM {TABLE} "
            "ORDER BY rowid DESC LIMIT 1").fetchone()[0]
    assert read_back == STORED_LIMIT
    names_limit(refused(capsys, db, written(tmp_path, over)), "stored")


def test_numbers_and_separators_count_as_stored(family, tmp_path, capsys, clock):
    """1e15 takes 4 bytes in the file and 18 in the database."""
    db, ticket = family
    numbers = [1e15] * 15_000
    data_length = len(json.dumps(numbers)) + 2  # inside one more list
    filler = [ZHE * (STRING_LIMIT // 2)] * 2
    value = seal(ticket, findings=[numbers], citations=filler, uncertainties=[""])
    spare = STORED_LIMIT + 1 - stored_size(expected_row(value))
    assert data_length == 300_002 and 0 < spare <= STRING_LIMIT
    for extra in (1, 0):
        value = seal(ticket, findings=[numbers], citations=filler, uncertainties=["a" * (spare - 1 + extra)])
        data = encode(value).replace(b"1000000000000000.0", b"1e15")
        path = written(tmp_path, data)
        if extra:
            check_isolated(value, data, "stored", 1)
            names_limit(refused(capsys, db, path), "stored")
        else:
            accepted(capsys, db, path, value)


def put_row(db, row):
    with closing(sqlite3.connect(db)) as database:
        database.execute("PRAGMA foreign_keys=ON")
        database.execute(f"INSERT INTO {TABLE} VALUES({','.join('?' * len(row))})", row)
        database.commit()


@pytest.mark.parametrize("route", ["command", "direct"])
def test_a_repeat_over_the_budget_is_refused_and_the_old_row_kept(family, tmp_path, capsys, clock, route):
    """The old row is put there with SQL, as an import before this limit would have left it."""
    db, ticket = family
    value = storing(ticket, STORED_LIMIT + 1)
    old = expected_row(value, "2026-01-01T00:00:00.000001Z")
    put_row(db, old)
    before = returns(db)
    assert before[-1] == old
    if route == "command":
        names_limit(refused(capsys, db, written(tmp_path, value)), "stored")
    else:
        with closing(connect(db)) as database:
            with pytest.raises(ValueError) as caught:
                import_evidence_return(database, value)
            assert not database.in_transaction
        names_limit(str(caught.value), "stored")
    assert returns(db) == before


# --- direct Python callers ----------------------------------------------------------------------

def direct_refusal(db, value, kind):
    before, statements = every_row(db), []
    with closing(connect(db)) as database:
        database.set_trace_callback(statements.append)
        with pytest.raises(ValueError) as caught:
            import_evidence_return(database, value)
        assert not database.in_transaction
    names_limit(str(caught.value), kind)
    assert not any(sql.lstrip().upper().startswith("INSERT") for sql in statements), "the row was inserted first"
    assert every_row(db) == before


@pytest.mark.parametrize("name", LISTS)
def test_direct_callers_have_the_item_limit(family, clock, name):
    db, ticket = family
    value = at_limit(ticket, f"items {name}", 0)[0]
    with closing(connect(db)) as database:
        assert import_evidence_return(database, value) == expected_row(value)[0]
    assert returns(db)[-1] == expected_row(value)
    direct_refusal(db, at_limit(ticket, f"items {name}", 1)[0], "items")


def test_direct_callers_have_the_stored_bytes_limit(family, clock):
    db, ticket = family
    value = storing(ticket, STORED_LIMIT)
    with closing(connect(db)) as database:
        assert import_evidence_return(database, value) == expected_row(value)[0]
    assert returns(db)[-1] == expected_row(value)
    direct_refusal(db, storing(ticket, STORED_LIMIT + 1), "stored")


def test_direct_import_does_not_change_the_callers_data(family, clock):
    db, ticket = family
    value = typical(ticket)
    copy = json.loads(json.dumps(value))
    with closing(connect(db)) as database:
        import_evidence_return(database, value)
    assert value == copy


@pytest.mark.parametrize("mode", MODES)
def test_success_is_committed_in_every_connection_mode(family, clock, mode):
    db, ticket = family
    value = typical(ticket)
    before = returns(db)
    with closing(sqlite3.connect(db, **mode)) as database:
        assert import_evidence_return(database, value) == expected_row(value)[0]
        assert not database.in_transaction
        assert returns(db) == [*before, expected_row(value)]  # seen by another connection


MINE = ("INSERT INTO archive_import_exclusions VALUES('mine','r','p',1,1,'OVER_SIZE_LIMIT',1,'now')")


def mine(db):
    with closing(sqlite3.connect(db)) as database:
        return database.execute("SELECT COUNT(*) FROM archive_import_exclusions WHERE exclusion_id='mine'").fetchone()[0]


@pytest.mark.parametrize("ending", ["COMMIT", "ROLLBACK"])
@pytest.mark.parametrize("mode", [*MODES, pytest.param({"autocommit": False}, id="autocommit-false", marks=needs_312)])
def test_a_callers_open_transaction_is_refused_and_left_alone(family, mode, ending):
    db, ticket = family
    before = returns(db)
    with closing(sqlite3.connect(db, **mode)) as database:
        if not database.in_transaction:  # autocommit=False always has one open
            database.execute("BEGIN IMMEDIATE")
        database.execute(MINE)
        changes = database.total_changes
        with pytest.raises((ValueError, RuntimeError), match="(?i)transaction"):
            import_evidence_return(database, typical(ticket))
        assert database.in_transaction and database.total_changes == changes
        assert mine(db) == 0, "the caller's work was committed for them"
        database.execute(ending)
    assert mine(db) == (ending == "COMMIT") and returns(db) == before


# --- failures after the database is open ----------------------------------------------------------

class Faulty(sqlite3.Connection):
    """Raises at one chosen point.

    insert    after SQLite has really run the insert, with the transaction still open
    refused   in place of the commit, which never runs; the transaction is still open
    lost      after SQLite has really committed, as if only the answer had been lost
    """
    at = error = None

    def _finish(self, commit):
        if self.at == "refused" and self.in_transaction:
            raise self.error
        done = self.at == "lost" and self.in_transaction
        result = commit()
        if done:
            raise self.error
        return result

    def execute(self, sql, *args):
        if sql.strip().rstrip(";").upper() in ("COMMIT", "END", "COMMIT TRANSACTION"):
            return self._finish(lambda: super(Faulty, self).execute(sql, *args))
        result = super().execute(sql, *args)
        if self.at == "insert" and f"INTO {TABLE}" in sql:
            raise self.error
        return result

    def commit(self):
        return self._finish(super().commit)


@contextmanager
def faulty(monkeypatch, at, error):
    original = review_batches.connect_state

    def opened(path):
        original(path).close()  # keep the real path checks
        database = sqlite3.connect(path, factory=Faulty)
        database.at, database.error = at, error
        return database

    with monkeypatch.context() as patch:
        patch.setattr(review_batches, "connect_state", opened)
        yield


def imports_whole_afterwards(db, value):
    with closing(connect(db)) as database:
        import_evidence_return(database, value)
    assert returns(db)[-1][:-1] == expected_row(value)[:-1]


@pytest.mark.parametrize("at", ["insert", "refused"])
@pytest.mark.parametrize("error", [sqlite3.OperationalError, KeyboardInterrupt], ids=["sqlite-error", "interrupt"])
def test_direct_failure_before_the_commit_is_rolled_back(family, monkeypatch, at, error):
    """"refused" shows the function's own clean-up when the commit has definitely not run.

    It is a stand-in for that case only. It says nothing about a commit whose outcome is unknown.
    """
    db, ticket = family
    before, value = every_row(db), typical(ticket)
    with faulty(monkeypatch, at, error("forced")):
        with closing(connect(db)) as database:
            with pytest.raises(error, match="forced"):
                import_evidence_return(database, value)
            assert not database.in_transaction, "the import left its transaction open"
            database.at = None
            database.commit()  # a caller's later commit must not save the import
    assert every_row(db) == before
    imports_whole_afterwards(db, value)


def test_command_interrupted_before_the_commit_is_rolled_back(family, tmp_path, capsys, monkeypatch):
    db, ticket = family
    before, value = every_row(db), typical(ticket)
    with faulty(monkeypatch, "insert", KeyboardInterrupt()):
        with pytest.raises(KeyboardInterrupt):  # an interruption, not a refusal
            main([COMMAND, str(written(tmp_path, value)), "--state-db", str(db)])
    assert "failed closed" not in capsys.readouterr().err
    assert every_row(db) == before


def block(db, kind):
    """Make SQLite itself refuse the insert, or refuse the commit."""
    with closing(sqlite3.connect(db)) as database:
        if kind == "insert":
            database.execute(f"CREATE TRIGGER forced BEFORE INSERT ON {TABLE} "
                             "BEGIN SELECT RAISE(ABORT,'forced'); END")
        else:  # a broken reference that SQLite only checks when committing
            database.executescript(
                "CREATE TABLE forced_parent(id INTEGER PRIMARY KEY);"
                "CREATE TABLE forced_child(id INTEGER REFERENCES forced_parent(id) DEFERRABLE INITIALLY DEFERRED);"
                f"CREATE TRIGGER forced AFTER INSERT ON {TABLE} BEGIN INSERT INTO forced_child VALUES(1); END;")
        database.commit()


def unblock(db):
    with closing(sqlite3.connect(db)) as database:
        database.execute("DROP TRIGGER forced")
        database.commit()


REASON = {"insert": "forced", "commit": "FOREIGN KEY constraint failed"}


@pytest.mark.parametrize("kind", ["insert", "commit"])
def test_sqlite_refusing_the_insert_or_commit_leaves_nothing(family, kind):
    """A definite failure: SQLite itself reports the error and keeps the transaction open.

    For the commit, this establishes that a refused commit is rolled back and no row is seen by a
    new connection. It does not cover an error that leaves it unknown whether the commit happened.
    """
    db, ticket = family
    block(db, kind)
    before, value = every_row(db), typical(ticket)
    with closing(connect(db)) as database:
        with pytest.raises(sqlite3.IntegrityError, match=REASON[kind]):
            import_evidence_return(database, value)
        assert not database.in_transaction, "the import left its transaction open"
    assert every_row(db) == before
    unblock(db)
    imports_whole_afterwards(db, value)


@pytest.mark.parametrize("mode", MODES)
def test_a_refused_insert_is_rolled_back_in_every_connection_mode(family, mode):
    db, ticket = family
    block(db, "insert")
    before = returns(db)
    with closing(sqlite3.connect(db, **mode)) as database:
        with pytest.raises(sqlite3.IntegrityError, match="forced"):
            import_evidence_return(database, typical(ticket))
        assert not database.in_transaction, "the import left its transaction open"
        database.execute("BEGIN IMMEDIATE")  # the caller can carry on, and saves only its own work
        database.execute(MINE)
        database.execute("COMMIT")
    assert mine(db) == 1 and returns(db) == before


@pytest.mark.parametrize("kind", ["insert", "commit"])
def test_sqlite_refusal_is_reported_plainly(family, tmp_path, capsys, kind):
    db, ticket = family
    block(db, kind)
    error = refused(capsys, db, written(tmp_path, typical(ticket)))
    names_import(error)
    assert REASON[kind] in error and "nothing was imported" in error.casefold()


def test_a_full_database_leaves_nothing(family):
    db, ticket = family
    before, value = every_row(db), large(ticket)
    with closing(connect(db)) as database:
        pages = database.execute("PRAGMA page_count").fetchone()[0]
        database.execute(f"PRAGMA max_page_count={pages + 4}")
        with pytest.raises(sqlite3.OperationalError, match="full"):
            import_evidence_return(database, value)
        assert not database.in_transaction
    assert every_row(db) == before
    imports_whole_afterwards(db, value)


# How a commit error is reported (owner's I16 decisions, 17 December 2026): normal success only when an
# independent read finds the exact return; "nothing was imported" only when it certainly did not
# commit; otherwise "import outcome could not be confirmed." The write is never tried again.

NOT_CONFIRMED, NOT_IMPORTED = "import outcome could not be confirmed.", "nothing was imported"


def test_a_confirmed_write_after_a_commit_error_is_a_normal_success(family, tmp_path, capsys, monkeypatch, clock):
    """The fault: SQLite commits, then the error arrives as if the answer had been lost.

    Another connection can read the exact return back, so the write is confirmed. Nothing is
    established about real disk faults, power loss or a killed process.
    """
    db, ticket = family
    value, before = typical(ticket), returns(db)
    path = written(tmp_path, value)
    with faulty(monkeypatch, "lost", sqlite3.OperationalError("forced")):
        result = run(capsys, db, path)
    assert returns(db) == [*before, expected_row(value)]  # the fault did what it says
    assert result.escaped is None, f"traceback: {result.escaped}"
    assert (result.code, result.error) == (0, ""), result
    assert json.loads(result.out) == {"return_id": expected_row(value)[0], "authority": "none"}
    again = run(capsys, db, path)  # the user importing the file again is still safe
    assert again.code == 0 and json.loads(again.out)["return_id"] == expected_row(value)[0]
    assert returns(db) == [*before, expected_row(value)]


class Answering(sqlite3.Connection):
    """Spoils the answer to one commit only, so that a second try would look as if it worked.

    refused   the commit does not run; the transaction is open and says so
    lost      the commit runs, then the error is raised
    hidden    the commit does not run, but the connection says it has no transaction. Its own reads
              still show the new row; another connection's do not
    ended     SQLite rolls the transaction back itself, then the error is raised
    """
    fault = None
    hidden = False

    @property
    def in_transaction(self):
        return not self.hidden and super().in_transaction

    def _finish(self, commit):
        fault = self.fault
        if fault.fired or not super().in_transaction:
            return commit()
        fault.fired = True
        if fault.kind == "lost":
            commit()
            fault.limit(self)
        elif fault.kind == "hidden":
            self.hidden = True
        elif fault.kind == "ended":
            super().rollback()
        elif fault.kind == "refused":
            fault.limit(self)
        raise sqlite3.OperationalError("forced")

    def execute(self, sql, *args):
        if sql.strip().rstrip(";").upper() in ("COMMIT", "END", "COMMIT TRANSACTION"):
            return self._finish(lambda: super(Answering, self).execute(sql, *args))
        return super().execute(sql, *args)

    def commit(self):
        return self._finish(super().commit)


def deny_returns(action, table, *_):
    return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and table == TABLE else sqlite3.SQLITE_OK


class Fault:
    """One commit fault, what can be read after it, and every statement SQLite ran."""

    def __init__(self, kind, after="readable"):
        self.kind, self.after, self.fired, self.statements = kind, after, False, []

    def limit(self, database):
        """SQLite itself refuses to read the table, on every connection or on all but fresh ones."""
        if self.after == "unreadable" or (self.after == "fresh only" and isinstance(database, Answering)):
            database.set_authorizer(deny_returns)

    def inserts(self):
        return sum(sql.lstrip().upper().startswith("INSERT") and TABLE in sql for sql in self.statements)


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
        else:
            database = original(*args, **{**options, "factory": Answering})
            database.fault = fault
        database.set_trace_callback(fault.statements.append)
        return database

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", opened)
        yield fault
    assert fault.fired, "the fault was never reached"


def failed(result):
    """An error on one line that gives no return ID. Returns it in lower case."""
    assert result.escaped is None, f"traceback: {result.escaped}"
    assert result.code == 3 and result.out == "", result
    assert result.error.startswith("workbench failed closed: ") and result.error.count("\n") == 1
    names_import(result.error)
    return result.error.casefold()


@pytest.mark.parametrize("after", ["unopenable", "unreadable"])
def test_a_write_that_cannot_be_checked_is_not_confirmed(family, tmp_path, capsys, monkeypatch, clock, after):
    """The write happened, but no connection can read it back, so the import cannot know."""
    db, ticket = family
    value, before = typical(ticket), returns(db)
    path = written(tmp_path, value)
    with commit_fault(monkeypatch, "lost", after):
        result = run(capsys, db, path)
        with pytest.raises(sqlite3.DatabaseError, match="unable to open|prohibited"):
            returns(db)  # it really cannot be read at this point
    assert returns(db) == [*before, expected_row(value)]
    message = failed(result)
    assert NOT_CONFIRMED in message and NOT_IMPORTED not in message


DIFFERENT = {"ticket hash": (2, "1" * 64), "findings": (3, '["other"]'), "citations": (4, '["other"]'),
             "uncertainties": (5, '["other"]'), "return hash": (6, "2" * 64)}


@pytest.mark.parametrize("changed", DIFFERENT)
def test_a_different_return_with_the_same_id_confirms_nothing(family, tmp_path, capsys, monkeypatch, clock, changed):
    """The other row is put there with SQL. It makes SQLite skip the insert, then the commit's answer is lost."""
    db, ticket = family
    value = typical(ticket)
    other = list(expected_row(value))
    column, text = DIFFERENT[changed]
    assert other[column] != text
    other[column] = text
    put_row(db, other)
    before = returns(db)
    path = written(tmp_path, value)
    with commit_fault(monkeypatch, "lost"):
        result = run(capsys, db, path)
    assert returns(db) == before and before[-1][0] == expected_row(value)[0]
    message = failed(result)
    assert NOT_CONFIRMED in message and NOT_IMPORTED not in message


# Importing a return that is already stored (owner's decision, 17 December 2026). The old row keeps its
# first import time, so only that field may differ. A fresh connection must find the rest exactly.

EARLIER = "2026-01-01T00:00:00.000001Z"


@contextmanager
def repeat_fault(monkeypatch, db, after="readable", kind="lost"):
    """Spoils the commit's answer, then checks that the stored rows were not touched."""
    before = returns(db)
    with commit_fault(monkeypatch, kind, after) as fault:
        yield
    assert returns(db) == before, "a stored row was changed or added"
    writes = [sql for sql in fault.statements if TABLE in sql
              and re.match(r"\s*(INSERT|REPLACE|UPDATE|DELETE)\b", sql, re.I)]
    assert len(writes) <= 1 and not re.match(r"\s*(INSERT\s+OR\s+)?REPLACE|\s*(UPDATE|DELETE)", "".join(writes), re.I)


@pytest.mark.parametrize("after", ["readable", "fresh only"])
def test_a_confirmed_repeat_after_a_commit_error_is_a_normal_success(family, tmp_path, capsys, monkeypatch, clock,
                                                                     after):
    """"fresh only" stops the importing connection reading the row, so only a new one can confirm it."""
    db, ticket = family
    value = typical(ticket)
    old = expected_row(value, EARLIER)
    assert old[:-1] == expected_row(value)[:-1] and old[-1] != STAMP
    put_row(db, old)
    path = written(tmp_path, value)
    with repeat_fault(monkeypatch, db, after):
        result = run(capsys, db, path)
    assert returns(db)[-1] == old  # the first import time is kept
    assert result.escaped is None, f"traceback: {result.escaped}"
    assert (result.code, result.error) == (0, ""), result
    # exactly the usual answer: nothing says that a row was added
    assert json.loads(result.out) == {"return_id": old[0], "authority": "none"}


def test_a_confirmed_repeat_whose_commit_did_not_run_is_a_normal_success(family, tmp_path, capsys, monkeypatch, clock):
    """This attempt certainly wrote nothing, but the exact return was already stored.

    Only a fresh connection can read the row here, so only that can confirm it.
    """
    db, ticket = family
    value = typical(ticket)
    old = expected_row(value, EARLIER)
    assert old[:-1] == expected_row(value)[:-1] and old[-1] != STAMP
    put_row(db, old)
    path = written(tmp_path, value)
    with repeat_fault(monkeypatch, db, "fresh only", "refused"):
        result = run(capsys, db, path)
    assert returns(db)[-1] == old  # the first import time is kept
    assert result.escaped is None, f"traceback: {result.escaped}"
    assert (result.code, result.error) == (0, ""), result
    assert json.loads(result.out) == {"return_id": old[0], "authority": "none"}


def test_a_different_repeat_whose_commit_did_not_run_is_not_a_success(family, tmp_path, capsys, monkeypatch, clock):
    """The stored row has the same ID but other findings, so it confirms nothing. The wording is not pinned."""
    db, ticket = family
    value = typical(ticket)
    old = list(expected_row(value, EARLIER))
    column, text = DIFFERENT["findings"]
    assert old[column] != text and old[-1] != STAMP
    old[column] = text
    put_row(db, old)
    path = written(tmp_path, value)
    with repeat_fault(monkeypatch, db, "fresh only", "refused"):
        result = run(capsys, db, path)
    assert returns(db)[-1] == tuple(old)  # its contents and first import time are kept
    assert result.escaped is None and "Traceback" not in result.error, f"traceback: {result.escaped}"
    assert (result.code, result.out) == (3, ""), result


@pytest.mark.parametrize("after", ["unopenable", "unreadable"])
def test_a_repeat_that_cannot_be_checked_is_not_confirmed(family, tmp_path, capsys, monkeypatch, clock, after):
    """The exact return was there before, but a fresh connection cannot show it."""
    db, ticket = family
    value = typical(ticket)
    put_row(db, expected_row(value, EARLIER))
    path = written(tmp_path, value)
    with repeat_fault(monkeypatch, db, after):
        result = run(capsys, db, path)
    message = failed(result)
    assert NOT_CONFIRMED in message and NOT_IMPORTED not in message


@pytest.mark.parametrize("changed", ["ticket ID", *DIFFERENT])
def test_a_repeat_may_differ_only_in_its_import_time(family, tmp_path, capsys, monkeypatch, clock, changed):
    """Authority is the one other field, and the table allows only one value for it."""
    db, ticket = family
    value = typical(ticket)
    other = list(expected_row(value, EARLIER))
    column, text = {"ticket ID": (1, "FRT-" + "0" * 24), **DIFFERENT}[changed]
    assert other[column] != text
    other[column] = text
    with closing(sqlite3.connect(db)) as database:  # foreign keys off: the other ticket does not exist
        database.execute("PRAGMA foreign_keys=OFF")
        database.execute(f"INSERT INTO {TABLE} VALUES({','.join('?' * len(other))})", other)
        database.commit()
    path = written(tmp_path, value)
    with repeat_fault(monkeypatch, db):
        result = run(capsys, db, path)
    message = failed(result)
    assert NOT_CONFIRMED in message and NOT_IMPORTED not in message


@pytest.mark.parametrize("kind", ["hidden", "ended"])
def test_a_write_no_other_connection_can_see_is_not_a_success(family, tmp_path, capsys, monkeypatch, clock, kind):
    """"hidden" catches a check made on the importing connection, which still sees its own row.

    Either honest message is allowed: whether reading no row proves that nothing was committed is
    not decided.
    """
    db, ticket = family
    before = returns(db)
    path = written(tmp_path, typical(ticket))
    with commit_fault(monkeypatch, kind):
        result = run(capsys, db, path)
    assert returns(db) == before
    message = failed(result)
    assert (NOT_CONFIRMED in message) != (NOT_IMPORTED in message)


def test_a_commit_that_certainly_did_not_run_says_nothing_was_imported(family, tmp_path, capsys, monkeypatch, clock):
    db, ticket = family
    before = returns(db)
    path = written(tmp_path, typical(ticket))
    with commit_fault(monkeypatch, "refused"):
        result = run(capsys, db, path)
    assert returns(db) == before
    message = failed(result)
    assert NOT_IMPORTED in message and NOT_CONFIRMED not in message


@pytest.mark.parametrize("kind, after", [("refused", "readable"), ("lost", "readable"), ("lost", "unopenable"),
                                         ("lost", "unreadable"), ("hidden", "readable"), ("ended", "readable")])
def test_the_write_is_never_tried_again(family, tmp_path, capsys, monkeypatch, clock, kind, after):
    """Counts the inserts SQLite ran on every connection. How the error is reported is checked above."""
    db, ticket = family
    path = written(tmp_path, typical(ticket))
    with commit_fault(monkeypatch, kind, after) as fault:
        run(capsys, db, path)
    assert fault.inserts() == 1


def test_a_file_that_is_not_a_database_is_reported_plainly(family, tmp_path, capsys):
    _, ticket = family
    db = tmp_path / "other.db"
    db.write_bytes(b"not a database, and long enough to be read as a header" * 40)
    db.chmod(0o600)
    before = db.read_bytes()
    result = run(capsys, db, written(tmp_path, typical(ticket)))
    assert db.read_bytes() == before
    assert result.escaped is None, f"traceback: {result.escaped}"
    assert result.code == 3 and result.error.startswith("workbench failed closed: ")
    names_import(result.error)


# --- what already works must keep working ----------------------------------------------------------

@pytest.mark.parametrize("make", [typical, large, multilingual])
def test_invented_returns_import_exactly_as_today(family, tmp_path, capsys, clock, make):
    db, ticket = family
    value = make(ticket)
    data = encode(value)
    values, depth = count(value)
    assert len(data) < FILE_LIMIT and values < VALUE_LIMIT and depth < DEPTH_LIMIT
    assert stored_size(expected_row(value)) < STORED_LIMIT
    accepted(capsys, db, written(tmp_path, data), value)


@pytest.mark.parametrize("make", [typical, multilingual])
def test_importing_again_changes_nothing_and_gives_the_same_id(family, tmp_path, capsys, monkeypatch, make):
    db, ticket = family
    value = make(ticket)
    path = written(tmp_path, value)
    monkeypatch.setattr(family_review, "_now", lambda: STAMP)
    row = accepted(capsys, db, path, value)
    before = returns(db)
    monkeypatch.setattr(family_review, "_now", lambda: "2027-01-01T00:00:00.000001Z")
    again = run(capsys, db, path)
    assert again.code == 0 and json.loads(again.out)["return_id"] == row[0]
    assert returns(db) == before  # the first import time is kept


ODD = {"object": {"b": 1, "a": [2]}, "string": "free text", "empty string": "", "number": 7, "real": 1.5,
       "null": None, "true": True, "mixed list": [1, "a", None, {"z": 1, "a": 2}, [[]]]}


@pytest.mark.parametrize("name", LISTS)
@pytest.mark.parametrize("odd", ODD)
def test_fields_that_are_not_plain_lists_are_still_accepted(family, tmp_path, capsys, clock, odd, name):
    db, ticket = family
    value = seal(ticket, **{name: ODD[odd]})
    accepted(capsys, db, written(tmp_path, value), value)


@pytest.mark.parametrize("version", ["sovereign.workbench.family-evidence-return.v9", "", None, 7, ["v1"]],
                         ids=["other", "empty", "null", "number", "list"])
def test_contract_version_is_still_hashed_but_not_checked(family, tmp_path, capsys, clock, version):
    db, ticket = family
    value = seal(ticket, contract_version=version)
    row = accepted(capsys, db, written(tmp_path, value), value)
    assert row[0] != expected_row(seal(ticket))[0]
    changed = {**value, "contract_version": "changed"}
    assert "return hash mismatch" in refused(capsys, db, written(tmp_path, changed))


@pytest.mark.parametrize("text, stored", [
    ("NaN", "NaN"), ("Infinity", "Infinity"), ("-Infinity", "-Infinity"), ("1e999", "Infinity"),
    ("1E5", "100000.0"), ("-0", "0"), ("-0.0", "-0.0"), ("9" * 4300, "9" * 4300),
    (r'"A\n\/"', r'"A\n/"'), ('{"a":1,"a":2}', '{"a": 2}'), ('{"b":1,"a":2}', '{"a": 2, "b": 1}'),
], ids=["nan", "infinity", "minus infinity", "too big for a float", "exponent", "minus zero", "minus zero real",
        "4300 digits", "escapes", "duplicate keys", "key order"])
def test_values_are_read_and_stored_as_today(family, tmp_path, capsys, clock, text, stored):
    db, ticket = family
    value = seal(ticket, findings=[json.loads(text)])
    data = encode(seal(ticket, findings=["HERE"])).replace(b'"HERE"', text.encode())
    data = data.replace(seal(ticket, findings=["HERE"])["return_sha256"].encode(), value["return_sha256"].encode())
    path = written(tmp_path, data)
    before, result = returns(db), run(capsys, db, path)
    assert (result.code, result.escaped) == (0, None), result.error
    added = returns(db)[len(before):]
    assert added == [expected_row(value)] and added[0][3] == f"[{stored}]"


@pytest.mark.parametrize("name", ["findings", "authority", "return_sha256"])
def test_the_last_of_two_top_level_keys_still_wins(family, tmp_path, capsys, clock, name):
    """A list that is replaced by a later one is not the list the item limit applies to."""
    db, ticket = family
    value = seal(ticket, findings=["kept"])
    first = {"findings": [0] * (ITEM_LIMIT + 1), "authority": "ADMIN", "return_sha256": "0" * 64}[name]
    data = encode({name: first})[:-1] + b"," + encode(value)[1:]
    accepted(capsys, db, written(tmp_path, data), value)


@pytest.mark.parametrize("layout", ["indented", "escaped", "crlf"])
def test_layout_does_not_matter(family, tmp_path, capsys, clock, layout):
    db, ticket = family
    value = multilingual(ticket)
    text = json.dumps(value, indent=2, ensure_ascii=layout == "escaped") + "\n"
    data = (text.replace("\n", "\r\n") if layout == "crlf" else text).encode()
    accepted(capsys, db, written(tmp_path, data), value)


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "utf-32"])
def test_other_encodings_are_still_refused(family, tmp_path, capsys, monkeypatch, encoding):
    """json.loads would accept all of these if it were given the file's bytes."""
    db, ticket = family
    data = json.dumps(typical(ticket)).encode(encoding)
    assert json.loads(data) == typical(ticket)
    with watch_opens(monkeypatch) as opens:
        refused(capsys, db, written(tmp_path, data))
    assert opens == []


@pytest.mark.parametrize("data", [b"", b"{", b"{}x", b'{"a":1,}', b"\xff\xfe\xfd", b'{"a":"\n"}', b'{"a":"open',
                                  b"9" * 4301, b"not json"],
                         ids=["empty", "unclosed", "trailing", "comma", "not text", "raw newline", "open string",
                              "4301 digits", "words"])
def test_malformed_json_is_still_refused_early(family, tmp_path, capsys, monkeypatch, data):
    db, _ = family
    before = database_files(db)
    with watch_opens(monkeypatch) as opens:
        refused(capsys, db, written(tmp_path, data))
    assert opens == [] and database_files(db) == before


# --- unusable values that today end in a traceback ---------------------------------------------------

@pytest.mark.parametrize("data", [b"5", b"null", b"true", b'"text"', b"[]", b"[{}]",
                                  json.dumps(["contract_version", "ticket_id", "ticket_sha256", "findings", "citations",
                                              "uncertainties", "authority", "return_sha256"]).encode()],
                         ids=["number", "null", "true", "string", "empty list", "list of objects", "list of field names"])
def test_a_file_that_does_not_hold_an_object_is_refused_plainly(family, tmp_path, capsys, data):
    db, _ = family
    names_import(refused(capsys, db, written(tmp_path, data)))


@pytest.mark.parametrize("ticket_id", [{}, [], 2**70, 7, None, "\ud800"],
                         ids=["object", "list", "huge number", "number", "null", "lone surrogate"])
def test_an_unusable_ticket_id_is_refused_plainly(family, tmp_path, capsys, ticket_id):
    db, ticket = family
    value = {**seal(ticket), "ticket_id": ticket_id}
    names_import(refused(capsys, db, written(tmp_path, json.dumps(value).encode())))


def test_text_that_cannot_be_encoded_is_still_refused(family, tmp_path, capsys):
    db, ticket = family
    value = {**seal(ticket), "findings": ["\ud800"]}
    refused(capsys, db, written(tmp_path, json.dumps(value).encode()))


@pytest.mark.parametrize("kind", ["file", "depth", "values", "string", "items findings", "not json", "missing"])
def test_every_early_refusal_names_the_import(family, tmp_path, capsys, kind):
    db, ticket = family
    if kind == "missing":
        path = tmp_path / "absent.json"
    else:
        path = written(tmp_path, b"{" if kind == "not json" else at_limit(ticket, kind, 1)[1])
    names_import(refused(capsys, db, path).replace("absent.json", ""))


def child(db, path):
    environment = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, sys.path)))
    return subprocess.run([sys.executable, "-B", "-m", "sovereign_workbench.cli", COMMAND, str(path),
                           "--state-db", str(db)], env=environment, capture_output=True, text=True,
                          encoding="utf-8", timeout=60)


def test_a_real_process_refuses_on_one_line(family, tmp_path):
    db, _ = family
    done = child(db, written(tmp_path, b"[" * 100_000))
    assert "Traceback" not in done.stderr, done.stderr[-300:]
    assert done.returncode == 3 and done.stdout == "" and done.stderr.count("\n") == 1
    names_limit(done.stderr, "depth")


def test_a_real_process_imports(family, tmp_path):
    db, ticket = family
    value = multilingual(ticket)
    done = child(db, written(tmp_path, value))
    assert (done.returncode, done.stderr) == (0, "")
    assert returns(db)[-1][:-1] == expected_row(value)[:-1]


# --- paths -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("given", ["r.json", "./r.json", "../r.json", "folder/../r.json",
                                   "../here/folder/../../here/r.json",
                                   "with space/r\N{LATIN SMALL LETTER E WITH ACUTE}sum\N{LATIN SMALL LETTER E WITH ACUTE}.json"],
                         ids=["plain", "dot", "parent", "folder-parent", "several-parents", "space-unicode"])
def test_ordinary_relative_paths_work(family, tmp_path, monkeypatch, capsys, clock, given):
    db, ticket = family
    here, value = tmp_path / "here", typical(ticket)
    for folder in (here / "folder", here / "with space"):
        folder.mkdir(parents=True)
    Path(os.path.normpath(here / given)).write_bytes(encode(value))
    monkeypatch.chdir(here)
    accepted(capsys, db, given.replace("/", os.sep), value)


@pytest.mark.parametrize("given", ["link/r.json", "link/../r.json", "link/inner/../r.json"],
                         ids=["parent", "before-dotdot", "above-dotdot"])
def test_linked_folders_are_refused(family, tmp_path, monkeypatch, capsys, given):
    db, ticket = family
    here, other = tmp_path / "here", tmp_path / "other"
    here.mkdir()
    (other / "real" / "inner").mkdir(parents=True)
    for folder in (here, other, other / "real"):
        written(folder, typical(ticket), "r.json")
    link_folder(here / "link", other / "real")
    monkeypatch.chdir(here)
    refused(capsys, db, given.replace("/", os.sep))


def test_linked_file_is_refused(family, tmp_path, capsys):
    db, ticket = family
    try:
        (tmp_path / "link.json").symlink_to(written(tmp_path, typical(ticket)))
    except OSError:
        pytest.skip("this account cannot create file symlinks")
    refused(capsys, db, tmp_path / "link.json")


def test_folder_is_refused(family, tmp_path, capsys):
    (tmp_path / "folder").mkdir()
    refused(capsys, family[0], tmp_path / "folder")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO needs POSIX")
def test_fifo_is_refused_promptly(family, tmp_path):
    os.mkfifo(tmp_path / "pipe.json")
    try:
        done = child(family[0], tmp_path / "pipe.json")
    except subprocess.TimeoutExpired:
        pytest.fail("the import waited on the pipe")
    assert done.returncode == 3 and "Traceback" not in done.stderr


def test_file_that_grows_while_being_read_is_refused(family, tmp_path, capsys, monkeypatch):
    db, ticket = family
    path, original = written(tmp_path, typical(ticket)), guarded_io._open_regular

    @contextmanager
    def growing(target, limit):
        with original(target, limit) as opened:
            with path.open("ab") as stream:
                stream.write(b" ")
            yield opened

    monkeypatch.setattr(guarded_io, "_open_regular", growing)
    refused(capsys, db, path)
