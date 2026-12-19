"""Workbench #5, Review CSV import only (design contract v0.2, SHA-256 c26bf559...).

Written before the fix, so many of these fail at 627497ea. The caps are provisional. Nothing
here measures or approves a memory or disk budget.
"""
import csv
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from sovereign_workbench import guarded_io, review_batches
from sovereign_workbench.cli import main
from sovereign_workbench.model import FileRecord
from sovereign_workbench.review_batches import (REVIEW_COLUMNS, admit, connect, create_next,
                                                import_review_csv, register_intake_root)

FILE_LIMIT = 8 * 1024 * 1024
# Counted as fed to the CSV parser, so a record's own line ending is included.
RECORD_LIMIT = 1024 * 1024
FIELD_LIMIT = 131_072  # characters
ROW_LIMIT = 5_000
STORED_LIMIT = 7 * 1024 * 1024
PROBLEM_LIMIT = 100

STORED_COLUMNS = ("source_id", "batch_id", "decision", "topic", "maturity", "authority",
                  "confidence", "privacy_status", "canonical_status", "review_note", "supersedes",
                  "replaced_by", "research_question", "reviewer")
REFUSED = (ValueError, OSError)
TREE = "\N{DECIDUOUS TREE}"  # four bytes in UTF-8


# --- databases and files -------------------------------------------------------------------

@pytest.fixture(scope="session")
def templates(tmp_path_factory):
    """5,001 sources in six batches: one database with no decisions, one with 400."""
    base = tmp_path_factory.mktemp("wb5")
    root = base / "archive"
    root.mkdir()
    records = [FileRecord(f"record-{i:04}.txt", hashlib.sha256(b"%d" % i).hexdigest(), 10,
                          "text/plain", 1, extraction_status="extracted")
               for i in range(ROW_LIMIT + 1)]
    with closing(connect(base / "none.db")) as database:
        register_intake_root(database, root, purpose="test", allowed_suffixes={".txt"})
        admit(database, root, records)
        while create_next(database, limit=1000):
            pass
        sources = database.execute(
            "SELECT i.batch_id,i.source_id,s.relative_path,s.source_sha256 FROM review_batch_items i "
            "JOIN review_sources s USING(source_id) JOIN review_batches b USING(batch_id) "
            "ORDER BY b.sequence,i.ordinal").fetchall()
    shutil.copyfile(base / "none.db", base / "existing.db")
    seed = base / "seed.csv"
    seed.write_bytes(encode([make_row(source, review_note="earlier") for source in sources[:400]]))
    with closing(connect(base / "existing.db")) as database:
        assert import_review_csv(database, seed) == 400
    assert decisions(base / "none.db") == 0 and decisions(base / "existing.db") == 400
    assert len(sources) == ROW_LIMIT + 1 and len({source[0] for source in sources}) == 6
    return base, sources


@pytest.fixture(params=["none", "existing"])
def archive(request, templates, tmp_path):
    base, sources = templates
    db = tmp_path / "state.db"
    shutil.copyfile(base / f"{request.param}.db", db)
    return db, sources


def make_row(source, **changes):
    row = dict.fromkeys(REVIEW_COLUMNS, "")
    row.update(batch_id=source[0], source_id=source[1], source_path=source[2], source_sha256=source[3],
               modified_ns="1", extraction_status="extracted", decision="APPROVE", topic="Other",
               maturity="Research", authority="No authority", confidence="LOW",
               privacy_status="Reviewed", canonical_status="UNRESOLVED", review_note="n", reviewer="R")
    row.update(changes)
    return row


def quoted(value):
    # csv.writer does not quote a lone CR in every Python version, so quote explicitly.
    return '"' + value.replace('"', '""') + '"' if any(c in value for c in ',"\r\n') else value


def encode(rows, *, header=True, eol="\r\n", bom=True):
    lines = [",".join(REVIEW_COLUMNS)] if header else []
    lines += [",".join(quoted(row[name]) for name in REVIEW_COLUMNS) for row in rows]
    return ((b"\xef\xbb\xbf" if header and bom else b"")
            + "".join(line + eol for line in lines).encode("utf-8"))


def decisions(db):
    with closing(sqlite3.connect(db)) as database:
        return database.execute("SELECT COUNT(*) FROM archive_review_decisions").fetchone()[0]


