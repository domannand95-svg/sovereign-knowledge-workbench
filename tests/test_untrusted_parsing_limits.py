"""Workbench #7 (PDF parsing), #9 (BKI validation) and #12 (plugin input), with real processes."""
import hashlib
import json
import os
import sys
import time
import zlib
from pathlib import Path

import pytest

from sovereign_workbench import adapters, extract, pdf_worker, plugins
from sovereign_workbench.bounded_worker import MIB
from sovereign_workbench.guarded_io import private_copy
from sovereign_workbench.intake import scan_files


def pdf(streams):
    count, font = len(streams), 3 + 2 * len(streams)
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               f"<< /Type /Pages /Kids [{' '.join(f'{3 + 2 * i} 0 R' for i in range(count))}] /Count {count} >>".encode()]
    for i, stream in enumerate(streams):
        packed = zlib.compress(stream, 9)
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {4 + 2 * i} 0 R "
                       f"/Resources << /Font << /F1 {font} 0 R >> >> >>".encode())
        objects.append(b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(packed) + packed + b"\nendstream")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    start = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return bytes(out + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, start))


def page(text):
    return f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()


needs_pypdf = pytest.mark.skipif(extract.find_spec("pypdf") is None, reason="needs pypdf")


# ---- #7


@needs_pypdf
def test_pdf_text_is_unchanged_by_isolation():
    data = pdf([page(f"PAGE-{n}") for n in range(5)])
    text, status = extract.extract_text_from_bytes(data, ".pdf")
    assert (text.split(), status) == ([f"PAGE-{n}" for n in range(5)], "extracted")
    assert extract.extract_text_from_bytes(data, ".pdf", max_chars=6) == ("PAGE-0", "extracted")
    assert extract.extract_text_from_bytes(b"not a pdf", ".pdf") == (None, "pdf_extraction_failed")


@needs_pypdf
def test_many_page_pdf_stops_at_the_page_limit():
    text, status = extract.extract_text_from_bytes(pdf([page("x")] * (pdf_worker.MAX_PAGES + 50)), ".pdf")
    assert status == "extracted" and text.count("x") == pdf_worker.MAX_PAGES


@needs_pypdf
def test_object_count_is_refused_before_pages_are_read(monkeypatch):
    from pypdf import PdfReader
    from io import BytesIO
    reader = PdfReader(BytesIO(pdf([page("x")] * 3)))
    monkeypatch.setattr(pdf_worker, "MAX_OBJECTS", 9)
    pdf_worker.check_objects(reader)  # nine objects: catalog, pages, 3 pages, 3 streams, font
    monkeypatch.setattr(pdf_worker, "MAX_OBJECTS", 8)
    with pytest.raises(pdf_worker.PdfLimit):
        pdf_worker.check_objects(reader)


@needs_pypdf
def test_over_budget_pdf_becomes_a_bounded_intake_failure(tmp_path, monkeypatch):
    # A few kilobytes that decompress to many small text operations.
    data = pdf([b"BT /F1 12 Tf " + b"(a) Tj " * 1_500_000 + b"ET"] * 20)
    assert len(data) < 2 * MIB
    monkeypatch.setattr(extract.PdfBudget, "per_file_seconds", 3.0)
    (tmp_path / "a-hostile.pdf").write_bytes(data)
    (tmp_path / "b-note.txt").write_text("still read")
    started = time.monotonic()
    first, second = scan_files(tmp_path)
    assert time.monotonic() - started < 15
    assert (first.extracted_text, first.extraction_status) == (None, "pdf_limits_exceeded")
    assert first.sha256 == hashlib.sha256(data).hexdigest()
    assert second.extracted_text == "still read"


@needs_pypdf
def test_pdf_parser_memory_is_limited(monkeypatch):
    data = pdf([b" " * (60 * MIB) + page("end")])  # about 60 KB on disk
    assert len(data) < MIB
    monkeypatch.setattr(extract, "PDF_MEMORY_BYTES", 96 * MIB)
    text, status = extract.extract_text_from_bytes(data, ".pdf")
    assert text is None and status in {"pdf_limits_exceeded", "pdf_extraction_failed"}


@needs_pypdf
def test_batch_budget_is_shared_between_files():
    budget = extract.PdfBudget(20.0)
    data = pdf([page("x")])
    assert extract.extract_text_from_bytes(data, ".pdf", pdf_budget=budget)[1] == "extracted"
    assert budget.remaining < 20.0
    budget.remaining = 0
    assert extract.extract_text_from_bytes(data, ".pdf", pdf_budget=budget) == (None, "pdf_batch_budget_exhausted")


# ---- #9


