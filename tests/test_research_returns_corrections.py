"""Workbench #5, research returns: three gaps found by the independent review of cc46d09.

Written before the fix. These add to test_bounded_research_returns.py and change nothing in it.

1. A commit error is checked through exactly one fresh read-only connection, in one snapshot.
2. Finding the exact rows does not show that this attempt stored them.
3. A line's size is its raw UTF-8 bytes, with its own line ending.
"""
import sqlite3
from contextlib import closing, contextmanager
from itertools import permutations

import pytest

import test_bounded_research_returns as base
from test_bounded_research_returns import (COLUMNS, ENDINGS, KANJI, KIB, LINE_LIMIT, NOT_BY_THIS_ATTEMPT,
                                           NOT_CONFIRMED, NOT_IMPORTED, TABLE, TREE, ZHE, accepted, batch,
                                           check_isolated, commit_fault, database_files, encode, every_row,
                                           expected_row, failed, is_read, line, names_import, names_limit, names_line,
                                           one_line, returns, run, seal, small, succeeded, tried_once, typical,
                                           watch_after, written)
from test_bounded_research_returns import clock, desk, template  # noqa: F401  (fixtures)


# --- 1. one connection, one snapshot -----------------------------------------------------------------

# How the commit fails, for each batch. In the first, SQLite commits and the answer is lost. In the second
# the commit definitely did not run, and success is possible only because every return was there before.
PATHS = {"mixed": "lost", "all repeats": "refused"}
COUNTS = {"mixed": 4, "all repeats": 2}


def spoil(db, spoiled, good):
    """In one commit, change a field of one stored row and put another row right. Either may be None."""
    with closing(sqlite3.connect(db)) as database:
        database.execute(f"DROP TRIGGER IF EXISTS {TABLE}_no_update")
        for row, provider in ((spoiled, "someone else"), (good, good and good[COLUMNS.index("provider")])):
            if row:
                assert database.execute(f"UPDATE {TABLE} SET provider=? WHERE return_id=?",
                                        (provider, row[0])).rowcount == 1
        database.commit()


class Check:
    """What happened after the commit error."""
    reads = 0  # of the returns table, on fresh connections
    old_reads = 0  # of the returns table, on the importing connection
    moved = False
    opens = ()


@contextmanager
def watched_check(monkeypatch, kind, before_open=None, at=None, move=None, refuse_read_only=False):
    """``move`` runs just before fresh read number ``at``, so before that read can see anything."""
    check, connect_now = Check(), sqlite3.connect

    def unwatched(action):
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", connect_now)
            action()

    with commit_fault(monkeypatch, kind) as fault:
        note, note_fresh = fault.note, fault.note_fresh

        def on_old(sql):
            check.old_reads += bool(fault.fired and is_read(sql))
            note(sql)

        def on_fresh(sql):
            note_fresh(sql)
            if is_read(sql):
                check.reads += 1
                if check.reads == at:
                    unwatched(move)
                    check.moved = True  # an error in here would be swallowed by sqlite3

        fault.note, fault.note_fresh = on_old, on_fresh
        with watch_after(monkeypatch, fault, before_open and (lambda: unwatched(before_open)),
                         refuse_read_only) as opens:
            yield fault, check
            check.opens = list(opens)


def one_read_only_open(check):
    assert check.opens == ["read-only"], f"expected exactly one fresh read-only connection: {check.opens}"
    assert check.reads, "nothing was read back on the fresh connection"
    assert not check.old_reads, "the importing connection was used to check the rows"


@pytest.mark.parametrize("name", PATHS)
def test_confirmation_uses_exactly_one_read_only_connection(desk, tmp_path, capsys, monkeypatch, clock, name):
    db, ticket = desk
    values, new = batch(db, ticket, name)
    before, path = returns(db), written(tmp_path, values)
    with watched_check(monkeypatch, PATHS[name]) as (fault, check):
        result = run(capsys, db, path)
    one_read_only_open(check)
    succeeded(result, len(new))
    assert returns(db) == [*before, *map(expected_row, new)]
    tried_once(fault, values)


@pytest.mark.parametrize("name", PATHS)
def test_a_failed_read_only_open_has_no_fallback(desk, tmp_path, capsys, monkeypatch, clock, name):
    """Only the read-only open fails. An ordinary one would work, and would find the whole batch."""
    db, ticket = desk
    values, new = batch(db, ticket, name)
    before, path = returns(db), written(tmp_path, values)
    with watched_check(monkeypatch, PATHS[name], refuse_read_only=True) as (fault, check):
        result = run(capsys, db, path)
    assert check.opens == ["read-only"] and not check.reads and not check.old_reads, check.opens
    message = failed(result)
    if PATHS[name] == "lost":
        assert NOT_CONFIRMED in message and NOT_IMPORTED not in message
    else:
        assert NOT_BY_THIS_ATTEMPT in message and NOT_CONFIRMED not in message
    assert returns(db) == [*before, *map(expected_row, new)]
    tried_once(fault, values)


