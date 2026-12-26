"""Workbench #5, research returns: two findings from the independent review of c1492f7.

1. When the rollback fails too, both errors are reported, nothing is read back, and nothing succeeds.
2. A file with too many returns is refused by the physical line of the first one over the limit.
"""
import sqlite3
from contextlib import contextmanager

import pytest

import test_bounded_research_returns as base
from test_bounded_research_returns import (CHECKS, COMMAND, ITEM_LIMIT, LINES_LIMIT, NOT_BY_THIS_ATTEMPT,
                                           NOT_CONFIRMED, NOT_IMPORTED, batch, block, commit_fault, database_files,
                                           every_row, expected_row, failed, failing_from, is_read, line,
                                           names_import, names_limit, names_line, one_line, returns, run, seal, small,
                                           typical, watch_after, written)
from test_bounded_research_returns import clock, desk, template  # noqa: F401  (fixtures)

TROUBLE = "disk trouble"


# --- 1. the rollback fails too -----------------------------------------------------------------------

class Stubborn(base.Answering):
    """Every rollback raises. With ``ends`` SQLite has really rolled back first, so no transaction is left."""
    ends = False

    def _roll_back(self, really):
        fault = self.fault
        fault.fired = True  # from here on, every open and read counts as a confirmation
        if self.ends:
            really()
        fault.left_open = sqlite3.Connection.in_transaction.__get__(self)
        raise sqlite3.OperationalError(TROUBLE)

    def rollback(self):
        self._roll_back(super().rollback)

    def execute(self, sql, *args):
        if sql.strip().rstrip(";").upper() in ("ROLLBACK", "ROLLBACK TRANSACTION"):
            self._roll_back(lambda: super(Stubborn, self).execute(sql, *args))
        return super().execute(sql, *args)


@contextmanager
def failing_rollback(monkeypatch, kind, ends):
    monkeypatch.setattr(base, "Answering", type("Stubborn", (Stubborn,), {"ends": ends}))
    with commit_fault(monkeypatch, kind) as fault:
        note, fault.late_reads, fault.left_open = fault.note, 0, None

        def watched(sql):
            fault.late_reads += bool(fault.fired and is_read(sql))
            note(sql)

        fault.note = watched
        with watch_after(monkeypatch, fault) as opens:
            fault.opens = opens
            yield fault
    assert fault.left_open is not None, "no rollback was tried"


def not_read_back(fault):
    assert not fault.opens, f"a connection was opened after the rollback failed: {fault.opens}"
    assert not fault.reads and not fault.late_reads, "the rows were read after the rollback failed"


REFUSALS = {"bad JSON": (lambda ticket: b"{}x\n", "is not valid json"),
            "too many items": (lambda ticket: line(seal(ticket, citations=[0] * (ITEM_LIMIT + 1))), "1000 items"),
            "wrong hash": (lambda ticket: line(failing_from(ticket, len(CHECKS) - 1)), "package hash is invalid"),
            "refused by SQLite": (lambda ticket: line(typical(ticket, 2)), "forced")}


@pytest.mark.parametrize("ends", [True, False], ids=["transaction ended", "transaction left open"])
@pytest.mark.parametrize("kind", REFUSALS)
def test_a_refusal_and_a_failed_rollback_are_both_reported(desk, tmp_path, capsys, monkeypatch, clock, kind, ends):
    """The first line is good, and is inserted. The commit is never reached, so nothing can be saved."""
    db, ticket = desk
    second, reason = REFUSALS[kind]
    if kind == "refused by SQLite":
        block(db, "insert", typical(ticket, 2))
    before, path = every_row(db), written(tmp_path, line(typical(ticket, 1)) + second(ticket))
    with failing_rollback(monkeypatch, "refused", ends) as fault:
        result = run(capsys, db, path)
    assert fault.left_open != ends
    if kind == "refused by SQLite":  # SQLite reports an insert again when it fires a trigger
        assert len(set(fault.writes())) == 2
    else:
        assert len(fault.writes()) == 1
    message = failed(result)  # exit 3 on one line, with nothing on standard output
    names_line(message, 2)
    assert reason in message and TROUBLE in message, message
    assert NOT_IMPORTED in message and NOT_CONFIRMED not in message
    not_read_back(fault)
    assert every_row(db) == before