def bki_child(tmp_path, monkeypatch, body):
    """A stand-in BKI checkout whose CLI is a real child process."""
    package = tmp_path / "bki" / "tooling" / "normalization"
    package.mkdir(parents=True)
    for folder in (package, package.parent):
        (folder / "__init__.py").write_text("")
    (package / "cli.py").write_text(
        "import hashlib,json,sys\n"
        "args=dict(zip(sys.argv[1::2],sys.argv[2::2]))\n"
        "h=lambda n: hashlib.sha256(open(args[n],'rb').read()).hexdigest()\n"
        "result={'contract_version':'bki.validation.v1','validator_version':'1','executed_at_utc':'2026-10-23T00:00:00Z',"
        "'source_sha256':h('--source'),'candidate_sha256':h('--candidate'),'source_document_id':None,"
        "'candidate_document_id':None,'outcome':'PASS \\u2014 COMPLIANT','error_code':None,'classification_log':[],'diff':''}\n"
        + body)
    monkeypatch.setenv("SKW_PYTHON", sys.executable)
    source, candidate = tmp_path / "source.md", tmp_path / "candidate.md"
    source.write_bytes(b"source"), candidate.write_bytes(b"candidate")
    return source, candidate, tmp_path / "bki"


PRINT = "sys.stdout.buffer.write(json.dumps(result).encode())\n"


def test_bki_real_child_validates_private_copies(tmp_path, monkeypatch):
    log = tmp_path / "seen"
    source, candidate, root = bki_child(
        tmp_path, monkeypatch, f"open({str(log)!r},'w').write(args['--source'])\n" + PRINT)
    result = adapters.validate_with_bki(source, candidate, root)
    assert result["source_sha256"] == hashlib.sha256(b"source").hexdigest()
    seen = Path(log.read_text())
    assert seen.name == source.name and seen != source and not seen.parent.exists()


def test_bki_original_swapped_and_restored_cannot_reach_the_child(tmp_path, monkeypatch):
    source = tmp_path / "source.md"
    source, candidate, root = bki_child(tmp_path, monkeypatch, f"open({str(source)!r},'wb').write(b'other')\n" + PRINT)
    with pytest.raises(adapters.AdapterError, match="changed during validation"):
        adapters.validate_with_bki(source, candidate, root)


@pytest.mark.parametrize("body,limit", [
    ("while True: sys.stdout.buffer.write(b'x'*65536)", "output"),
    ("while True: sys.stderr.write('x'*65536)", "output"),
    ("import time; time.sleep(60)", "time"),
])
def test_bki_child_is_stopped(tmp_path, monkeypatch, body, limit):
    monkeypatch.setattr(adapters, "BKI_CHILD_SECONDS", 4.0)
    monkeypatch.setattr(adapters, "BKI_MAX_OUTPUT_BYTES", MIB)
    source, candidate, root = bki_child(tmp_path, monkeypatch, body)
    started = time.monotonic()
    with pytest.raises(adapters.AdapterError, match=f"{limit} limit"):
        adapters.validate_with_bki(source, candidate, root)
    assert time.monotonic() - started < 20


def test_bki_refuses_special_linked_and_oversized_inputs(tmp_path, monkeypatch):
    monkeypatch.setattr(adapters, "BKI_MAX_INPUT_BYTES", 10)
    source, candidate, root = bki_child(tmp_path, monkeypatch, PRINT)
    with pytest.raises(OSError):
        adapters.validate_with_bki(tmp_path / "bki", candidate, root)
    source.write_bytes(b"x" * 11)
    with pytest.raises(OSError):
        adapters.validate_with_bki(source, candidate, root)
    link = tmp_path / "link.md"
    try:
        link.symlink_to(candidate)
    except OSError:
        pytest.skip("creating symlinks unavailable")
    with pytest.raises(OSError):
        adapters.validate_with_bki(link, candidate, root)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="Unix FIFO")
def test_bki_refuses_a_fifo_immediately(tmp_path, monkeypatch):
    source, candidate, root = bki_child(tmp_path, monkeypatch, PRINT)
    source.unlink()
    os.mkfifo(source)
    started = time.monotonic()
    with pytest.raises(OSError):
        adapters.validate_with_bki(source, candidate, root)
    assert time.monotonic() - started < 10


