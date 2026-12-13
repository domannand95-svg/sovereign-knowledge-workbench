"""Local staging and SQLite trust checks. These do not close the WB1 race."""
import os
import sqlite3
import stat
from pathlib import Path

from . import session_publication as security


def _absolute(path):
    path = Path(path).absolute()
    if ".." in path.parts or (os.name == "nt" and any(
            ":" in name or name.endswith((" ", ".")) for name in path.parts[1:])):
        raise PermissionError("Ambiguous local path")
    return path


def _windows_chain(path):
    native = security.WindowsNative()
    security._check_windows_drive(path, native)
    chain = native.directory_chain(path)
    user = native.token_user_sid()
    security.check_windows_location(chain, user)
    return chain[0], user


def check_directory(path, *, database=False):
    """Permit a readable root. New staging children get separate private ACLs."""
    path = _absolute(path)
    if os.name == "nt":
        entry, user = _windows_chain(path)
        if database:
            # SQLite creates its own journals. Check file inheritance even
            # for ACEs that do not apply to the directory itself.
            inherited = dict(entry)
            inherited["aces"] = [
                (kind, flags & ~security.INHERIT_ONLY_ACE, mask, sid)
                for kind, flags, mask, sid in entry["aces"] if flags & 1
            ]
            security.check_windows_location([inherited], user)
    else:
        uid = os.geteuid()
        security._check_posix_ancestors(path, uid)
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != uid
                or info.st_mode & 0o022):
            raise PermissionError("Unsafe directory ownership, type or permissions")


def _check_file(path, *, private=False):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise PermissionError("Expected a single-link regular file")
    if os.name == "nt":
        entry, user = _windows_chain(path)
        if private:
            _verify_owner_acl(entry, user)
    elif info.st_uid != os.geteuid() or info.st_mode & (0o077 if private else 0o022):
        raise PermissionError("Unsafe file ownership or permissions")


def _verify_owner_acl(entry, user):
    if (entry["owner"] != user or not entry["dacl_protected"]
            or not entry["dacl_present"] or entry["dacl_null"]
            or entry["aces"] != [(0, 0, 0x1F01FF, user)]):
        raise PermissionError("Expected protected owner-only access")


def check_stage(path, fd=None):
    """On POSIX, ``fd`` is the pinned stage descriptor that will be written."""
    check_directory(path)
    if os.name == "nt":
        _verify_owner_acl(*_windows_chain(path))
        return
    info = os.fstat(fd) if fd is not None else path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o077):
        raise PermissionError("Staging directory must be private")


def check_copy(target):
    check_stage(target.parent)
    _check_file(target, private=True)


def _owner_descriptor(user):
    return f"O:{user}D:P(A;;FA;;;{user})"


def make_windows_stage(path):
    # Pass the protected DACL at creation, including on Python 3.11/3.12.
    native = security.WindowsNative()
    c, w = native.c, native.w
    create = native.k.CreateDirectoryW
    create.argtypes = [w.LPCWSTR, c.POINTER(native.SA)]
    create.restype = w.BOOL
    descriptor = c.c_void_p()
    sddl = _owner_descriptor(native.token_user_sid())
    native._ok(native.a.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, c.byref(descriptor), None))
    try:
        attrs = native.SA(c.sizeof(native.SA), descriptor, False)
        native._ok(create(str(path), c.byref(attrs)))
    finally:
        native.k.LocalFree(descriptor)


def create_windows_copy(path):
    import msvcrt
    native = security.WindowsNative()
    user = native.token_user_sid()
    handle = native.create_new(str(path), _owner_descriptor(user))
    try:
        _verify_owner_acl(native.handle_security(handle), user)
        return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
    except BaseException:
        native.close(handle)
        raise


def connect_state(path):
    """Validate the parent chain, database and named SQLite sidecars before open."""
    path = _absolute(path)
    parent = path.parent
    existing, missing = security._missing_parents(parent)
    check_directory(existing, database=True)
    for child in missing:
        child.mkdir(mode=0o700, exist_ok=True)
        check_directory(child, database=True)
    for suffix in ("-journal", "-wal", "-shm", ""):
        candidate = path.with_name(path.name + suffix)
        try:
            candidate.lstat()
        except FileNotFoundError:
            if suffix:
                continue
            # Avoid SQLite's umask-dependent creation mode.
            try:
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            except FileExistsError:
                pass
        try:
            _check_file(candidate)
        except FileNotFoundError:
            # SQLite can remove a sidecar when its last connection closes.
            # Never excuse a missing main database or a replacement sidecar.
            if not suffix:
                raise
            try:
                candidate.lstat()
            except FileNotFoundError:
                continue
            raise
    return sqlite3.connect(path)
