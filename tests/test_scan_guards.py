import io
import sys
from types import SimpleNamespace

import pytest
from sovereign_workbench import companion, package, repository_artifacts, extract


def test_private_output_preserves_sibling(tmp_path):
    target = tmp_path / "out"
    sibling = tmp_path / "out.tmp"
    sibling.write_bytes(b"keep")
    package.write_review_package({}, target)
    assert sibling.read_bytes() == b"keep"


def test_companion_denies_unlisted_before_open(tmp_path):
    cfg = companion.CompanionConfig(tmp_path / "db", tmp_path / "staging", "token")
    with pytest.raises(companion.CompanionError):
        companion.CompanionService(cfg).plan(dict(source_path=str(tmp_path/"missing"), staging_root=str(tmp_path)))


def test_pdf_stops_at_limit(monkeypatch):
    def pages():
        yield SimpleNamespace(extract_text=lambda: "page")
        raise AssertionError("extra page")
    monkeypatch.setitem(sys.modules, "pypdf", SimpleNamespace(PdfReader=lambda _: SimpleNamespace(pages=pages())))
    assert extract.extract_text_from_bytes(b"", ".pdf", max_chars=4) == ("page", "extracted")


def test_regular_files_only(tmp_path):
    with pytest.raises((ValueError, OSError)):
        repository_artifacts._file_hash(tmp_path)