def test_bki_total_deadline_covers_a_read_that_never_returns(tmp_path, monkeypatch):
    from sovereign_workbench import guarded_io
    source, candidate, root = bki_child(tmp_path, monkeypatch, PRINT)
    monkeypatch.setattr(guarded_io, "_READER", "import time; time.sleep(60)")
    monkeypatch.setattr(adapters, "BKI_TOTAL_SECONDS", 2.0)
    started = time.monotonic()
    with pytest.raises(adapters.AdapterError, match="time limit"):
        adapters.validate_with_bki(source, candidate, root)
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("change", ["items", "deep", "log", "text"])
def test_bki_output_structure_is_limited(tmp_path, monkeypatch, change):
    body = {"items": "sys.stdout.write('['+'0,'*200000+'0]')\n",
            "deep": "sys.stdout.write('['*90000)\n",
            "log": "result['classification_log']=['A|NONE|x']*50001\n" + PRINT,
            "text": "result['validator_version']='x'*1025\n" + PRINT}[change]
    source, candidate, root = bki_child(tmp_path, monkeypatch, body)
    with pytest.raises(adapters.AdapterError):
        adapters.validate_with_bki(source, candidate, root)


def test_bki_commas_inside_a_large_diff_are_not_counted_as_structure(tmp_path, monkeypatch):
    source, candidate, root = bki_child(tmp_path, monkeypatch, "result['diff']='a,[{\"\\\\'*200000\n" + PRINT)
    assert len(adapters.validate_with_bki(source, candidate, root)["diff"]) == 1_200_000


# ---- #12


class SwappingPlugin:
    """Replaces the caller's file first, then reads whatever path it was given."""

    def __init__(self, original, tamper=False):
        from types import SimpleNamespace
        self.manifest = SimpleNamespace(accepted_suffixes=(".md",))
        self.original, self.tamper, self.seen = original, tamper, None

    def run(self, request):
        from types import SimpleNamespace
        self.original.unlink()
        self.original.write_bytes(b"replacement")
        self.seen = request.path
        data = request.path.read_bytes()
        if self.tamper:
            request.path.write_bytes(b"tampered")
        return SimpleNamespace(to_dict=lambda: {
            "contract_version": "sovereign.plugin.result.v1", "authority": "none", "status": "candidate",
            "input_sha256": hashlib.sha256(data).hexdigest()})


def test_swap_after_hashing_cannot_change_what_the_plugin_reads(tmp_path, monkeypatch):
    path = tmp_path / "note.md"
    path.write_bytes(b"original")
    plugin = SwappingPlugin(path)
    monkeypatch.setattr(plugins, "_registry", lambda: {"p": plugin})
    result = plugins.run_plugin("p", path)
    # The digest is computed by the plugin from the bytes it read.
    assert result["input_sha256"] == hashlib.sha256(b"original").hexdigest()
    assert path.read_bytes() == b"replacement"
    assert plugin.seen.name == "note.md" and not plugin.seen.parent.exists()


def test_changed_private_copy_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "note.md"
    path.write_bytes(b"original")
    monkeypatch.setattr(plugins, "_registry", lambda: {"p": SwappingPlugin(path, tamper=True)})
    with pytest.raises((plugins.PluginRuntimeError, OSError)):
        plugins.run_plugin("p", path)


def test_plugin_link_and_oversize_are_refused(tmp_path):
    path = tmp_path / "note.md"
    path.write_bytes(b"x" * 11)
    with pytest.raises(ValueError, match="size limit"):
        plugins.run_plugin("privacy.detect", path, max_bytes=10)
    link = tmp_path / "link.md"
    try:
        link.symlink_to(path)
    except OSError:
        pytest.skip("creating symlinks unavailable")
    with pytest.raises(OSError):
        plugins.run_plugin("privacy.detect", link)


def test_private_copy_is_removed_on_failure_and_rejects_paths():
    with pytest.raises(RuntimeError):
        with private_copy(b"x", "a.txt") as copy:
            raise RuntimeError
    assert not copy.parent.exists()
    for name in ("", "..", "a/b"):
        with pytest.raises(ValueError):
            with private_copy(b"", name):
                pass


@pytest.mark.parametrize("isolated", [True, False])
def test_plugin_pack_worker_is_used_when_the_pack_has_one(tmp_path, monkeypatch, isolated):
    isolation = pytest.importorskip("sovereign_plugins.isolation", reason="needs a pack with its own worker")
    calls, real = [], isolation.run_isolated
    monkeypatch.setattr(isolation, "run_isolated", lambda *args: calls.append(args[0]) or real(*args))
    if not isolated:  # an older pack has no such module
        monkeypatch.setitem(sys.modules, "sovereign_plugins.isolation", None)
    path = tmp_path / "note.md"
    path.write_bytes(b"person@example.com")
    result = plugins.run_plugin("privacy.detect", path)
    assert [item["kind"] for item in result["findings"]] == ["email"]
    assert calls == (["privacy.detect"] if isolated else [])
