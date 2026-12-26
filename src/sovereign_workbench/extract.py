from __future__ import annotations

import sys
import time
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
from typing import BinaryIO
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from . import pdf_worker
from .bounded_worker import MIB, Limits, WorkerLimitExceeded, run_bounded

PDF_MEMORY_BYTES = 768 * MIB
CPU_LIMIT_CODES = (-24, -9, 1816)  # SIGXCPU, SIGKILL after it, ERROR_NOT_ENOUGH_QUOTA

TEXT_SUFFIXES = {
    ".txt", ".md", ".rst", ".csv", ".tsv", ".json", ".jsonl", ".yaml",
    ".yml", ".toml", ".xml", ".html", ".htm", ".py", ".rs", ".js", ".ts",
}

DOCX_DOCUMENT_PATH = "word/document.xml"
DOCX_MAX_MEMBERS = 2_048
DOCX_MAX_XML_BYTES = 16 * 1024 * 1024
DOCX_MAX_COMPRESSION_RATIO = 200
WORD_NAMESPACE = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _extract_docx(path: Path | BinaryIO, max_chars: int) -> tuple[str | None, str]:
    try:
        with ZipFile(path) as archive:
            if len(archive.infolist()) > DOCX_MAX_MEMBERS:
                return None, "docx_limits_exceeded"
            try:
                document = archive.getinfo(DOCX_DOCUMENT_PATH)
            except KeyError:
                return None, "docx_document_missing"
            compressed_size = max(document.compress_size, 1)
            if (document.flag_bits & 0x1 or document.file_size > DOCX_MAX_XML_BYTES
                    or document.file_size / compressed_size > DOCX_MAX_COMPRESSION_RATIO):
                return None, "docx_limits_exceeded"
            with archive.open(document) as source:
                payload = source.read(DOCX_MAX_XML_BYTES + 1)
            if len(payload) > DOCX_MAX_XML_BYTES:
                return None, "docx_limits_exceeded"
    except (BadZipFile, OSError):
        return None, "docx_invalid_archive"

    lowered_payload = payload.lower()
    if b"<!doctype" in lowered_payload or b"<!entity" in lowered_payload:
        return None, "docx_xml_unsafe"
    try:
        root = ElementTree.fromstring(payload)
    except ElementTree.ParseError:
        return None, "docx_xml_invalid"

    paragraphs: list[str] = []
    paragraph_tag = f"{{{WORD_NAMESPACE}}}p"
    text_tag = f"{{{WORD_NAMESPACE}}}t"
    for paragraph in root.iter(paragraph_tag):
        text = "".join(node.text or "" for node in paragraph.iter(text_tag))
        if text:
            paragraphs.append(text)
    return "\n".join(paragraphs)[:max_chars], "extracted"


class PdfBudget:
    """Worker time shared by every PDF in one operation, so many files cannot each use a full limit."""

    per_file_seconds = 60.0

    def __init__(self, seconds: float = 1800.0):
        self.remaining = seconds


def _extract_pdf(data: bytes, max_chars: int, budget: PdfBudget | None) -> tuple[str | None, str]:
    """Parse in a child process. The parser never runs in, or outlives, the Workbench process."""
    if find_spec("pypdf") is None:
        return None, "pdf_dependency_missing"
    budget = budget or PdfBudget(PdfBudget.per_file_seconds)
    if budget.remaining <= 0:
        return None, "pdf_batch_budget_exhausted"
    limit = min(max(max_chars, 0), pdf_worker.MAX_CHARS)
    command = [sys.executable, "-I", "-B", pdf_worker.__file__,
               str(Path(find_spec("pypdf").origin).parent.parent), str(limit)]
    started = time.monotonic()
    try:
        result = run_bounded(command, Limits(
            seconds=min(budget.per_file_seconds, budget.remaining), memory_bytes=PDF_MEMORY_BYTES,
            stdout_bytes=4 * pdf_worker.MAX_CHARS), stdin=data)
    except WorkerLimitExceeded:
        return None, "pdf_limits_exceeded"
    except OSError:
        return None, "pdf_extraction_failed"
    finally:
        budget.remaining -= time.monotonic() - started
    if result.returncode in (pdf_worker.REFUSED, *CPU_LIMIT_CODES):
        return None, "pdf_limits_exceeded"
    if result.returncode:
        return None, "pdf_extraction_failed"
    return result.stdout.decode("utf-8", "surrogatepass"), "extracted"


def extract_text(path: Path, *, max_chars: int = 200_000) -> tuple[str | None, str]:
    if path.suffix.casefold() in TEXT_SUFFIXES:
        try:
            return path.read_text(encoding="utf-8", errors="strict")[:max_chars], "extracted"
        except UnicodeDecodeError:
            return None, "invalid_utf8"
        except OSError:
            return None, "read_error"
    if path.suffix.casefold() == ".docx":
        return _extract_docx(path, max_chars)
    if path.suffix.casefold() == ".pdf":
        try:
            return _extract_pdf(path.read_bytes(), max_chars, None)
        except OSError:
            return None, "pdf_extraction_failed"
    return None, "unsupported_type"


def extract_text_from_bytes(data: bytes, suffix: str, *,
                            max_chars: int = 200_000,
                            pdf_budget: PdfBudget | None = None) -> tuple[str | None, str]:
    """Extract text from bytes the caller has already verified.

    Working from the exact bytes that were hashed means the text cannot come from a
    different version of the file than the one whose identity was checked.
    """
    suffix = suffix.casefold()
    if suffix in TEXT_SUFFIXES:
        try:
            return data.decode("utf-8", errors="strict")[:max_chars], "extracted"
        except UnicodeDecodeError:
            return None, "invalid_utf8"
    if suffix == ".docx":
        return _extract_docx(BytesIO(data), max_chars)
    if suffix == ".pdf":
        return _extract_pdf(data, max_chars, pdf_budget)
    return None, "unsupported_type"