@pytest.mark.parametrize("ends", [True, False], ids=["transaction ended", "transaction left open"])
@pytest.mark.parametrize("name", ["all repeats", "mixed", "all new"])
def test_a_commit_that_did_not_run_and_a_failed_rollback(desk, tmp_path, capsys, monkeypatch, clock, name, ends):
    """The transaction was still open after the commit error, so the commit did not run.

    When the rollback then ends it and raises, ``in_transaction`` is False. That is no reason to
    read the rows back, even for a batch that was stored before.
    """
    db, ticket = desk
    values, _ = batch(db, ticket, name)
    before, path = returns(db), written(tmp_path, values)
    with failing_rollback(monkeypatch, "refused", ends) as fault:
        result = run(capsys, db, path)
    assert fault.left_open != ends
    message = failed(result)
    assert "forced" in message and TROUBLE in message, message
    assert NOT_BY_THIS_ATTEMPT in message and NOT_CONFIRMED not in message
    not_read_back(fault)
    assert returns(db) == before


@pytest.mark.parametrize("kind", ["lost", "ended", "hidden"])
@pytest.mark.parametrize("name", ["all repeats", "mixed", "all new"])
def test_an_unclear_commit_and_a_failed_rollback(desk, tmp_path, capsys, monkeypatch, clock, name, kind):
    """The connection says it has no transaction, so whether the commit ran is not known.

    "lost": it ran, and every row is there to be found. The import must still not say so, nor deny it.
    """
    db, ticket = desk
    values, new = batch(db, ticket, name)
    before, path = returns(db), written(tmp_path, values)
    with failing_rollback(monkeypatch, kind, True) as fault:
        result = run(capsys, db, path)
    message = failed(result)
    assert "forced" in message and TROUBLE in message, message
    assert NOT_CONFIRMED in message and NOT_IMPORTED not in message
    not_read_back(fault)
    assert returns(db) == [*before, *(map(expected_row, new) if kind == "lost" else [])]


# --- 2. the line of the first return over the limit -------------------------------------------------------

# None of these starts with LF, which would join a CR before it into one line ending.
BLANKS = [b" \n", b" \t\r\n", "\N{NO-BREAK SPACE}\n".encode(), b"\r"]


def too_many(ticket, layout):
    """(file bytes, physical line of return 1,001), worked out while the file is built."""
    parts, offending = [], None
    if layout == "blank lines first":
        parts += BLANKS * 10
    for i in range(LINES_LIMIT + 3):  # the last two are over the limit as well
        if layout == "blank lines between" and i % 3:
            parts += [BLANKS[i % 4], BLANKS[(i + 1) % 4]][:i % 3]
        if i == LINES_LIMIT:
            if layout == "one blank line just before":
                parts.append(BLANKS[1])
            offending = len(parts) + 1
        parts.append(line(small(ticket, i)))
    data = b"".join(parts) + b"\n \n"
    lines = data.splitlines(keepends=True)
    full = [number for number, item in enumerate(lines, start=1) if item.decode().strip()]
    assert full[LINES_LIMIT] == offending and offending not in (LINES_LIMIT, LINES_LIMIT + 1, len(lines))
    return data, offending


@pytest.mark.parametrize("database", ["existing", "missing"])
@pytest.mark.parametrize("layout", ["blank lines between", "blank lines first", "one blank line just before"])
def test_too_many_returns_names_the_physical_line(desk, tmp_path, capsys, monkeypatch, layout, database):
    db, ticket = desk
    data, offending = too_many(ticket, layout)
    path = written(tmp_path, data)
    target = db if database == "existing" else tmp_path / "new" / "state.db"
    files, opens, original = database_files(db), [], sqlite3.connect
    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *args, **options: opens.append(args) or original(*args, **options))
        result = run(capsys, target, path)
    assert opens == [], "a database was opened"
    assert database_files(db) == files and not (tmp_path / "new").exists()
    message = one_line(result)
    assert COMMAND in message
    names_import(message)
    names_limit(message, "lines")
    names_line(message, offending)