def every_row(db):
    """Contents of every table, through a separate connection. Says nothing about file size."""
    with closing(sqlite3.connect(db)) as database:
        tables = [row[0] for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {name: hashlib.sha256(repr(database.execute(
            f'SELECT * FROM "{name}" ORDER BY rowid').fetchall()).encode()).hexdigest()
            for name in tables}


def database_files(db):
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in db.parent.glob(db.name + "*")}


def direct(db, path):
    with closing(connect(db)) as database:
        return import_review_csv(database, path)


def command(capsys, db, path, code=0):
    result = main(["archive-review-import", str(path), "--state-db", str(db)])
    captured = capsys.readouterr()
    assert result == code, captured.err[:500]
    return captured


def names_limit(message, what, value, mib=None):
    """The refusal names the import, the kind of limit and its value (bytes or MiB)."""
    plain = message.replace(",", "").replace("_", "")
    assert "review csv" in plain.casefold(), message[:500]
    assert re.search(what, plain, re.I), message[:500]
    shown = [rf"\b{value}\b"] + ([rf"\b{mib} ?MiB\b"] if mib else [])
    assert re.search("|".join(shown), plain), message[:500]


def refused(db, path, what, value, mib=None):
    before = every_row(db)
    with pytest.raises(REFUSED) as caught:
        direct(db, path)
    names_limit(str(caught.value), what, value, mib)
    assert every_row(db) == before


# --- limits --------------------------------------------------------------------------------

def file_of(sources, size):
    rows = [make_row(source, model_summary="p" * 80_000) for source in sources[:104]]
    rows[-1]["model_summary"] = ""
    spare = size - len(encode(rows))
    assert 0 <= spare <= FIELD_LIMIT
    rows[-1]["model_summary"] = "p" * spare
    data = encode(rows)
    assert len(data) == size
    return data


@pytest.mark.parametrize("size", [FILE_LIMIT - 1, FILE_LIMIT])
def test_file_up_to_the_limit_is_accepted(archive, tmp_path, size):
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(file_of(sources, size))
    assert direct(db, path) == 104


def test_file_one_byte_over_is_refused(archive, tmp_path):
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(file_of(sources, FILE_LIMIT + 1))
    refused(db, path, r"\bfile\b|bytes", FILE_LIMIT, 8)


def test_oversized_file_is_refused_before_its_content_is_decoded(archive, tmp_path):
    db, _ = archive
    path = tmp_path / "r.csv"
    path.write_bytes(b"\xff" * (FILE_LIMIT + 1))  # reading it would give a decoding error instead
    refused(db, path, r"\bfile\b|bytes", FILE_LIMIT, 8)


PAD = ("model_summary", "proposed_topic", "proposed_maturity", "proposed_authority",
       "proposal_reason", "review_route", "route_reasons", "relationship_candidates")


def record_of(source, size):
    """One record of exactly ``size`` bytes, mostly embedded newlines, ending in CRLF."""
    row = make_row(source, **{name: "ab\n" * 40_000 for name in PAD}, extraction_status="")
    spare = size - len(encode([row], header=False))
    assert 0 <= spare <= FIELD_LIMIT
    row["extraction_status"] = "p" * spare
    assert len(encode([row], header=False)) == size
    return row


@pytest.mark.parametrize("size", [RECORD_LIMIT - 1, RECORD_LIMIT])
def test_multiline_record_up_to_the_limit_is_accepted(archive, tmp_path, size):
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(encode([make_row(sources[0]), record_of(sources[1], size), make_row(sources[2])]))
    assert direct(db, path) == 3


def test_multiline_record_one_byte_over_is_refused(archive, tmp_path):
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(encode([make_row(sources[0]), record_of(sources[1], RECORD_LIMIT + 1)]))
    refused(db, path, r"record|row", RECORD_LIMIT, 1)


