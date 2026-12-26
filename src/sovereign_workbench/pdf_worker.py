"""Extract text from one PDF inside a bounded child process. Reads stdin, writes UTF-8 text.

Run as a file, so it needs nothing from the Workbench package:
    python -I pdf_worker.py PYPDF_PARENT MAX_CHARS
"""
from __future__ import annotations

import sys
from io import BytesIO
from itertools import islice

MAX_PAGES = 500
MAX_CHARS = 2_000_000
MAX_OBJECTS = 500_000
REFUSED = 3  # a page, object or memory limit


class PdfLimit(ValueError):
    pass


def check_objects(reader) -> None:
    """Count the objects the file declares before any page is read."""
    declared = sum(len(entries) for entries in reader.xref.values()) + len(reader.xref_objStm)
    if declared > MAX_OBJECTS:
        raise PdfLimit("objects")


def pages_text(pages, limit: int) -> str:
    """Join page text in order, reading no page after the character or page limit."""
    remaining = min(max(limit, 0), MAX_CHARS)
    parts: list[str] = []
    if remaining:
        for index, page in enumerate(islice(pages, MAX_PAGES)):
            if index:
                parts.append("\n")
                remaining -= 1
                if not remaining:
                    break
            chunk = (page.extract_text() or "")[:remaining]
            parts.append(chunk)
            remaining -= len(chunk)
            if not remaining:
                break
    return "".join(parts)


def main(argv: list[str]) -> int:
    sys.path.insert(0, argv[1])
    try:
        from pypdf import PdfReader
        reader = PdfReader(BytesIO(sys.stdin.buffer.read()))
        check_objects(reader)
        text = pages_text(reader.pages, int(argv[2]))
        sys.stdout.buffer.write(text.encode("utf-8", "surrogatepass"))
        sys.stdout.buffer.flush()
    except (MemoryError, PdfLimit):
        return REFUSED
    except Exception:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
