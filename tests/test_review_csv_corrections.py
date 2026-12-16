"""Corrections from the independent review of the Review CSV import (Workbench #5, I6 and I16).

A. The import finishes its own transaction in every sqlite3 connection mode.
B. Database errors name the row where it is known; an oversized header names the field limit.
"""
import sqlite3
import sys
from contextlib import closing

import pytest

from sovereign_workbench.review_batches import REVIEW_COLUMNS, connect, import_review_csv
from test_bounded_review_csv import (archive, command, decisions, encode, every_row,  # noqa: F401
                                     faulty, make_row, names_limit, rows_storing, templates,
                                     STORED_LIMIT)


class IgnoresCommit(sqlite3.Connection):
    """What autocommit=True does on Python 3.12: commit() and rollback() have no effect."""
    def commit(self):
        pass

    def rollback(self):
        pass


needs_312 = pytest.mark.skipif(sys.version_info < (3, 12), reason="sqlite3 autocommit needs Python 3.12")
MODES = [
    pytest.param({}, id="default"),
    pytest.param({"isolation_level": None}, id="isolation-none"),
    pytest.param({"factory": IgnoresCommit, "isolation_level": None}, id="commit-ignored"),
    pytest.param({"autocommit": True}, id="autocommit-true", marks=needs_312),
]


def refuse(db, source):
    with closing(sqlite3.connect(db)) as database:
        database.execute("CREATE TRIGGER forced BEFORE INSERT ON archive_review_decisions WHEN "
                         f"NEW.source_id='{source[1]}' BEGIN SELECT RAISE(ABORT,'forced'); END")
        database.commit()


# --- A. finishing the transaction -------------------------------------------------------------

@pytest.mark.parametrize("mode", MODES)
def test_success_is_committed_in_every_mode(archive, tmp_path, mode):
    db, sources = archive
    before = decisions(db)
    path = tmp_path / "r.csv"
    path.write_bytes(encode(make_row(source) for source in sources[:9]))
    with closing(sqlite3.connect(db, **mode)) as database:
        assert import_review_csv(database, path) == 9
        assert not database.in_transaction
        assert decisions(db) == before + 9  # seen by another connection


@pytest.mark.parametrize("failure", ["sqlite", "budget", "interrupt"])
@pytest.mark.parametrize("mode", MODES)
def test_failure_is_rolled_back_in_every_mode(archive, tmp_path, monkeypatch, mode, failure):
    db, sources = archive
    path = tmp_path / "r.csv"
    rows = (rows_storing(sources, STORED_LIMIT + 1) if failure == "budget"
            else [make_row(source) for source in sources[:9]])
    path.write_bytes(encode(rows))
    if failure == "sqlite":
        refuse(db, sources[4])
    before = every_row(db)
    with closing(sqlite3.connect(db, **mode)) as database:
        if failure == "interrupt":
            from sovereign_workbench import review_batches
            original, calls = review_batches._now, []

            def interrupted():
                calls.append(1)
                if len(calls) == 5:
                    raise KeyboardInterrupt
                return original()

            monkeypatch.setattr(review_batches, "_now", interrupted)
        with pytest.raises({"sqlite": sqlite3.IntegrityError, "budget": ValueError,
                            "interrupt": KeyboardInterrupt}[failure]):
            import_review_csv(database, path)
        assert not database.in_transaction, "the import left its transaction open"
        assert every_row(db) == before
        # The caller can carry on, and saves only its own work.
        database.execute("BEGIN IMMEDIATE")
        database.execute("INSERT INTO archive_import_exclusions VALUES('mine','r','p',1,1,"
                         "'OVER_SIZE_LIMIT',1,'now')")
        database.execute("COMMIT")
    after = every_row(db)
    assert {name for name in after if after[name] != before[name]} == {"archive_import_exclusions"}


@pytest.mark.parametrize("mode", [*MODES, pytest.param({"autocommit": False}, id="autocommit-false",
                                                       marks=needs_312)])
def test_callers_transaction_is_left_alone_in_every_mode(archive, tmp_path, mode):
    db, sources = archive
    before = decisions(db)
    path = tmp_path / "r.csv"
    path.write_bytes(encode([make_row(sources[0])]))
    with closing(sqlite3.connect(db, **mode)) as database:
        if not database.in_transaction:  # autocommit=False always has one open
            database.execute("BEGIN IMMEDIATE")
        database.execute("INSERT INTO archive_import_exclusions VALUES('mine','r','p',1,1,"
                         "'OVER_SIZE_LIMIT',1,'now')")
        with pytest.raises(RuntimeError, match="already in a transaction"):
            import_review_csv(database, path)
        assert database.in_transaction
        database.execute("COMMIT")
    assert decisions(db) == before
    with closing(sqlite3.connect(db)) as database:
        assert database.execute("SELECT COUNT(*) FROM archive_import_exclusions "
                                "WHERE exclusion_id='mine'").fetchone()[0] == 1


