"""Confirming a family-evidence return after a commit error (Workbench #5, I16).

Two corrections to the first fix. A first insert is confirmed only by all nine stored fields, and only
a repeat may differ in its import time. Only a read-only open may confirm, with no writable fallback.
All returns are invented and every fault is simulated.
"""
import json
import sqlite3
from contextlib import closing, contextmanager

import pytest

from test_bounded_family_evidence import (EARLIER, NOT_CONFIRMED, TABLE, clock, commit_fault, expected_row,
                                          failed, family, put_row, returns, run, template, typical, written)

NOT_BY_THIS_ATTEMPT = "nothing was imported by this attempt"


def read_only(target, options):
    return bool(options.get("uri")) and "mode=ro" in str(target)


@contextmanager
def watch_after(monkeypatch, fault, before_open=None, refuse_read_only=False):
    """Records every open made after the fault. ``before_open`` runs once, just before the first."""
    opens, inner = [], sqlite3.connect

    def opened(target, *args, **options):
        nonlocal before_open
        if fault.fired:
            if before_open:
                action, before_open = before_open, None
                action()
            opens.append("read-only" if read_only(target, options) else "ordinary")
            if refuse_read_only and opens[-1] == "read-only":
                raise sqlite3.OperationalError("unable to open database file")
        return inner(target, *args, **options)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", opened)
        yield opens


@pytest.mark.parametrize("kind, outcome", [("ended", NOT_CONFIRMED), ("refused", NOT_BY_THIS_ATTEMPT)])
def test_a_first_insert_is_not_confirmed_by_a_row_with_another_import_time(family, tmp_path, capsys, monkeypatch,
                                                                           clock, kind, outcome):
    """This attempt inserts a new row but does not commit it. Then someone else stores the same return.

    The fresh read finds every field equal except the import time, so the row is not this attempt's.
    """
    db, ticket = family
    value, before, connect = typical(ticket), returns(db), sqlite3.connect
    theirs = expected_row(value, "2026-12-17T23:59:59.000001Z")
    assert theirs[:-1] == expected_row(value)[:-1] and theirs[-1] != expected_row(value)[-1]

    def someone_else():
        with closing(connect(db)) as database:
            database.execute(f"INSERT INTO {TABLE} VALUES({','.join('?' * len(theirs))})", theirs)
            database.commit()

    path = written(tmp_path, value)
    with commit_fault(monkeypatch, kind) as fault, watch_after(monkeypatch, fault, someone_else) as opens:
        result = run(capsys, db, path)
    assert opens, "no fresh connection was used"
    assert returns(db) == [*before, theirs]
    message = failed(result)  # exit 3 with nothing on standard output, so no returned ID
    assert outcome in message and theirs[0].casefold() not in message
    assert (NOT_CONFIRMED in message) != ("nothing was imported" in message)
    assert fault.inserts() == 1


@pytest.mark.parametrize("repeat", [False, True], ids=["first insert", "repeat"])
def test_confirmation_never_falls_back_to_an_ordinary_open(family, tmp_path, capsys, monkeypatch, clock, repeat):
    """Only the read-only open fails. An ordinary one would work and would find the exact return."""
    db, ticket = family
    value = typical(ticket)
    if repeat:
        put_row(db, expected_row(value, EARLIER))
    path = written(tmp_path, value)
    with commit_fault(monkeypatch, "lost") as fault, watch_after(monkeypatch, fault, refuse_read_only=True) as opens:
        result = run(capsys, db, path)
        tried = list(opens)
        assert returns(db)[-1][:-1] == expected_row(value)[:-1] and opens[len(tried):] == ["ordinary"]
    assert tried and set(tried) == {"read-only"}, tried
    message = failed(result)
    assert NOT_CONFIRMED in message and "nothing was imported" not in message
    assert fault.inserts() == 1


@pytest.mark.parametrize("repeat", [False, True], ids=["first insert", "repeat"])
def test_a_confirmed_return_was_read_only_through_read_only_opens(family, tmp_path, capsys, monkeypatch, clock, repeat):
    """The control for both corrections: an exact first insert and a valid repeat still succeed."""
    db, ticket = family
    value = typical(ticket)
    if repeat:
        put_row(db, expected_row(value, EARLIER))
    path = written(tmp_path, value)
    with commit_fault(monkeypatch, "lost") as fault, watch_after(monkeypatch, fault) as opens:
        result = run(capsys, db, path)
    assert opens and set(opens) == {"read-only"}, opens
    assert (result.escaped, result.code, result.error) == (None, 0, "")
    assert json.loads(result.out) == {"return_id": expected_row(value)[0], "authority": "none"}
    assert returns(db)[-1] == expected_row(value, *([EARLIER] if repeat else []))
    assert fault.inserts() == 1


@pytest.mark.parametrize("after", ["readable", "unopenable"])
@pytest.mark.parametrize("repeat", [False, True], ids=["first insert", "repeat"])
def test_a_commit_that_did_not_run_speaks_only_for_this_attempt(family, tmp_path, capsys, monkeypatch, clock, repeat,
                                                                after):
    """The return may already be stored, so the message must not read as if it were absent."""
    db, ticket = family
    value = typical(ticket)
    if repeat:
        put_row(db, expected_row(value, EARLIER))
    before, path = returns(db), written(tmp_path, value)
    with commit_fault(monkeypatch, "refused", after) as fault:
        result = run(capsys, db, path)
    assert returns(db) == before and fault.inserts() == 1
    if repeat and after == "readable":
        assert (result.code, result.error) == (0, ""), result  # the stored return is confirmed
        return
    message = failed(result)
    assert NOT_BY_THIS_ATTEMPT in message and NOT_CONFIRMED not in message