def test_final_record_at_the_limit_without_a_newline_is_accepted(archive, tmp_path):
    """Exactly 1 MiB on disk: a missing final newline must not be counted as a byte."""
    db, sources = archive
    stored = ("privacy_status", "canonical_status", "review_note", "supersedes", "replaced_by",
              "research_question")
    row = make_row(sources[1], **{name: f"{name}\n" + "ab\r\n" * 28_000 + "end"
                                  for name in (*stored, "model_summary", "proposal_reason", "route_reasons")})
    record = encode([row], header=False).removesuffix(b"\r\n")
    row["relationship_candidates"] = "p" * (RECORD_LIMIT - len(record))
    record = encode([row], header=False).removesuffix(b"\r\n")
    assert len(record) == RECORD_LIMIT and not record.endswith((b"\r", b"\n"))
    assert max(map(len, row.values())) < FIELD_LIMIT and stored_size(row) < STORED_LIMIT
    path = tmp_path / "r.csv"
    path.write_bytes(encode([make_row(sources[0])]) + record)
    assert path.read_bytes()[-RECORD_LIMIT - 2:] == b"\r\n" + record
    assert direct(db, path) == 2
    with closing(sqlite3.connect(db)) as database:
        found = database.execute(f"SELECT decision_id,{','.join(STORED_COLUMNS)} FROM archive_review_decisions "
                                 "WHERE source_id=? ORDER BY rowid DESC LIMIT 1", (sources[1][1],)).fetchone()
    assert found[1:] == tuple(row[name] for name in STORED_COLUMNS)
    # The decision id hashes all 27 fields, so it also covers those not stored themselves.
    canonical = json.dumps(row, sort_keys=True, separators=(",", ":"))
    assert found[0] == hashlib.sha256(
        ("SOVEREIGN_WORKBENCH_ARCHIVE_REVIEW_V1\0" + canonical).encode()).hexdigest()


@pytest.mark.parametrize("character", ["x", TREE], ids=["ascii", "four-byte"])
def test_field_one_character_below_limit_is_accepted(archive, tmp_path, character):
    db, sources = archive
    note = character * 131_071
    assert len(note) == FIELD_LIMIT - 1
    row = make_row(sources[0], review_note=note)
    path = tmp_path / "r.csv"
    path.write_bytes(encode([row]))
    raw = path.read_bytes()
    assert raw.count(b"," + note.encode("utf-8") + b",") == 1
    assert len(raw) < RECORD_LIMIT < FILE_LIMIT and stored_size(row) < STORED_LIMIT
    assert direct(db, path) == 1
    assert stored_note(db, sources[0]) == note


@pytest.mark.parametrize("character", ["x", TREE], ids=["ascii", "four-byte"])
def test_field_at_the_character_limit_is_accepted(archive, tmp_path, character):
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(encode([make_row(sources[0], review_note=character * FIELD_LIMIT)]))
    assert direct(db, path) == 1


def test_field_one_character_over_is_refused(archive, tmp_path):
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(encode([make_row(sources[0], review_note="x" * (FIELD_LIMIT + 1))]))
    refused(db, path, r"field", FIELD_LIMIT)


@pytest.mark.parametrize("count", [ROW_LIMIT - 1, ROW_LIMIT])
def test_records_up_to_the_cap_import_across_batches(archive, tmp_path, count):
    db, sources = archive
    before = decisions(db)
    path = tmp_path / "r.csv"
    path.write_bytes(encode(make_row(source) for source in sources[:count]))
    assert len({source[0] for source in sources[:count]}) == 5
    assert direct(db, path) == count
    assert decisions(db) == before + count


@pytest.mark.parametrize("decided", [ROW_LIMIT + 1, 1], ids=["all-decided", "mostly-undecided"])
def test_one_record_over_the_cap_is_refused(archive, tmp_path, decided):
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(encode(make_row(source, decision="APPROVE" if i < decided else "")
                            for i, source in enumerate(sources)))
    refused(db, path, r"rows?\b|records?\b", ROW_LIMIT)


def test_undecided_records_at_the_cap_are_accepted(archive, tmp_path):
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(encode(make_row(source, decision="" if i else "APPROVE")
                            for i, source in enumerate(sources[:ROW_LIMIT])))
    assert direct(db, path) == 1


def test_cap_counts_records_not_physical_lines(archive, tmp_path):
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(encode(make_row(source, review_note="a\n\nb") for source in sources[:ROW_LIMIT]))
    assert direct(db, path) == ROW_LIMIT


def test_blank_lines_between_records_are_not_counted(archive, tmp_path):
    db, sources = archive
    lines = encode(make_row(source) for source in sources[:ROW_LIMIT]).split(b"\r\n")
    path = tmp_path / "r.csv"
    path.write_bytes(b"\r\n\r\n\n".join(lines))
    assert direct(db, path) == ROW_LIMIT