@pytest.mark.parametrize("at", [2, 3], ids=["second read", "third read"])
@pytest.mark.parametrize("name, early, late", [(name, *pair) for name, size in COUNTS.items()
                                               for pair in permutations(range(size), 2)])
def test_rows_from_two_moments_are_never_joined(desk, tmp_path, capsys, monkeypatch, clock, name, early, late, at):
    """At first one row is wrong. During the check it is put right, and another becomes wrong.

    At no moment is the whole batch right, so only a check that joins two snapshots can accept it. Every
    ordered pair is tried, because the rows may be read in any order or grouping. A check that reads
    the whole batch in one SELECT never reaches a second read, and is valid.
    """
    db, ticket = desk
    values, _ = batch(db, ticket, name)
    stored = {row[0]: row for row in returns(db)}
    for value in values:
        stored.setdefault(expected_row(value)[0], expected_row(value))
    rows = [stored[expected_row(value)[0]] for value in values]
    first, second = rows[early], rows[late]
    path = written(tmp_path, values)
    with watched_check(monkeypatch, PATHS[name], lambda: spoil(db, second, None), at,
                       lambda: spoil(db, first, second)) as (fault, check):
        result = run(capsys, db, path)
    assert check.moved == (check.reads >= at), "the other writer could not write during the check"
    wrong = first if check.moved else second
    assert [row[0] for row in returns(db) if row[COLUMNS.index("provider")] == "someone else"] == [wrong[0]]
    one_read_only_open(check)
    message = failed(result)
    if PATHS[name] == "lost":
        assert NOT_CONFIRMED in message and NOT_IMPORTED not in message
    else:
        assert (NOT_CONFIRMED in message) != (NOT_BY_THIS_ATTEMPT in message)
    tried_once(fault, values)


@pytest.mark.parametrize("name, position", [(name, i) for name, size in COUNTS.items() for i in range(size)])
def test_a_change_during_the_check_does_not_disturb_its_snapshot(desk, tmp_path, capsys, monkeypatch, clock, name,
                                                                 position):
    """The whole batch is right when the check begins. One row is changed before the second read."""
    db, ticket = desk
    values, new = batch(db, ticket, name)
    target, path = expected_row(values[position]), written(tmp_path, values)
    with watched_check(monkeypatch, PATHS[name], None, 2, lambda: spoil(db, target, None)) as (fault, check):
        result = run(capsys, db, path)
    assert check.moved == (check.reads >= 2), "the other writer could not write during the check"
    changed = [row[0] for row in returns(db) if row[COLUMNS.index("provider")] == "someone else"]
    assert changed == ([target[0]] if check.moved else [])
    one_read_only_open(check)
    succeeded(result, len(new))
    tried_once(fault, values)


# --- 2. the exact rows may be someone else's -----------------------------------------------------------

class Reporting(base.Answering):
    """Says when the transaction whose commit was refused has really ended."""

    def _ended(self):
        if self.fault.fired and not sqlite3.Connection.in_transaction.__get__(self):
            self.fault.when_ended()

    def execute(self, sql, *args):
        result = super().execute(sql, *args)
        self._ended()
        return result

    def rollback(self):
        super().rollback()
        self._ended()

    def close(self):
        super().close()
        self.fault.when_ended()


@contextmanager
def another_writer(monkeypatch, db, rows):
    """The commit does not run. Once the import has rolled back, someone else stores these rows.

    This is before any fresh connection is opened. If the import opens one without rolling back first,
    the writer is refused, and the test fails.
    """
    connect_now, stored = sqlite3.connect, []
    monkeypatch.setattr(base, "Answering", Reporting)
    with commit_fault(monkeypatch, "refused") as fault:
        def store():
            if stored or not fault.fired:
                return
            with closing(connect_now(db, timeout=0)) as database:
                assert database.execute(f"SELECT COUNT(*) FROM {TABLE} WHERE return_id IN ("
                                        f"{','.join('?' * len(rows))})", [row[0] for row in rows]).fetchone() == (0,)
                database.executemany(f"INSERT INTO {TABLE} VALUES({','.join('?' * len(COLUMNS))})", rows)
                database.commit()
            stored.append(True)

        fault.when_ended = store
        with watch_after(monkeypatch, fault, store):
            yield fault
    assert stored, "the import never rolled back"


