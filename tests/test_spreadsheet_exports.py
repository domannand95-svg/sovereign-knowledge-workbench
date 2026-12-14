"""Review export contract. Read bytes and XML only, never evaluate cells."""
import csv
import sqlite3
from contextlib import closing
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest

from sovereign_workbench import review_batches as rb


@pytest.fixture
def batch():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(rb.SCHEMA)
        db.execute("INSERT INTO review_batches VALUES ('batch',1,1,'digest','today')")
        db.execute("INSERT INTO review_sources VALUES "
                   "('one','local','notes.txt','digest',1,123,'extracted','batched','today')")
        db.execute("INSERT INTO review_batch_items VALUES ('batch',1,'one')")
        db.execute("INSERT INTO archive_review_routes VALUES "
                   "('one','batch','MANUAL_REVIEW_REQUIRED','Review',0.75,'digest','today')")
        yield db


PREFIXES = ["=", "+", "-", "@", "\t=", "\r=", "  =", "\t", "\r", "  \t", "  \r"]


def label(db, text):
    db.execute("UPDATE review_sources SET relative_path=?", (text,))
    db.execute("INSERT INTO archive_review_candidates VALUES "
               "('one','batch',?,'Guide','Draft','Local',?,'digest')", (text, text))


@pytest.mark.parametrize("prefix", PREFIXES + ["", "  ", "Part\t"])
def test_csv_output(batch, tmp_path, prefix):
    text = prefix + "sample"
    label(batch, text)
    output = rb.export_review_csv(batch, "batch", tmp_path / "review.csv")
    with output.open(encoding="utf-8-sig", newline="") as stream:
        row, = csv.DictReader(stream)
    assert tuple(row) == rb.REVIEW_COLUMNS
    expected = "'" + text if prefix in PREFIXES else text
    assert row["source_path"] == row["proposal_reason"] == expected
    assert row["model_summary"] == rb.NOT_STORED_SUMMARY
    assert row["classification_confidence"] == "0.75"


def test_explicit_text_writer_on_both_sheets(batch, tmp_path, monkeypatch):
    from xlsxwriter.worksheet import Worksheet

    label(batch, "notes.txt")
    writes = []
    original = Worksheet.write_string

    def record(sheet, row, col, value, *args, **kwargs):
        if row == 1 and value:
            writes.append((sheet.name, col, value))
        return original(sheet, row, col, value, *args, **kwargs)

    monkeypatch.setattr(Worksheet, "write_string", record)
    rb.export_review_xlsx(batch, "batch", tmp_path / "review.xlsx")
    for name, path_col, summary_col in [("Review Ledger", 2, 6), ("Review Queue", 0, 1)]:
        assert (name, path_col, "notes.txt") in writes
        assert (name, summary_col, rb.NOT_STORED_SUMMARY) in writes


def content(cell):
    return "".join(t.text or "" for t in cell.findall(".//{*}t")).replace("_x000D_", "\r")


@pytest.mark.parametrize("prefix", PREFIXES + ["", "  ", "001"])
def test_xlsx_serialized_types_and_layout(batch, tmp_path, prefix):
    text = prefix + "sample"
    label(batch, text)
    output = rb.export_review_xlsx(batch, "batch", tmp_path / "review.xlsx")
    with ZipFile(output) as archive:
        book = ET.fromstring(archive.read("xl/workbook.xml"))
        assert [s.get("name") for s in book.findall(".//{*}sheet")] == [
            "Review Ledger", "Review Queue", "Instructions"]
        for number in (1, 2):
            xml = ET.fromstring(archive.read(f"xl/worksheets/sheet{number}.xml"))
            header, data = xml.findall(".//{*}sheetData/{*}row")
            assert xml.find(".//{*}autoFilter") is not None
            assert xml.find(".//{*}pane").get("state") == "frozen"
            assert xml.find(".//{*}dataValidations") is not None
            names = [content(c) for c in header]
            if number == 1:
                assert tuple(names) == rb.REVIEW_COLUMNS
            else:
                assert names == ["source_path", "model_summary", "proposed_topic",
                                 "proposed_maturity", "classification_confidence", "review_route",
                                 "route_reasons", "relationship_candidates", "selection_basis",
                                 "decision", "review_note", "reviewer"]
            assert len(names) == len(data)
            cells = dict(zip(names, data))
            for name, cell in cells.items():
                assert cell.find("{*}f") is None
                if name in ("modified_ns", "classification_confidence"):
                    assert cell.get("t", "n") == "n"
                    assert cell.findtext("{*}v") == ("123" if name == "modified_ns" else "0.75")
                elif name == "decision":
                    assert len(cell) == 0
                elif len(cell):
                    assert cell.get("t") == "inlineStr"
            assert content(cells["source_path"]) == text
            assert content(cells["model_summary"]) == rb.NOT_STORED_SUMMARY
            if number == 1:
                assert content(cells["proposal_reason"]) == text
