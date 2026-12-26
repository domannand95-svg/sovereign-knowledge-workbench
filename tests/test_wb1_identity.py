"""WB1: pinned directories keep their identity between checks and use.

Synthetic files under tmp_path only. Identity changes are simulated at a
fixed point inside publication, so the tests are deterministic.
"""
import os
import stat

import pytest

from sovereign_workbench import guarded_io, private_paths

windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows pinning")
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX descriptors")


def _redirect(directory, outside):
    """Move ``directory`` aside and put a link to ``outside`` in its place."""
    aside = directory.with_name(directory.name + "-aside")
    try:
        os.rename(directory, aside)
    except OSError:
        return False
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(outside), str(directory))
    else:
        directory.symlink_to(outside, target_is_directory=True)
    return True


@windows_only
@pytest.mark.parametrize("depth", [0, 1, 2])
def test_pinned_components_cannot_be_renamed(tmp_path, depth):
    path = tmp_path / "a" / "b" / "c"
    path.mkdir(parents=True)
    component = [path, path.parent, path.parent.parent][depth]
    with guarded_io.directory(path):
        with pytest.raises(PermissionError):
            os.rename(component, component.with_name("moved"))
    assert path.is_dir()


def test_stage_swapped_for_link_during_publication_never_writes_outside(tmp_path, monkeypatch):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    target = root / "plan" / "copy"
    original = private_paths.check_stage
    swapped = []

    def check_then_swap(path, *args, **kwargs):
        # The check passes; the stage is then replaced before the copy is created.
        result = original(path, *args, **kwargs)
        swapped.append(_redirect(path, outside))
        return result

    monkeypatch.setattr(private_paths, "check_stage", check_then_swap)
    try:
        guarded_io.publish(target, b"authorized", stage=True)
    except OSError:
        pass
    assert swapped, "simulation point was not reached"
    assert list(outside.iterdir()) == []
    if os.name == "nt":
        assert swapped == [False]
        assert target.read_bytes() == b"authorized"


@posix_only
def test_stage_check_inspects_the_pinned_directory(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    target = root / "plan" / "copy"
    original = private_paths.check_stage

    def substitute_then_check(path, *args, **kwargs):
        # The pinned stage becomes shared; a private directory takes its name.
        aside = path.with_name("aside")
        os.rename(path, aside)
        aside.chmod(0o777)
        path.mkdir(0o700)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(private_paths, "check_stage", substitute_then_check)
    with pytest.raises(OSError):
        guarded_io.publish(target, b"authorized", stage=True)
    aside = root / "aside"
    assert stat.S_IMODE(aside.stat().st_mode) == 0o777
    assert list(aside.iterdir()) == []


def test_ordinary_publication_and_rollback(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    target = root / "plan" / "copy"
    guarded_io.publish(target, b"authorized", stage=True)
    assert target.read_bytes() == b"authorized"
    with pytest.raises(FileExistsError):
        guarded_io.publish(target, b"other", stage=True)
    assert target.read_bytes() == b"authorized"
    data, identity = guarded_io.read_regular(target, 100)
    assert data == b"authorized"
    guarded_io.remove_verified(target, identity)
    assert not target.parent.exists()


def test_rollback_refuses_a_replaced_copy(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    target = root / "plan" / "copy"
    guarded_io.publish(target, b"authorized", stage=True)
    _, identity = guarded_io.read_regular(target, 100)
    replacement = target.with_name("replacement")
    if os.name == "nt":
        raw = private_paths.create_windows_copy(replacement)
    else:
        raw = os.open(replacement, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(raw, "wb") as stream:
        stream.write(b"authorized")
    os.replace(replacement, target)
    with pytest.raises(OSError):
        guarded_io.remove_verified(target, identity)
    assert target.read_bytes() == b"authorized"