# --- B. complete refusals ---------------------------------------------------------------------

def failed_closed(capsys, db, path):
    error = command(capsys, db, path, code=3).err
    assert error.startswith("workbench failed closed: Review CSV"), error[:300]
    assert "nothing was imported" in error.casefold() and "Traceback" not in error
    return error


@pytest.mark.parametrize("position", [0, 4, 8], ids=["first", "middle", "last"])
def test_insert_error_names_the_row(archive, tmp_path, capsys, position):
    db, sources = archive
    refuse(db, sources[position])
    path = tmp_path / "r.csv"
    # An undecided row and an embedded newline come first: rows are counted as records.
    path.write_bytes(encode([make_row(sources[20], decision="", review_note="a\n\nb"),
                             *(make_row(source) for source in sources[:9])]))
    error = failed_closed(capsys, db, path)
    assert f"row {position + 3}:" in error and "forced" in error


def test_insert_error_keeps_its_type_and_code_for_direct_callers(archive, tmp_path):
    db, sources = archive
    refuse(db, sources[4])
    path = tmp_path / "r.csv"
    path.write_bytes(encode(make_row(source) for source in sources[:9]))
    with closing(connect(db)) as database:
        with pytest.raises(sqlite3.IntegrityError) as caught:
            import_review_csv(database, path)
    assert caught.value.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_TRIGGER
    assert "row 6" in "".join(getattr(caught.value, "__notes__", []))


def test_commit_error_names_no_row(archive, tmp_path, capsys, monkeypatch):
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(encode(make_row(source) for source in sources[:9]))
    with faulty(monkeypatch, "commit", sqlite3.OperationalError("forced")):
        error = failed_closed(capsys, db, path)
    assert "forced" in error and "row" not in error


def test_identity_lookup_error_names_the_row(archive, tmp_path, capsys):
    db, sources = archive
    with closing(sqlite3.connect(db)) as database:
        database.execute("DROP TABLE review_batch_items")
        database.execute("CREATE TABLE review_batch_items(batch_id TEXT, ordinal INTEGER)")
        database.commit()
    path = tmp_path / "r.csv"
    path.write_bytes(encode([make_row(sources[0])]))
    with closing(sqlite3.connect(db)) as database:
        with pytest.raises(sqlite3.OperationalError) as caught:
            import_review_csv(database, path)
        assert not database.in_transaction
    assert "row 2" in "".join(getattr(caught.value, "__notes__", []))


def test_interruption_is_not_reported_as_a_refusal(archive, tmp_path, capsys, monkeypatch):
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(encode(make_row(source) for source in sources[:9]))
    from sovereign_workbench.cli import main
    with faulty(monkeypatch, 5, KeyboardInterrupt()):
        with pytest.raises(KeyboardInterrupt):
            main(["archive-review-import", str(path), "--state-db", str(db)])
    assert "failed closed" not in capsys.readouterr().err


@pytest.mark.parametrize("names", [
    [*REVIEW_COLUMNS, "surplus"], [*REVIEW_COLUMNS, REVIEW_COLUMNS[0]],
    [*REVIEW_COLUMNS, *(f"extra{i}" for i in range(50_000))]], ids=["one", "repeated", "many"])
def test_oversized_header_names_the_field_limit(tmp_path, capsys, names):
    path = tmp_path / "r.csv"
    path.write_bytes(",".join(names).encode() + b"\r\n")
    error = command(capsys, tmp_path / "new.db", path, code=3).err
    assert "columns do not match the frozen contract" in error and len(error) < 10_000
    names_limit(error, r"fields?", 27)
    assert "row 1 " in error and str(len(names)) in error
    assert [item.name for item in tmp_path.iterdir()] == ["r.csv"]


def test_header_of_the_right_size_does_not_mention_the_limit(tmp_path, capsys):
    path = tmp_path / "r.csv"
    path.write_bytes(",".join(["wrong", *REVIEW_COLUMNS[1:]]).encode() + b"\r\n")
    error = command(capsys, tmp_path / "new.db", path, code=3).err
    assert "missing: batch_id; unexpected: wrong" in error and "limit" not in error