def test_parsing_stops_at_the_cap(archive, tmp_path):
    """A field that the parser itself refuses follows the first record over the cap."""
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(encode(make_row(source) for source in sources)
                     + encode([make_row(sources[0], review_note="x" * (FIELD_LIMIT + 1))], header=False))
    refused(db, path, r"rows?\b|records?\b", ROW_LIMIT)


# --- wrong number of fields, and how much is reported ---------------------------------------

def cut(row, fields):
    """A record with exactly ``fields`` fields."""
    values = [row[name] for name in REVIEW_COLUMNS] + ["extra"] * 5
    return ",".join(values[:fields]).encode() + b"\r\n"


@pytest.mark.parametrize("fields", [28, 32])
def test_excess_fields_are_refused_at_once(archive, tmp_path, fields):
    db, sources = archive
    before = every_row(db)
    path = tmp_path / "r.csv"
    path.write_bytes(encode([make_row(sources[0]), make_row(sources[1], confidence="EARLIER")])
                     + cut(make_row(sources[2]), fields)
                     + encode([make_row(sources[3], confidence="LATER")], header=False))
    with pytest.raises(ValueError) as caught:
        direct(db, path)
    message = str(caught.value)
    assert every_row(db) == before
    assert "EARLIER" not in message and "LATER" not in message
    names_limit(message, r"fields?", 27)
    assert "row 4" in message


def test_parsing_stops_at_excess_fields(archive, tmp_path):
    db, sources = archive
    before = every_row(db)
    path = tmp_path / "r.csv"
    path.write_bytes(encode([make_row(sources[0])]) + cut(make_row(sources[1]), 28)
                     + encode([make_row(sources[2], review_note="x" * (FIELD_LIMIT + 1))], header=False))
    with pytest.raises(ValueError) as caught:
        direct(db, path)
    names_limit(str(caught.value), r"fields?", 27)
    assert every_row(db) == before


def test_short_rows_are_reported_with_the_other_problems(archive, tmp_path):
    db, sources = archive
    before = every_row(db)
    path = tmp_path / "r.csv"
    path.write_bytes(encode([make_row(sources[0])]) + cut(make_row(sources[1]), 26)
                     + encode([make_row(sources[2], confidence="0.8")], header=False)
                     + cut(make_row(sources[3]), 20))
    with pytest.raises(ValueError) as caught:
        direct(db, path)
    message = str(caught.value)
    assert "3 problem(s); nothing was imported" in message
    for label in ("row 3 ", "row 4 ", "row 5 "):
        assert label in message
    assert message.count("wrong number of fields") == 2 and "confidence '0.8'" in message
    assert every_row(db) == before


@pytest.mark.parametrize("fields", [1, 2, 3, 4])
def test_very_short_rows_are_reported_not_crashed_on(archive, tmp_path, fields):
    db, sources = archive
    before = every_row(db)
    path = tmp_path / "r.csv"
    path.write_bytes(encode([]) + cut(make_row(sources[0]), fields))
    with pytest.raises(ValueError, match="nothing was imported") as caught:
        direct(db, path)
    assert "wrong number of fields" in str(caught.value)
    assert every_row(db) == before


@pytest.mark.parametrize("count", [PROBLEM_LIMIT, PROBLEM_LIMIT + 1, 400])
def test_only_the_first_hundred_problems_are_listed(archive, tmp_path, count):
    db, sources = archive
    before = every_row(db)
    path = tmp_path / "r.csv"
    path.write_bytes(encode([]) + b"".join(cut(make_row(source), 26) for source in sources[:count]))
    with pytest.raises(ValueError) as caught:
        direct(db, path)
    message = str(caught.value)
    assert every_row(db) == before
    assert f"{count} problem(s)" in message.replace(",", "")
    assert message.count("wrong number of fields") == min(count, PROBLEM_LIMIT)
    assert "row 2 " in message and f"row {PROBLEM_LIMIT + 1} " in message
    assert f"row {PROBLEM_LIMIT + 2} " not in message