@pytest.mark.parametrize("name", ["mixed", "all new", "repeated in the file", "everything"])
def test_exact_rows_stored_by_someone_else_are_not_this_attempts(desk, tmp_path, capsys, monkeypatch, clock, name):
    """All 16 fields match, the import time too. This attempt still imported nothing.

    The returns were not stored when this import began, so they are not repeats either, and "imported 0"
    would be wrong. Whether the import reads the rows back at all is not pinned.
    """
    db, ticket = desk
    values, new = batch(db, ticket, name)
    theirs = [expected_row(value) for value in new]
    before, path = returns(db), written(tmp_path, values)
    with another_writer(monkeypatch, db, theirs) as fault:
        result = run(capsys, db, path)
    assert returns(db) == [*before, *theirs], "the other writer's rows were changed"
    message = failed(result)  # exit 3, with nothing on standard output
    assert NOT_BY_THIS_ATTEMPT in message and NOT_CONFIRMED not in message
    tried_once(fault, values)


def test_a_batch_of_repeats_is_still_a_success_with_nothing_imported(desk, tmp_path, capsys, monkeypatch, clock):
    """The control: the same fault and the same other writer, but every return was there before."""
    db, ticket = desk
    values, new = batch(db, ticket, "all repeats")
    assert not new
    theirs = [expected_row(typical(ticket, "unrelated"))]
    before, path = returns(db), written(tmp_path, values)
    with another_writer(monkeypatch, db, theirs) as fault:
        result = run(capsys, db, path)
    assert returns(db) == [*before, *theirs]
    succeeded(result, 0)
    tried_once(fault, values)


# --- 3. a line's size is its raw bytes -----------------------------------------------------------------

def multibyte_line(ticket, ending, size):
    """A valid return on one line of exactly ``size`` raw bytes, mostly two-, three- and four-byte text."""
    def made(spare):
        return seal(ticket, findings=[ZHE * 100_000, KANJI * 80_000, TREE * 60_000, KANJI * 80_000],
                    uncertainties=["a" * spare])

    value = made(size - len(line(made(0), ending)))
    raw = line(value, ending)
    text = raw.decode()
    assert len(raw) == size and encode(value) + ending == raw
    # Counting characters, or UTF-16 units, would put it far below the limit.
    assert len(text) < len(text.encode("utf-16-le")) // 2 < LINE_LIMIT - 256 * KIB
    return value, raw


def multibyte_file(ticket, ending, offset):
    """(returns, file bytes): the long line is line 2, and no other limit is reached."""
    first, last = small(ticket, "first"), small(ticket, "last")
    value, raw = multibyte_line(ticket, ENDINGS[ending], LINE_LIMIT + offset)
    values = [first, value, last] if ENDINGS[ending] else [first, value]  # nothing can follow no ending
    data = line(first) + raw + (line(last) if ENDINGS[ending] else b"")
    assert len(data.splitlines(keepends=True)[1]) == LINE_LIMIT + offset
    check_isolated(data, "line", offset)
    return values, data


@pytest.mark.parametrize("ending", ENDINGS)
def test_a_multibyte_line_of_exactly_the_limit_is_accepted(desk, tmp_path, capsys, clock, ending):
    db, ticket = desk
    values, data = multibyte_file(ticket, ending, 0)
    accepted(capsys, db, written(tmp_path, data), values)


@pytest.mark.parametrize("database", ["existing", "missing"])
@pytest.mark.parametrize("ending", ENDINGS)
def test_a_multibyte_line_one_byte_over_is_refused_before_any_open(desk, tmp_path, capsys, monkeypatch, ending, database):
    """Every SQLite open is recorded here, whichever function makes it."""
    db, ticket = desk
    path = written(tmp_path, multibyte_file(ticket, ending, 1)[1])
    target = db if database == "existing" else tmp_path / "new" / "state.db"
    files, rows = database_files(db), every_row(db)
    assert database_files(db) == files  # reading the rows leaves the files alone
    opens, original = [], sqlite3.connect
    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *args, **options: opens.append(args) or original(*args, **options))
        result = run(capsys, target, path)
    assert opens == [], "a database was opened"
    assert database_files(db) == files and every_row(db) == rows and not (tmp_path / "new").exists()
    message = one_line(result)
    names_import(message)
    names_limit(message, "line")
    names_line(message, 2)
