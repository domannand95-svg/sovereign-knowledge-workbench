"""Appendix A A7. Exercise allocation paths from a non-root working directory."""
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing, nullcontext
from pathlib import Path

import pytest

from sovereign_workbench.review_batches import connect, import_dataset_allocations
from test_dataset_allocation_file_size import COMMAND, PROBE, reviewed, snapshot

# A writerless FIFO must never hold up pytest. Bound every child, including the API.
TIMEOUT = 20
PRIVATE_CWD = "a7-private-cwd-49d2"
VALID = ["r", "./r", "../r", "folder/../r", "../here/folder/../../here/r", "with space/ré"]
DIR_LINKS = ["leaf", "parent", "before", "above"]
REFUSED = ["missing/../r", "plain/../r", "directory"]
REFUSED += ["symlink-" + shape for shape in ["file", *DIR_LINKS]]
if os.name == "nt":
    REFUSED += ["junction-" + shape for shape in DIR_LINKS]
else:
    REFUSED.append("fifo")


def check_row(db, item):
    with closing(sqlite3.connect(db)) as reader:
        assert reader.execute("SELECT allocation_sha256 FROM archive_dataset_allocations").fetchall() == [
            (item["allocation_sha256"],)
        ]


def ordinary_control(seed, target, item, db):
    shutil.copyfile(seed, db)
    with closing(connect(db)) as connection:
        assert import_dataset_allocations(connection, target) == 1
    check_row(db, item)
    print("ordinary target imported", target)


def make_link(kind, link, target):
    if kind == "junction":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
        assert link.lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    else:
        try:
            link.symlink_to(target, target_is_directory=target.is_dir())
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                pytest.skip(f"Windows symlink privilege unavailable (1314), directory={target.is_dir()}")
            raise
        assert link.is_symlink()
    assert link.samefile(target)


@pytest.fixture(scope="module", params=REFUSED)
def refused(request, reviewed, tmp_path_factory):
    seed, items = reviewed
    root = tmp_path_factory.mktemp("paths")
    name = PRIVATE_CWD if request.param == "missing/../r" else "here"
    here, other = root / name, root / "other"
    here.mkdir()
    real = other / "real"
    (real / "inner").mkdir(parents=True)
    # Both a lexical collapse and following the link before .. would find valid data.
    for index, folder in enumerate((here, other, real)):
        target = folder / "r"
        target.write_bytes(json.dumps(items[0]).encode() + b"\n")
        ordinary_control(seed, target, items[0], root / f"control{index}.db")
    case = request.param
    if case == "directory":
        (here / case).mkdir()
    elif case == "fifo":
        os.mkfifo(here / case)
        assert stat.S_ISFIFO((here / case).stat().st_mode)
    elif case == "plain/../r":
        (here / "plain").write_bytes(b"ordinary file")
    elif case.startswith(("junction-", "symlink-")):
        kind, shape = case.split("-")
        make_link(kind, here / "link", real / "r" if shape == "file" else real)
        case = {"file": "link", "leaf": "link", "parent": "link/r",
                "before": "link/../r", "above": "link/inner/../r"}[shape]
    return here, case.replace("/", os.sep)


def child(args, cwd):
    return subprocess.run([sys.executable, *args], cwd=cwd, timeout=TIMEOUT,
                          env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path),
                                   PYTHONIOENCODING="utf-8"),
                          capture_output=True, text=True, encoding="utf-8")


def command(mode, here, given, db):
    args = [COMMAND, given, "--state-db", str(db)]
    if mode == "real":
        result = child(["-B", "-m", "sovereign_workbench.cli", *args], here)
        events = None
    else:
        report = db.parent.parent / "events.json"
        assert not report.exists()
        result = child(["-I", "-B", "-c", PROBE, json.dumps(sys.path), str(report), *args], here)
        assert report.exists(), result.stderr
        events = json.loads(report.read_text(encoding="utf-8"))
    print(f"{mode} {given!r} exit={result.returncode} events={events} "
          f"stdout={result.stdout!r} stderr={result.stderr!r}")
    return result, events


@pytest.mark.parametrize("given", VALID, ids=["plain", "dot", "parent", "folder-parent",
                                             "several-parents", "space-unicode"])
