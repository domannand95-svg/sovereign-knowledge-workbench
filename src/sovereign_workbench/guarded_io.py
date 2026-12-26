"""Pin directory components while opening, publishing or removing a child."""
import hashlib
import os
import secrets
import stat
import sys
import tempfile
from contextlib import contextmanager, ExitStack
from pathlib import Path

from . import private_paths
from .bounded_worker import MIB, Limits, run_bounded


@contextmanager
def _windows_directory(path):
    import ctypes as c
    from ctypes import wintypes as w
    k = c.WinDLL("kernel32", use_last_error=True)
    create = k.CreateFileW
    create.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    create.restype = w.HANDLE
    k.CloseHandle.argtypes = [w.HANDLE]
    k.GetFileInformationByHandle.argtypes = [w.HANDLE, c.c_void_p]
    k.GetFileInformationByHandle.restype = w.BOOL
    # FILE_TRAVERSE | FILE_READ_ATTRIBUTES. Windows records share modes only for
    # opens with data, traverse or delete access, so a zero-access pin denied
    # nothing. Share read and write, never delete: the directory cannot be
    # renamed or removed while pinned. OPEN_EXISTING, BACKUP_SEMANTICS |
    # OPEN_REPARSE_POINT. This does not make later path lookups handle-relative.
    h = create(str(path), 0x20 | 0x80, 3, None, 3, 0x02200000, None)
    if h == w.HANDLE(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        # Attributes of the pinned object itself, not of whatever the path names now.
        info = (w.DWORD * 13)()  # BY_HANDLE_FILE_INFORMATION
        if not k.GetFileInformationByHandle(h, info):
            raise c.WinError(c.get_last_error())
        if info[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT or not info[0] & stat.FILE_ATTRIBUTE_DIRECTORY:
            raise OSError("Untrusted directory")
        yield
    finally:
        k.CloseHandle(h)


@contextmanager
def directory(path, *, create=False, exclusive=False):
    path = path.absolute()
    if ".." in path.parts:
        raise OSError("Parent traversal refused")
    with ExitStack() as stack:
        current = Path(path.anchor)
        fd = None
        if os.name != "nt":
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            fd = os.open(current, flags)
            stack.callback(os.close, fd)
        for name in path.parts[1:]:
            current /= name
            child = current if os.name == "nt" else name
            if create or (exclusive and current == path):
                try:
                    if exclusive and os.name == "nt":
                        private_paths.make_windows_stage(child)
                    else:
                        os.mkdir(child, 0o700, dir_fd=fd)
                except FileExistsError:
                    if exclusive and current == path:
                        raise
            if os.name == "nt":
                stack.enter_context(_windows_directory(current))
            else:
                fd = os.open(child, flags, dir_fd=fd)
                stack.callback(os.close, fd)
        yield fd


def _name(path, fd):
    return path if fd is None else path.name


@contextmanager
def _open_regular(path, limit):
    if limit < 0:
        raise ValueError("Invalid file size limit")
    with directory(path.parent) as fd:
        name = _name(path, fd)
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_size > limit
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise OSError("Expected bounded regular file")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as stream:
            actual = os.fstat(stream.fileno())
            if not stat.S_ISREG(actual.st_mode) or not os.path.samestat(info, actual):
                raise OSError("File changed while opening")
            if actual.st_size > limit:
                raise OSError("Input grew beyond limit")
            yield stream, actual


def read_regular(path, limit):
    with _open_regular(path, limit) as (stream, actual):
        data = stream.read(actual.st_size + 1)
        if len(data) != actual.st_size:
            raise OSError("Input grew or changed size")
        return data, actual


def hash_regular(path, limit):
    """Hash the checked handle without buffering the whole preview."""
    digest = hashlib.sha256()
    with _open_regular(path, limit) as (stream, initial):
        remaining = initial.st_size
        while remaining:
            block = stream.read(min(remaining, 64 * 1024))
            if not block:
                raise OSError("Input truncated during hashing")
            digest.update(block)
            remaining -= len(block)
        final = os.fstat(stream.fileno())
        if (stream.read(1) or final.st_size != initial.st_size
                or final.st_mtime_ns != initial.st_mtime_ns):
            raise OSError("Input changed during hashing")
        return digest.hexdigest(), initial.st_size


@contextmanager
def private_copy(data, name):
    """Yield the path of an owner-only file holding exactly ``data``, in its own new folder."""
    if Path(name).name != name or name in ("", ".", ".."):
        raise ValueError("Invalid file name")
    folder = Path(tempfile.gettempdir()).resolve() / f"skw-input-{secrets.token_hex(16)}"
    target = folder / name
    made = False
    try:
        with directory(folder, exclusive=True):
            made = True
            if os.name == "nt":
                raw = private_paths.create_windows_copy(target)
            else:
                raw = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(raw, "wb") as stream:
                    stream.write(data)
                yield target
            finally:
                target.unlink(missing_ok=True)
    finally:
        if made:
            folder.rmdir()  # after the folder is no longer pinned; fails if anything was added


_READER = (
    "import sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "from sovereign_workbench.guarded_io import read_regular\n"
    "try: data = read_regular(__import__('pathlib').Path(sys.argv[2]), int(sys.argv[3]))[0]\n"
    "except (OSError, ValueError): sys.exit(3)\n"
    "sys.stdout.buffer.write(data); sys.stdout.buffer.flush()\n"
)


def read_regular_within(path, limit, seconds):
    """read_regular in a child process, so a read that never returns still ends at the deadline."""
    package_root = str(Path(__file__).resolve().parent.parent)
    result = run_bounded([sys.executable, "-I", "-B", "-c", _READER, package_root,
                          str(Path(path).absolute()), str(limit)],
                         Limits(seconds=seconds, memory_bytes=512 * MIB + 2 * limit, stdout_bytes=limit))
    if result.returncode:
        raise OSError("Expected bounded regular file")
    return result.stdout


def publish(target, data, *, stage=False):
    if stage:
        private_paths.check_directory(target.parent.parent)
    with directory(target.parent, create=not stage, exclusive=stage) as fd:
        dest = _name(target, fd)
        tmp = _name(target.with_name(".pending-" + secrets.token_hex(16)), fd)
        if stage:
            private_paths.check_stage(target.parent, fd)
        if stage and os.name == "nt":
            raw = private_paths.create_windows_copy(tmp)
        else:
            raw = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600, dir_fd=fd)
        try:
            with os.fdopen(raw, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
                identity = os.fstat(stream.fileno())
            if not os.path.samestat(identity, os.stat(tmp, dir_fd=fd, follow_symlinks=False)):
                raise OSError("Publication identity changed")
            if not stage:
                os.replace(tmp, dest, src_dir_fd=fd, dst_dir_fd=fd)
            elif fd is None:
                os.rename(tmp, dest)  # Windows refuses an existing destination
            else:
                os.link(tmp, dest, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        finally:
            try:
                os.unlink(tmp, dir_fd=fd)
            except FileNotFoundError:
                pass


def remove_verified(target, identity):
    private_paths.check_directory(target.parent.parent)
    private_paths.check_copy(target)
    with directory(target.parent.parent) as root_fd:
        with directory(target.parent) as fd:
            name = _name(target, fd)
            if not os.path.samestat(identity, os.stat(name, dir_fd=fd, follow_symlinks=False)):
                raise OSError("Rollback identity changed")
            os.unlink(name, dir_fd=fd)
        os.rmdir(_name(target.parent, root_fd), dir_fd=root_fd)
