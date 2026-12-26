"""Bounded reading of files chosen by the user for import."""
from __future__ import annotations

import io
import os
import re
import stat
from pathlib import Path

from .guarded_io import read_regular

MIB = 1024 * 1024


def _absolute(path: Path) -> Path:
    """Make a path absolute without following links.

    A folder is checked to be real before ``..`` drops it from the path. Every folder that
    remains, and the file, is checked by the bounded reader when it opens them.
    """
    path = Path.cwd() / path
    if not path.is_absolute():
        raise OSError("the path has no usable starting folder")
    current = Path(path.anchor)
    for name in path.parts[1:]:
        if name != "..":
            current /= name
            continue
        info = os.lstat(current)
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise OSError("the path goes through a link or something that is not a folder")
        current = current.parent
    return current


def read_import(path: Path, limit: int, name: str) -> bytes:
    """Return the whole file, or refuse before reading it if it is too large or not a plain file."""
    try:
        return read_regular(_absolute(path), limit)[0]
    except OSError as error:
        raise OSError(f"{name} could not be read. It must be a regular file of at most {limit // MIB} MiB "
                      f"({limit} bytes), not reached through a link: {error}") from error


class RecordTooLarge(ValueError):
    pass


class RecordLines:
    """Whole physical lines for a CSV parser, refusing a record that is over ``limit`` bytes.

    Set ``used`` to 0 before asking the parser for each record. Bytes are counted across the
    record's embedded newlines, with its final line ending if it has one.
    """

    def __init__(self, data: bytes, limit: int):
        self._text = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8-sig", newline="")
        self._limit = limit
        self.used = 0

    def __iter__(self) -> RecordLines:
        return self

    def __next__(self) -> str:
        # A line that fits is never cut: a character is at least one byte, so asking for one
        # more character than the bytes left returns such a line whole.
        line = self._text.readline(self._limit - self.used + 1)
        if not line:
            raise StopIteration
        self.used += len(line.encode("utf-8"))
        if self.used > self._limit:
            raise RecordTooLarge(f"record is over {self._limit // MIB} MiB ({self._limit} bytes)")
        return line


# A whole string, with the colon if it is an object key; a quote that never closes; a bracket;
# or anything else between separators. Nothing here backtracks.
_JSON_TOKEN = re.compile(
    rb'"([^"\\]*+(?:\\.[^"\\]*+)*+)"(\s*+:)?+|(")|[\[\]{}]|[^\s\[\]{}:,"]++', re.DOTALL)


def scan_json(data: bytes, *, max_depth: int, max_values: int, max_string: int) -> None:
    """Refuse JSON over a limit before a parser builds anything from it.

    Counts every value except object keys, and never fewer than the parser would build. Strings
    are measured as written, between the quotes, and keys too. This does not decide whether
    the JSON is valid, except that a string that never closes is refused here.
    """
    depth = values = 0
    for token in _JSON_TOKEN.finditer(data):
        start = data[token.start()]
        if start == 0x22:  # a quote
            if token[3]:
                raise ValueError("JSON has a string that never closes")
            if token.end(1) - token.start(1) > max_string:
                raise ValueError(f"JSON has a string over {max_string} bytes")
            if token[2]:
                continue
        elif start in b"]}":
            depth -= 1
            continue
        elif start in b"[{":
            depth += 1
            if depth > max_depth:
                raise ValueError(f"JSON is nested over {max_depth} levels")
        values += 1
        if values > max_values:
            raise ValueError(f"JSON has over {max_values} values")