@pytest.mark.parametrize("mode", ["real", "observed", "api"])
def test_relative(reviewed, tmp_path, monkeypatch, mode, given):
    seed, items = reviewed
    here = tmp_path / "here"
    (here / "folder").mkdir(parents=True)
    (here / "with space").mkdir()
    given = given.replace("/", os.sep)
    # Normalise only the fixture destination. Pass the original spelling to the CLI.
    Path(os.path.normpath(here / given)).write_bytes(json.dumps(items[0]).encode() + b"\n")
    db = tmp_path / "state" / "control.db"
    db.parent.mkdir()
    if mode == "api":
        monkeypatch.chdir(here)
        ordinary_control(seed, Path(given), items[0], db)
    else:
        shutil.copyfile(seed, db)
        result, events = command(mode, here, given, db)
        assert result.returncode == 0 and json.loads(result.stdout)["imported"] == 1
        if mode == "observed":
            assert set(events) == {"sqlite3.connect", "JSON parse"}
        check_row(db, items[0])


@pytest.mark.parametrize("mode", ["real", "observed"])
@pytest.mark.parametrize("existing", [False, True], ids=["absent", "existing"])
def test_cli_refusal(refused, reviewed, tmp_path, mode, existing):
    here, given = refused
    seed, items = reviewed
    state = tmp_path / "state"
    state.mkdir()
    db = state / "state.db"
    if existing:
        shutil.copyfile(seed, db)
    with closing(connect(db)) if existing else nullcontext():
        before = snapshot(state)
        assert set(before) == ({"state.db", "state.db-shm", "state.db-wal"} if existing else set())
        result, events = command(mode, here, given, db)
        after = snapshot(state)
        print("database files", sorted(before), "unchanged", before == after)
        assert before == after
    if mode == "observed":
        assert events == []
    assert result.returncode == 3 and result.stdout == ""
    error = result.stderr
    assert len(error.splitlines()) == 1 and error.startswith("workbench failed closed: " + COMMAND)
    assert "regular file" in error and "link" in error and "8 MiB" in error
    assert "Traceback" not in error
    assert all(value not in error for value in items[0].values())
    if given == os.path.join("missing", "..", "r"):
        text = error.casefold()
        cwd = str(here.absolute())
        spellings = (cwd, here.as_posix(), repr(cwd)[1:-1], json.dumps(cwd)[1:-1])
        # The component named "missing" cannot by itself explain the refusal.
        folder = r"\b(?:folder|directory)\b"
        explained = re.search(
            rf"(?:missing|no such)\s+{folder}|"
            rf"{folder}[^.:]*\s(?:is missing|not found|does not exist|doesn't exist|cannot be found)\b",
            text,
        )
        checks = {
            "missing folder explained": explained is not None,
            "working-directory marker hidden": PRIVATE_CWD.casefold() not in text,
            "absolute and escaped paths hidden": all(path.casefold() not in text for path in spellings),
        }
        assert all(checks.values()), checks


API_PROBE = """
import json, sys
from pathlib import Path
sys.path[:] = json.loads(sys.argv[1])
from sovereign_workbench.review_batches import import_dataset_allocations
events = []
class Untouchable:
    def __getattribute__(self, name):
        events.append(name)
        raise AssertionError(name)
parsers = {json.loads.__code__, json.JSONDecoder.decode.__code__, json.JSONDecoder.raw_decode.__code__}
def profile(frame, event, arg):
    if event == "call" and frame.f_code in parsers:
        events.append("JSON parse")
def audit(event, args):
    if event == "sqlite3.connect":
        events.append(event)
sys.addaudithook(audit)
sys.setprofile(profile)
try:
    import_dataset_allocations(Untouchable(), Path(sys.argv[2]))
except OSError as error:
    print(type(error).__name__, str(error))
else:
    raise AssertionError("path accepted")
finally:
    sys.setprofile(None)
assert not events, events
"""


def test_api_refusal(refused):
    here, given = refused
    result = child(["-I", "-B", "-c", API_PROBE, json.dumps(sys.path), given], here)
    print(f"api {given!r} exit={result.returncode} {result.stdout!r}")
    assert result.returncode == 0, result.stderr
    assert COMMAND in result.stdout