@pytest.mark.parametrize("field", ["confidence", "source_path"])
def test_long_values_are_shortened_in_problems(archive, tmp_path, field):
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(encode([make_row(sources[0], **{"confidence": "bad",
                                                     field: "START" + "z" * 100_000})]))
    with pytest.raises(ValueError) as caught:
        direct(db, path)
    message = str(caught.value)
    assert "START" in message
    assert len(message) < 2_000


# --- CSV text ------------------------------------------------------------------------------

TEXT = {
    "lf": "a\nb", "crlf": "a\r\nb", "cr": "a\rb", "mixed": "a\r\nb\rc\nd\n\re",
    "blank-lines": "a\n\n\nb\r\n\r\nc", "blank-lines-around": "\n\nx\n\n",
    "commas-and-quotes": 'say "hi", then ""bye""\n"end"',
    "looks-like-a-record": 'x\r\n"a,b",c\r\n',
    "not-line-endings": "a\x0bb\x0cc\x1cd\x85e f g",
    "four-byte": f"{TREE}\n{TREE}",
}


def stored_note(db, source):
    with closing(sqlite3.connect(db)) as database:
        return database.execute("SELECT review_note FROM archive_review_decisions WHERE source_id=? "
                                "ORDER BY rowid DESC LIMIT 1", (source[1],)).fetchone()[0]


@pytest.mark.parametrize("bom", [True, False], ids=["bom", "no-bom"])
@pytest.mark.parametrize("eol", ["\r\n", "\n", "\r"], ids=["crlf", "lf", "cr"])
def test_quoted_text_is_stored_exactly(archive, tmp_path, eol, bom):
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(encode([make_row(source, review_note=value)
                             for source, value in zip(sources, TEXT.values())], eol=eol, bom=bom))
    assert direct(db, path) == len(TEXT)
    for source, (name, value) in zip(sources, TEXT.items()):
        assert stored_note(db, source) == value, name


def test_unquoted_separators_do_not_split_records(archive, tmp_path):
    db, sources = archive
    value = "a\x0bb\x0cc\x1cd\x85e f"
    data = encode([make_row(sources[0], review_note=value), make_row(sources[1])])
    assert b'"' not in data
    path = tmp_path / "r.csv"
    path.write_bytes(data)
    assert direct(db, path) == 2
    assert stored_note(db, sources[0]) == value


@pytest.mark.parametrize("boundary", [8192, 65536])
def test_text_is_exact_across_read_boundaries(archive, tmp_path, boundary):
    db, sources = archive
    path = tmp_path / "r.csv"
    first = b"\r\n" + TREE.encode()
    for shift in range(-16, 5):
        row = make_row(sources[0], review_note=f'\r\n{TREE}\r\n\r"x|{shift}')
        row["model_summary"] = "p" * (boundary + shift - encode([row]).index(first))
        data = encode([row])
        assert data.index(first) == boundary + shift
        path.write_bytes(data)
        assert direct(db, path) == 1
        assert stored_note(db, sources[0]) == row["review_note"]


def test_row_numbers_count_records(archive, tmp_path):
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(encode([make_row(sources[0], review_note="1\n2\n\n4")]) + b"\r\n\r\n"
                     + encode([make_row(sources[1], confidence="bad")], header=False))
    with pytest.raises(ValueError, match=r"row 3 \("):
        direct(db, path)


def test_real_shaped_export_imports_once(archive, tmp_path):
    db, sources = archive
    before = decisions(db)
    path = tmp_path / "r.csv"
    path.write_bytes(encode(make_row(source) for source in sources[:400]))
    assert direct(db, path) == 400
    assert direct(db, path) == 0
    assert decisions(db) == before + 400


# --- stored bytes and whole-import rollback --------------------------------------------------

def stored_size(row):
    # decision_id is 64 characters and decided_at 27. reviewer is stored stripped.
    return 64 + 27 + sum(len((row[name].strip() if name == "reviewer" else row[name]).encode())
                         for name in STORED_COLUMNS)


