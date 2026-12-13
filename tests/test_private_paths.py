import os
import stat
import subprocess

import pytest

from sovereign_workbench import adapters, guarded_io, jobs, staging


def share(path, *, read=False):
    if os.name == "nt":
        grant = "*S-1-1-0:" + ("(OI)(CI)R" if read else "M")
        subprocess.run(["icacls", str(path), "/grant", grant], check=True)
    else:
        path.chmod(path.stat().st_mode | (0o055 if read else 0o022))


def open_db(kind, path, monkeypatch):
    if kind == "grant":
        monkeypatch.setenv("SKW_GRANT_LEDGER", str(path))
        adapters._consume({"grant_id": "test", "authorization_nonce": "one"})
    else:
        kind.connect(path).close()


@pytest.mark.parametrize("kind", [jobs, staging, "grant"])
def test_untrusted_state_parent_is_refused_before_creation(tmp_path, kind, monkeypatch):
    parent = tmp_path / "shared"
    parent.mkdir()
    share(parent)
    with pytest.raises(OSError):
        open_db(kind, parent / "db", monkeypatch)
    assert not list(parent.iterdir())


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_unsafe_database_or_sidecar_never_reaches_sqlite(tmp_path, suffix, monkeypatch):
    file = tmp_path / ("state" + suffix)
    file.touch()
    share(file)
    monkeypatch.setattr(staging.sqlite3, "connect", lambda *a: pytest.fail("unsafe SQLite open"))
    with pytest.raises(OSError):
        staging.connect(tmp_path / "state")


def test_linked_database_is_refused(tmp_path):
    other = tmp_path / "other"
    other.touch()
    db = tmp_path / "db"
    os.link(other, db)
    with pytest.raises(OSError):
        jobs.connect(db).close()
    assert not other.read_bytes()


@pytest.mark.skipif(os.name == "nt", reason="Unix links")
def test_linked_parent_is_refused_before_mkdir(tmp_path):
    link = tmp_path / "link"
    link.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(OSError):
        jobs.connect(link / "new" / "state").close()
    assert not (tmp_path / "new").exists()


def test_stage_rechecks_root_before_publication(tmp_path):
    root = tmp_path / "stage"
    root.mkdir()
    source = tmp_path / "sample"
    source.write_bytes(b"test")
    plan = staging.build_plan(source, root)
    share(root)
    with pytest.raises((OSError, staging.StagingError)):
        staging.verify_plan(plan)
    with pytest.raises(OSError):
        guarded_io.publish(root / "plan" / "copy", b"test", stage=True)
    assert not list(root.iterdir())


def test_stage_private_on_creation_under_readable_root(tmp_path):
    root = tmp_path / "stage"
    root.mkdir()
    share(root, read=True)
    output = root / "plan" / "copy"
    guarded_io.publish(output, b"test", stage=True)
    assert output.read_bytes() == b"test"
    if os.name == "nt":
        from sovereign_workbench.session_publication import WindowsNative
        native = WindowsNative()
        for path in [output.parent, output]:
            entry = native.directory_chain(path)[0]
            assert entry["dacl_protected"]
            assert [ace[3] for ace in entry["aces"]] == [native.token_user_sid()]
    else:
        assert all(stat.S_IMODE(path.stat().st_mode) & 0o077 == 0
                   for path in [output.parent, output])


def test_sqlite_closing_last_connection_can_remove_wal(tmp_path, monkeypatch):
    from sovereign_workbench import private_paths
    wal = tmp_path / "db-wal"
    wal.touch()
    original = private_paths._check_file

    def close_writer(path, **kwargs):
        if path == wal:
            wal.unlink()
        original(path, **kwargs)

    monkeypatch.setattr(private_paths, "_check_file", close_writer)
    jobs.connect(tmp_path / "db").close()
