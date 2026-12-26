"""Workbench #5, criterion I16 for the two section-audit commands only.

Each refusal must say which command refused, and which limit with its value where there is one,
on one line, with no traceback and no published output. The command is checked last, so a
failure there means the rest of the message was already right.
"""
import errno
import json
import os
import re

import pytest

from sovereign_workbench import section_dataset
from sovereign_workbench.cli import main
from test_bounded_section_audit import (FILE_LIMIT, LIMITS, MATERIALISE_BYTES, NEIGHBOUR, RUN_MAIN, SUMMARY_BYTES,
                                        arguments, candidate, child, destination_in, distinct_audit, each_command,
                                        limit_case, make_audit, out, run, seal, sha_of, tree, write_audit)

NAMES = {"summary": "archive-section-dataset-summary", "materialise": "archive-section-dataset-materialize"}
# The limit in words, and its value.
EXPECTED = {
    "file": r"at most 32 MiB \(33554432 bytes\)", "depth": r"nested over 16 levels", "values": r"over 750000 values",
    "string": r"string over 262144 bytes", "string-key": r"string over 262144 bytes",
    "candidates": r"over 25000 candidates", "candidate": r"candidate 1 is over 64 KiB \(65536 bytes\)",
}


def check(error, command, reason):
    assert error.startswith("workbench failed closed: ") and "Traceback" not in error
    assert error.count("\n") == 1, f"more than one line: {error!r}"
    assert re.search(reason, error), error
    assert [name for name in NAMES.values() if name in error] == [NAMES[command]], f"command not named: {error}"


def refused(command, path, folder, capsys, sha, reason, *, left=NEIGHBOUR):
    result = run(command, path, destination_in(folder, command), capsys, sha)
    assert result.escaped is None and result.code == 3, (result.code, result.escaped)
    assert tree(folder) == left
    check(result.error, command, reason)


@each_command
@pytest.mark.parametrize("name", [*LIMITS, "file"])
def test_an_input_limit_is_named_with_its_value_and_command(name, command, tmp_path, out, capsys):
    audit = seal(make_audit()) if name == "file" else limit_case(name, 1)
    path = write_audit(tmp_path, audit, size=FILE_LIMIT + 1 if name == "file" else None)
    refused(command, path, out, capsys, sha_of(audit), EXPECTED[name])


def test_the_materialise_byte_budget_is_named(tmp_path, out, capsys):
    audit = distinct_audit(MATERIALISE_BYTES + 1)
    refused("materialise", write_audit(tmp_path, audit), out, capsys, sha_of(audit),
            r"over its budget of 16 MiB \(16777216 bytes\)")


def test_the_summary_byte_budget_is_named(tmp_path, out, capsys):
    audit = seal(make_audit([candidate(i, behavior_category=f"CATEGORY-{i}", input={
        "heading": "h" * (SUMMARY_BYTES // 80), "bounded_excerpt": "e"}) for i in range(80)],
        training=[f"C-{i}" for i in range(80)], held_out=[]))
    refused("summary", write_audit(tmp_path, audit), out, capsys, sha_of(audit),
            r"over its budget of 4 MiB \(4194304 bytes\)")


def test_the_materialise_file_budget_is_named(tmp_path, out, capsys, monkeypatch):
    """The command always makes four files, so the budget is lowered to reach it."""
    monkeypatch.setattr(section_dataset, "SPLIT_FILES", 3)
    audit = seal(make_audit())
    refused("materialise", write_audit(tmp_path, audit), out, capsys, sha_of(audit), r"over its budget of 3 files")


def without_split():
    audit = make_audit()
    del audit["split_proposal"]
    return audit


@each_command
@pytest.mark.parametrize("data, reason", [
    (lambda: b"{", r"Expecting"), (lambda: b"\xff", r"decode"), (lambda: b'"open', r"never closes"),
    (lambda: json.dumps(seal(without_split())).encode(), r"missing the field 'split_proposal'"),
    (lambda: json.dumps(seal(make_audit([3]))).encode(), r"field of the wrong type"),
], ids=["not json", "not utf-8", "open string", "missing field", "wrong type"])
def test_an_unusable_audit_names_the_command(data, reason, command, tmp_path, out, capsys):
    data = data()
    sha = json.loads(data)["audit_sha256"] if b"audit_sha256" in data else "0" * 64
    refused(command, write_audit(tmp_path, data), out, capsys, sha, reason)


@each_command
def test_a_missing_audit_names_the_command(command, tmp_path, out, capsys):
    refused(command, tmp_path / "absent.json", out, capsys, "0" * 64, r"could not be read")


@each_command
def test_an_existing_destination_names_the_command(command, tmp_path, out, capsys):
    audit = seal(make_audit())
    destination_in(out, command).write_bytes(b"already here")
    refused(command, write_audit(tmp_path, audit), out, capsys, sha_of(audit), r"already exists", left=tree(out))


def test_a_hash_mismatch_names_the_command(tmp_path, out, capsys):
    path = write_audit(tmp_path, seal(make_audit()))
    refused("materialise", path, out, capsys, "0" * 64, r"hash mismatch")


def test_a_blank_reviewer_names_the_command(tmp_path, out, capsys):
    audit = seal(make_audit())
    given = arguments("materialise", write_audit(tmp_path, audit), out / "approved", sha_of(audit))
    given[given.index("Reviewer")] = " "
    assert main(given) == 3 and tree(out) == NEIGHBOUR
    check(capsys.readouterr().err, "materialise", r"human reviewer")


@each_command
@pytest.mark.parametrize("removal", ["works", "fails"])
def test_a_disk_error_while_writing_names_the_command(removal, command, tmp_path, out, capsys, monkeypatch):
    audit = seal(make_audit())
    path = write_audit(tmp_path, audit)

    def full(*_):
        raise OSError(errno.ENOSPC, "No space left on device")

    def denied(*_, **__):
        raise PermissionError(errno.EACCES, "Removal refused")
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", full)
        if removal == "fails":
            for name in ("unlink", "remove", "rmdir"):
                patch.setattr(os, name, denied)
        result = run(command, path, destination_in(out, command), capsys, sha_of(audit))
    assert result.escaped is None and result.code == 3
    assert not os.path.lexists(destination_in(out, command))
    if removal == "works":
        assert tree(out) == NEIGHBOUR
    check(result.error, command, r"No space left" + ("" if removal == "works" else r".*remains at .*unfinished-"))


@each_command
def test_a_real_process_reports_one_line(command, tmp_path, out):
    path = write_audit(tmp_path, b"[" * 17 + b"]" * 17)
    done = child(RUN_MAIN, *arguments(command, path, destination_in(out, command), "0" * 64))
    assert done.returncode == 3 and done.stdout == "" and tree(out) == NEIGHBOUR
    check(done.stderr, command, EXPECTED["depth"])


@each_command
def test_success_prints_no_error(command, tmp_path, out, capsys):
    audit = seal(make_audit())
    result = run(command, write_audit(tmp_path, audit), destination_in(out, command), capsys, sha_of(audit))
    assert (result.code, result.error) == (0, "")