def rows_storing(sources, total, filler="n"):
    rows = [make_row(source, review_note=filler * (70_000 // len(filler.encode())), reviewer="  R  ")
            for source in sources[:104]]
    rows[-1]["review_note"] = "n"
    rows[-1]["review_note"] = "n" * (1 + total - sum(map(stored_size, rows)))
    assert 0 < len(rows[-1]["review_note"]) <= FIELD_LIMIT - 1
    assert sum(map(stored_size, rows)) == total
    return rows


@pytest.mark.parametrize("filler", ["n", "é", TREE], ids=["ascii", "two-byte", "four-byte"])
@pytest.mark.parametrize("total", [STORED_LIMIT - 1, STORED_LIMIT])
def test_stored_bytes_up_to_the_budget_are_accepted(archive, tmp_path, total, filler):
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(encode(rows_storing(sources, total, filler)))
    assert path.stat().st_size <= FILE_LIMIT
    with closing(connect(db)) as database:
        last = database.execute("SELECT COALESCE(MAX(rowid),0) FROM archive_review_decisions").fetchone()[0]
        assert import_review_csv(database, path) == 104
        columns = [row[1] for row in database.execute("PRAGMA table_info(archive_review_decisions)")]
        size = " + ".join(f"LENGTH(CAST({name} AS BLOB))" for name in columns)
        assert database.execute(f"SELECT SUM({size}) FROM archive_review_decisions WHERE rowid>?",
                                (last,)).fetchone()[0] == total
        assert import_review_csv(database, path) == 0


# No test can cross the budget at the first row: one record is at most 1 MiB, the budget is 7 MiB.
@pytest.mark.parametrize("extra", [0, 52, 103], ids=["first", "middle", "last"])
def test_one_stored_byte_over_the_budget_rolls_back(archive, tmp_path, extra):
    db, sources = archive
    rows = rows_storing(sources, STORED_LIMIT)
    rows[extra]["review_note"] += "n"
    path = tmp_path / "r.csv"
    path.write_bytes(encode(rows))
    assert path.stat().st_size <= FILE_LIMIT
    refused(db, path, r"stor", STORED_LIMIT, 7)


def test_budget_is_checked_before_the_insert_that_would_cross_it(archive, tmp_path, monkeypatch):
    """Row 104 crosses the budget and 100 small rows follow it."""
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(encode(rows_storing(sources, STORED_LIMIT + 1)
                            + [make_row(source) for source in sources[104:204]]))
    assert path.stat().st_size <= FILE_LIMIT
    before = every_row(db)
    with faulty(monkeypatch, None, None), closing(connect(db)) as database:
        with pytest.raises(REFUSED) as caught:
            import_review_csv(database, path)
        assert database.seen <= 103
        assert not database.in_transaction
    names_limit(str(caught.value), r"stor", STORED_LIMIT, 7)
    assert every_row(db) == before


def test_rows_already_stored_still_count_towards_the_budget(archive, tmp_path):
    db, sources = archive
    rows = rows_storing(sources, STORED_LIMIT + 1)
    first = tmp_path / "first.csv"
    first.write_bytes(encode(rows[:60]))
    assert direct(db, first) == 60
    path = tmp_path / "r.csv"
    path.write_bytes(encode(rows))
    refused(db, path, r"stor", STORED_LIMIT, 7)


class Faulty(sqlite3.Connection):
    """Raises after a chosen decision insert has really run, or instead of the commit."""
    at = error = None
    seen = 0

    def execute(self, sql, *args):
        result = super().execute(sql, *args)
        if "INTO archive_review_decisions" in sql:
            self.seen += 1
            if self.seen == self.at:
                raise self.error
        return result

    def commit(self):
        if self.at == "commit" and self.in_transaction:
            raise self.error
        super().commit()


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


def after_failure(db, path, before):
    assert every_row(db) == before
    assert direct(db, path) == 9  # the same file then imports whole


@pytest.mark.parametrize("route", ["direct", "command"])
@pytest.mark.parametrize("at", [1, 5, 9, "commit"])
@pytest.mark.parametrize("error", [sqlite3.OperationalError, KeyboardInterrupt],
                         ids=["sqlite-error", "interrupt"])
def test_failure_part_way_rolls_back_everything(archive, tmp_path, monkeypatch, route, at, error):
    db, sources = archive
    before = every_row(db)
    path = tmp_path / "r.csv"
    path.write_bytes(encode(make_row(source) for source in sources[:9]))
    with faulty(monkeypatch, at, error("forced")):
        if route == "direct":
            with closing(connect(db)) as database:
                with pytest.raises((Exception, KeyboardInterrupt)):
                    import_review_csv(database, path)
                assert not database.in_transaction, "the import left its transaction open"
                database.at = None
                database.commit()  # a caller's later commit must not save a partial import
        elif error is KeyboardInterrupt:
            with pytest.raises(KeyboardInterrupt):
                main(["archive-review-import", str(path), "--state-db", str(db)])
        else:
            try:  # how it is reported is checked separately
                assert main(["archive-review-import", str(path), "--state-db", str(db)]) == 3
            except sqlite3.Error:
                pass
    after_failure(db, path, before)


@pytest.mark.parametrize("position", [0, 4, 8], ids=["first", "middle", "last"])
def test_insert_refused_by_sqlite_rolls_back_everything(archive, tmp_path, position):
    db, sources = archive
    with closing(sqlite3.connect(db)) as database:
        database.execute("CREATE TRIGGER forced BEFORE INSERT ON archive_review_decisions WHEN "
                         f"NEW.source_id='{sources[position][1]}' BEGIN SELECT RAISE(ABORT,'forced'); END")
        database.commit()
    before = every_row(db)
    path = tmp_path / "r.csv"
    path.write_bytes(encode(make_row(source) for source in sources[:9]))
    with closing(connect(db)) as database:
        with pytest.raises(Exception, match="forced|nothing was imported"):
            import_review_csv(database, path)
        assert not database.in_transaction
    with closing(sqlite3.connect(db)) as database:
        database.execute("DROP TRIGGER forced")
        database.commit()
    after_failure(db, path, before)


def test_full_database_rolls_back_everything(archive, tmp_path):
    db, sources = archive
    before = every_row(db)
    path = tmp_path / "r.csv"
    path.write_bytes(encode(make_row(source, review_note="n" * 50_000) for source in sources[:9]))
    with closing(connect(db)) as database:
        pages = database.execute("PRAGMA page_count").fetchone()[0]
        database.execute(f"PRAGMA max_page_count={pages + 40}")
        with pytest.raises(Exception, match="full|nothing was imported"):
            import_review_csv(database, path)
        assert not database.in_transaction
    after_failure(db, path, before)


def test_callers_open_transaction_is_left_alone(archive, tmp_path):
    db, sources = archive
    before = decisions(db)
    path = tmp_path / "r.csv"
    path.write_bytes(encode(make_row(source) for source in sources[:9]))
    with closing(connect(db)) as database:
        database.execute("BEGIN IMMEDIATE")
        database.execute("INSERT INTO archive_import_exclusions VALUES('mine','r','p',1,1,"
                         "'OVER_SIZE_LIMIT',1,'now')")
        with pytest.raises((ValueError, RuntimeError, sqlite3.Error)):
            import_review_csv(database, path)
        assert database.in_transaction
        database.commit()
        assert database.execute("SELECT COUNT(*) FROM archive_import_exclusions "
                                "WHERE exclusion_id='mine'").fetchone()[0] == 1
    assert decisions(db) == before


# --- the command line -----------------------------------------------------------------------

def oversized(sources, kind):
    if kind == "file":
        return file_of(sources, FILE_LIMIT + 1), (r"\bfile\b|bytes", FILE_LIMIT, 8)
    if kind == "record":
        return encode([record_of(sources[0], RECORD_LIMIT + 1)]), (r"record|row", RECORD_LIMIT, 1)
    return encode(make_row(source) for source in sources), (r"rows?\b|records?\b", ROW_LIMIT)


@pytest.mark.parametrize("kind", ["file", "record", "rows"])
def test_early_refusal_leaves_database_files_alone(archive, tmp_path, capsys, kind):
    db, sources = archive
    data, limit = oversized(sources, kind)
    path = tmp_path / "r.csv"
    path.write_bytes(data)
    before = database_files(db)
    assert list(before) == ["state.db"]
    names_limit(command(capsys, db, path, code=3).err, *limit)
    assert database_files(db) == before


@pytest.mark.parametrize("kind", ["file", "record", "rows"])
def test_early_refusal_creates_no_database(templates, tmp_path, capsys, kind):
    data, _ = oversized(templates[1], kind)
    path = tmp_path / "r.csv"
    path.write_bytes(data)
    command(capsys, tmp_path / "new.db", path, code=3)
    assert [item.name for item in tmp_path.iterdir()] == ["r.csv"]


def test_field_limit_is_reported_without_a_traceback(archive, tmp_path, capsys):
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(encode([make_row(sources[0], review_note="x" * (FIELD_LIMIT + 1))]))
    error = command(capsys, db, path, code=3).err
    assert error.startswith("workbench failed closed: ")
    names_limit(error, r"field", FIELD_LIMIT)


def test_sqlite_error_is_reported_without_a_traceback(archive, tmp_path, capsys, monkeypatch):
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(encode(make_row(source) for source in sources[:9]))
    with faulty(monkeypatch, 5, sqlite3.OperationalError("forced")):
        error = command(capsys, db, path, code=3).err
    assert error.startswith("workbench failed closed: ") and "nothing was imported" in error


# --- paths ---------------------------------------------------------------------------------

@pytest.mark.parametrize("given", ["r.csv", "./r.csv", "../r.csv", "folder/../r.csv",
                                   "../here/folder/../../here/r.csv", "with space/révue 樹.csv"],
                         ids=["plain", "dot", "parent", "folder-parent", "several-parents", "space-unicode"])
def test_ordinary_relative_paths_work(archive, tmp_path, monkeypatch, capsys, given):
    db, sources = archive
    here = tmp_path / "here"
    for folder in (here / "folder", here / "with space"):
        folder.mkdir(parents=True)
    Path(os.path.normpath(here / given)).write_bytes(encode([make_row(sources[0])]))
    monkeypatch.chdir(here)
    assert json.loads(command(capsys, db, given.replace("/", os.sep)).out)["imported"] == 1


def link_folder(link, target):
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("given", ["link/r.csv", "link/../r.csv", "link/inner/../r.csv"],
                         ids=["parent", "before-dotdot", "above-dotdot"])
def test_linked_folders_are_refused(archive, tmp_path, monkeypatch, capsys, given):
    db, sources = archive
    here, other = tmp_path / "here", tmp_path / "other"
    here.mkdir()
    (other / "real" / "inner").mkdir(parents=True)
    for folder in (here, other, other / "real"):
        (folder / "r.csv").write_bytes(encode([make_row(sources[0])]))
    link_folder(here / "link", other / "real")
    monkeypatch.chdir(here)
    before = decisions(db)
    command(capsys, db, given.replace("/", os.sep), code=3)
    assert decisions(db) == before


def test_linked_file_is_refused(archive, tmp_path, capsys):
    db, sources = archive
    (tmp_path / "r.csv").write_bytes(encode([make_row(sources[0])]))
    try:
        (tmp_path / "link.csv").symlink_to(tmp_path / "r.csv")
    except OSError:
        pytest.skip("this account cannot create file symlinks")
    before = decisions(db)
    command(capsys, db, tmp_path / "link.csv", code=3)
    assert decisions(db) == before


def test_folder_is_refused(archive, tmp_path, capsys):
    db, _ = archive
    (tmp_path / "folder").mkdir()
    command(capsys, db, tmp_path / "folder", code=3)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO needs POSIX")
def test_fifo_is_refused_promptly(archive, tmp_path):
    db, _ = archive
    fifo = tmp_path / "pipe.csv"
    os.mkfifo(fifo)
    environment = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, sys.path)))
    done = subprocess.run([sys.executable, "-B", "-m", "sovereign_workbench.cli", "archive-review-import",
                           str(fifo), "--state-db", str(db)], env=environment, capture_output=True,
                          timeout=20)
    assert done.returncode == 3 and b"Traceback" not in done.stderr


def test_file_that_grows_while_being_read_is_refused(archive, tmp_path, monkeypatch):
    db, sources = archive
    path = tmp_path / "r.csv"
    path.write_bytes(encode([make_row(sources[0])]))
    original = guarded_io._open_regular

    @contextmanager
    def growing(target, limit):
        with original(target, limit) as opened:
            with path.open("ab") as stream:
                stream.write(b"\r\n")
            yield opened

    monkeypatch.setattr(guarded_io, "_open_regular", growing)
    before = decisions(db)
    with pytest.raises(REFUSED):
        direct(db, path)
    assert decisions(db) == before


def test_parser_field_limit_is_left_at_the_default():
    """The 131,072-character limit is Python's own, and is process-wide."""
    assert csv.field_size_limit() == FIELD_LIMIT
