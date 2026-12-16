"""Publish finished output under a new name, private to its owner, or publish nothing.

Files are written under a private temporary name beside the destination and moved into place
in one step that never replaces anything. A kill or power loss can leave that temporary
output behind, but not under the requested name.
"""
from __future__ import annotations

import errno
import os
import secrets
import stat
from collections.abc import Iterable
from pathlib import Path

from . import private_paths

MIB = 1024 * 1024


def collect(pieces: Iterable[str], *, max_bytes: int, used: int = 0) -> bytes:
    """Encode text as it is produced, stopping as soon as ``used`` plus it is over the budget."""
    data = bytearray()
    for piece in pieces:
        data += piece.encode("utf-8")
        _check_bytes(used + len(data), max_bytes)
    return bytes(data)


def _check_bytes(size: int, max_bytes: int) -> None:
    if size > max_bytes:
        raise ValueError(f"output is over its budget of {max_bytes // MIB} MiB ({max_bytes} bytes)")


def _check_budgets(files: list[tuple[str, bytes]], max_files: int, max_bytes: int) -> None:
    if len(files) > max_files:
        raise ValueError(f"output is over its budget of {max_files} files")
    _check_bytes(sum(len(data) for _, data in files), max_bytes)


def publish_files(destination: Path, files: list[tuple[str, bytes]], *, max_files: int, max_bytes: int) -> None:
    """Publish a new folder holding exactly these files."""
    _check_budgets(files, max_files, max_bytes)
    _publish(destination, files, max_files, max_bytes, folder=True)


def publish_file(destination: Path, data: bytes, *, max_bytes: int) -> None:
    """Publish one new file."""
    files = [(destination.name, data)]
    _check_budgets(files, 1, max_bytes)
    _publish(destination, files, 1, max_bytes, folder=False)


def _publish(destination: Path, files: list[tuple[str, bytes]], max_files: int, max_bytes: int, *,
             folder: bool) -> None:
    destination = destination.absolute()
    destination.parent.mkdir(parents=True, exist_ok=True)
    stage = destination.with_name(f".unfinished-{secrets.token_hex(8)}")
    created: list[Path] = []
    try:
        if folder:
            _create(created, stage, _private_folder)
        for index, (name, data) in enumerate(files):
            _check_budgets(files[:index + 1], max_files, max_bytes)
            _create(created, stage / name if folder else stage, _write, data)
        if folder:
            _check_private(stage)
            if sorted(os.listdir(stage)) != sorted(name for name, _ in files):
                raise OSError("Unfinished output holds unexpected files")
        for name, data in files:
            _check_private(stage / name if folder else stage, len(data))
        move_new(stage, destination)
    except BaseException as error:
        # Nothing is left at these names once the move has succeeded.
        problems = _remove(created)
        if problems:
            raise OSError(f"{str(error) or type(error).__name__}. Incomplete output could not be removed and "
                          f"remains at {stage}: {problems[0]}") from error
        raise


def _create(created: list[Path], path: Path, make, *args) -> None:
    # Recorded first, so an interruption straight after creation is still cleaned up.
    created.append(path)
    try:
        make(path, *args)
    except FileExistsError:
        created.remove(path)  # not made by this run
        raise


def _private_folder(path: Path) -> None:
    if os.name == "nt":
        private_paths.make_windows_stage(path)
    else:
        os.mkdir(path, 0o700)


def _write(path: Path, data: bytes) -> None:
    if os.name == "nt":
        raw = private_paths.create_windows_copy(path)
    else:
        raw = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(raw, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())  # so a delayed disk error is seen before publication


def _check_private(path: Path, size: int | None = None) -> None:
    """Refuse where the filesystem did not keep the access that was asked for."""
    info = os.lstat(path)
    if size is None:
        expected = stat.S_ISDIR(info.st_mode)
    else:
        expected = stat.S_ISREG(info.st_mode) and info.st_size == size
    if not expected:
        raise OSError("Unfinished output changed before it was published")
    if os.name == "nt":
        native = private_paths.security.WindowsNative()
        private_paths._verify_owner_acl(native.directory_chain(path)[0], native.token_user_sid())
    elif info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("This location cannot keep the output private to its owner")


def _remove(created: list[Path]) -> list[OSError]:
    """Remove only what this run created, never recursively. Return what could not be removed."""
    problems = []
    for path in reversed(created):
        try:
            if stat.S_ISDIR(os.lstat(path).st_mode):
                os.rmdir(path)
            else:
                os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as problem:
            problems.append(problem)
    return problems


def move_new(source: Path, destination: Path) -> None:
    """Rename in one step, refusing if the destination exists, even as an empty folder or broken link."""
    if os.name == "nt":
        os.rename(source, destination)  # Windows refuses an existing destination
        return
    try:
        _renameat2(source, destination)
    except OSError as error:
        if error.errno in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP):
            raise OSError(error.errno, "This system or filesystem cannot publish without risking replacing "
                          "an existing destination", str(destination)) from error
        raise


def _renameat2(source: Path, destination: Path) -> None:
    import ctypes
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS)) from None
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    current_folder, no_replace = -100, 1  # AT_FDCWD, RENAME_NOREPLACE
    if rename(current_folder, os.fsencode(source), current_folder, os.fsencode(destination), no_replace):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(destination))
