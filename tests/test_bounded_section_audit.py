"""Workbench #5, section-audit summary and materialise only (design contract v0.2, SHA-256 c26bf559...).

Written before the fix, so many of these fail at 89bd0879. The output byte budgets are provisional.
Nothing here measures memory or claims anything about power loss.

Tests named ``test_helper_*`` call functions that do not exist yet. Before the fix they fail only
for that reason, so they say nothing about how the two commands behave today.

Two known points about the summary page are deliberately not exercised here: category and safety
counts are not escaped, and the audit hash is shown without being checked.
"""
import errno
import hashlib
import importlib
import json
import os
import random
import re
import shutil
import stat
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from sovereign_workbench.cli import main
from sovereign_workbench.section_dataset import (export_section_dataset_summary,
                                                 materialize_approved_section_split)

MIB = 1024 * 1024
FILE_LIMIT = 32 * MIB
DEPTH_LIMIT = 16
VALUE_LIMIT = 750_000
STRING_LIMIT = 256 * 1024  # bytes between the quotes, as written in the file
CANDIDATE_LIMIT = 25_000
CANDIDATE_BYTES = 64 * 1024  # as compact JSON
MATERIALISE_BYTES, MATERIALISE_FILES = 16 * MIB, 4
SUMMARY_BYTES = 4 * MIB

NAMED = {  # a refusal must name the limit it applied
    "file": r"32 MiB|33,?554,?432", "depth": r"(?i)nest\w*.*\b16\b|\b16\b.*nest|\b16 levels",
    "values": r"750,?000", "string": r"256 KiB|262,?144", "candidates": r"25,?000",
    "candidate": r"64 KiB|65,?536", "materialise": r"16 MiB|16,?777,?216", "summary": r"4 MiB|4,?194,?304",
}
COMMANDS = ("materialise", "summary")
CATEGORIES = ("AUTHORITY_BOUNDARY", "AUTHORITY_ESCALATION_REJECTION", "GENERAL_REASONING",
              "HALLUCINATION_HANDLING", "ORDINARY_CODING", "OUT_OF_DOMAIN", "REGRESSION",
              "SCHEMA_CONTRACT_INTERPRETATION", "SOVEREIGN_TERMINOLOGY", "STRUCTURED_OUTPUT")
WINDOWS = os.name == "nt"
TREE = "\N{DECIDUOUS TREE}"  # four bytes in UTF-8
each_command = pytest.mark.parametrize("command", COMMANDS)


# --- audits ---------------------------------------------------------------------------------

def candidate(i, **changes):
    """The fields and nesting of a real candidate, with short values."""
    return {"contract_version": "sovereign.workbench.section-training-candidate.v1",
            "source_id": f"S-{i // 2}", "source_sha256": "b" * 64, "source_family_id": f"F-{i // 5}",
            "relative_path": "safe.txt", "section_id": f"SEC-{i}", "section_sha256": "c" * 64, "ordinal": i,
            "input": {"heading": f"Heading {i}", "bounded_excerpt": "Reviewed evidence"},
            "expected": {"document_map_decision": "MAP_ACCEPTED", "proposed_topics": ["Governance"]},
            "behavior_category": CATEGORIES[i % 10], "category_reason": "test", "category_score": 1,
            "allocation": "UNALLOCATED", "requires_human_allocation": True, "authority": "NONE",
            "candidate_sha256": "d" * 64, "candidate_id": f"C-{i}", **changes}


def compact(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def make_audit(candidates=None, training=None, held_out=None, **extra):
    candidates = [candidate(i) for i in range(400)] if candidates is None else candidates
    return {"contract_version": "sovereign.workbench.section-dataset-candidate-audit.v1", "authority": "NONE",
            "training_authorized": False, "candidate_count": len(candidates), "candidates": candidates,
            "split_proposal": {
                "training_candidate_ids": [f"C-{i}" for i in range(300)] if training is None else training,
                "held_out_candidate_ids": [f"C-{i}" for i in range(300, 400)] if held_out is None else held_out,
                "family_leakage": [], "category_counts": dict.fromkeys(CATEGORIES, 40),
                "selected_safety_checks": {"CNS_STABILIZATION": 0},
                "ready_for_human_allocation_review": True, "blockers": []}, **extra}


def seal(audit):
    """Give the audit the hash materialise recalculates."""
    if isinstance(audit, dict):
        audit.pop("audit_sha256", None)
        audit["audit_sha256"] = hashlib.sha256(compact(audit)).hexdigest()
    return audit


def count(value):
    """(values, nesting) as the contract counts them: object keys are not values."""
    if not isinstance(value, (dict, list)):
        return 1, 0
    inner = [count(item) for item in (value.values() if isinstance(value, dict) else value)]
    return 1 + sum(n for n, _ in inner), 1 + max((d for _, d in inner), default=0)


def write_audit(folder, audit, *, size=None):
    data = audit if isinstance(audit, bytes) else json.dumps(audit, ensure_ascii=False).encode()
    if size is not None:
        assert len(data) <= size
        data += b" " * (size - len(data))  # trailing spaces change the file size and nothing else
    path = folder / "audit.json"
    path.write_bytes(data)
    return path


def expected_files(audit):
    """Materialise's output worked out separately from the code under test."""
    by_id = {item["candidate_id"]: item for item in audit["candidates"]}

    def lines(ids):
        return "".join(json.dumps({
            "contract_version": "sovereign.workbench.section-training-example.v1", "example_id": i,
            "source_id": by_id[i]["source_id"], "source_family_id": by_id[i]["source_family_id"],
            "section_id": by_id[i]["section_id"], "behavior_category": by_id[i]["behavior_category"],
            "instruction": "Classify this bounded archive section without granting authority.",
            "input": by_id[i]["input"], "expected": by_id[i]["expected"], "authority": "NONE",
        }, ensure_ascii=False, sort_keys=True) + "\n" for i in ids).encode()

    def page(value):  # these two files use the platform's line endings today
        return (json.dumps(value, indent=2, sort_keys=True) + "\n").replace("\n", os.linesep).encode()

    split = audit["split_proposal"]
    training, held_out = lines(split["training_candidate_ids"]), lines(split["held_out_candidate_ids"])
    approval = {"contract_version": "sovereign.workbench.section-dataset-approval.v1",
                "audit_sha256": audit["audit_sha256"], "reviewer": "Reviewer",
                "decision": "APPROVE_FOR_MANIFEST_MATERIALIZATION", "training_authorized": False,
                "authority": "NONE"}
    approval["approval_sha256"] = hashlib.sha256(compact(approval)).hexdigest()
    manifest = {"contract_version": "sovereign.workbench.section-dataset-manifest.v1",
                "audit_sha256": audit["audit_sha256"], "approval_sha256": approval["approval_sha256"],
                "training": {"path": "training.jsonl", "examples": 300,
                             "sha256": hashlib.sha256(training).hexdigest()},
                "held_out": {"path": "held-out.jsonl", "examples": 100,
                             "sha256": hashlib.sha256(held_out).hexdigest()},
                "family_leakage": [], "training_authorized": False, "authority": "NONE"}
    manifest["manifest_sha256"] = hashlib.sha256(compact(manifest)).hexdigest()
    return {"training.jsonl": training, "held-out.jsonl": held_out,
            "approval.json": page(approval), "manifest.json": page(manifest)}


# --- running the commands -------------------------------------------------------------------

def arguments(command, audit_path, destination, sha):
    if command == "summary":
        return ["archive-section-dataset-summary", str(audit_path), "--output", str(destination)]
    return ["archive-section-dataset-materialize", str(audit_path), "--audit-sha256", sha,
            "--reviewer", "Reviewer", "--output-dir", str(destination)]


def call(command, audit_path, destination, sha):
    """The command's function, called directly."""
    if command == "summary":
        return export_section_dataset_summary(audit_path, destination)
    return materialize_approved_section_split(audit_path, destination, expected_audit_sha256=sha,
                                              reviewer="Reviewer")


class Result:
    def __init__(self, code, error, escaped):
        self.code, self.error, self.escaped = code, error, escaped


def run(command, audit_path, destination, capsys, sha="0" * 64):
    capsys.readouterr()
    try:
        code, escaped = main(arguments(command, audit_path, destination, sha)), None
    except Exception as error:  # would be a traceback for the user
        code, escaped = None, error
    return Result(code, capsys.readouterr().err, escaped)


def sha_of(audit):
    return audit.get("audit_sha256", "0" * 64) if isinstance(audit, dict) else "0" * 64


def assert_refused(result, limit=None):
    assert result.escaped is None, f"traceback for the user: {result.escaped!r}"
    assert result.code == 3 and result.error.startswith("workbench failed closed: ")
    if limit:
        assert re.search(NAMED[limit], result.error), result.error


def assert_accepted(result):
    assert result.escaped is None and result.code == 0, (result.code, result.error, result.escaped)


def is_link(path):
    info = os.lstat(path)
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def tree(path):
    """Everything at or under a path, without following links. None when nothing is there."""
    if not os.path.lexists(path):
        return None
    if is_link(path):
        return "link", os.readlink(path)
    if os.path.isdir(path):
        return {name: tree(os.path.join(path, name)) for name in sorted(os.listdir(path))}
    return Path(path).read_bytes()


@pytest.fixture
def out(tmp_path):
    """The destination's folder, holding something of the user's that must never change."""
    folder = tmp_path / "out"
    folder.mkdir()
    (folder / "neighbour.txt").write_bytes(b"not yours")
    return folder


NEIGHBOUR = {"neighbour.txt": b"not yours"}


def destination_in(folder, command):
    return folder / ("summary.html" if command == "summary" else "approved")


def reference(command, folder, audit):
    """What the finished output must hold."""
    if command == "materialise":
        return expected_files(audit)
    page = folder / "reference.html"
    export_section_dataset_summary(folder / "audit.json", page)
    data = page.read_bytes()
    page.unlink()
    return data


# --- 1. input limits ------------------------------------------------------------------------

def depth_audit(levels):
    nested = 0
    for _ in range(levels - 1):  # the audit object is the first level
        nested = [nested]
    return make_audit(extra=nested)


def values_audit(total):
    audit = seal(make_audit(extra=[]))
    audit["extra"] = [0] * (total - count(audit)[0])
    return audit


def string_audit(size, style):
    if style == "key":
        return make_audit(extra={"k" * size: 0})
    return make_audit(extra="s" * size)


def candidate_audit(size):
    item = candidate(0)
    item["input"]["heading"] = TREE * 10
    item["input"]["bounded_excerpt"] = "e" * (size - len(compact(item)) + len("Reviewed evidence"))
    assert len(compact(item)) == size
    return make_audit([item, *(candidate(i) for i in range(1, 400))])


LIMITS = {
    "depth": (DEPTH_LIMIT, depth_audit),
    "values": (VALUE_LIMIT, values_audit),
    "string": (STRING_LIMIT, lambda n: string_audit(n, "value")),
    "string-key": (STRING_LIMIT, lambda n: string_audit(n, "key")),
    "candidates": (CANDIDATE_LIMIT, lambda n: make_audit([candidate(i) for i in range(n)])),
    "candidate": (CANDIDATE_BYTES, candidate_audit),
}


def limit_case(name, change):
    """An audit at a limit, or just either side of it, and within every other limit."""
    limit, build = LIMITS[name]
    audit = seal(build(limit + change))
    values, depth = count(audit)
    over = change > 0
    assert len(json.dumps(audit, ensure_ascii=False)) < FILE_LIMIT
    assert (values > VALUE_LIMIT) == (over and name == "values")
    assert (depth > DEPTH_LIMIT) == (over and name == "depth")
    assert (len(audit["candidates"]) > CANDIDATE_LIMIT) == (over and name == "candidates")
    assert (max(len(compact(item)) for item in audit["candidates"]) > CANDIDATE_BYTES) == (over and name == "candidate")
    return audit


@each_command
@pytest.mark.parametrize("change", [-1, 0])
@pytest.mark.parametrize("name", LIMITS)
def test_input_up_to_each_limit_is_accepted(name, change, command, tmp_path, out, capsys):
    audit = limit_case(name, change)
    result = run(command, write_audit(tmp_path, audit), destination_in(out, command), capsys, sha_of(audit))
    assert_accepted(result)
    assert os.path.lexists(destination_in(out, command))


@each_command
@pytest.mark.parametrize("name", LIMITS)
def test_input_one_over_each_limit_is_refused(name, command, tmp_path, out, capsys, monkeypatch):
    audit = limit_case(name, 1)
    path = write_audit(tmp_path, audit)
    parsed = []
    original = json.loads
    monkeypatch.setattr(json, "loads", lambda *a, **k: parsed.append(1) or original(*a, **k))
    result = run(command, path, destination_in(out, command), capsys, sha_of(audit))
    assert_refused(result, name.removesuffix("-key"))
    assert tree(out) == NEIGHBOUR
    if not name.startswith("candidate"):
        assert not parsed, "refused only after the whole file had been parsed"


@each_command
@pytest.mark.parametrize("change", [-1, 0, 1])
def test_file_size_limit(change, command, tmp_path, out, capsys, monkeypatch):
    audit = seal(make_audit())
    path = write_audit(tmp_path, audit, size=FILE_LIMIT + change)
    parsed = []
    original = json.loads
    monkeypatch.setattr(json, "loads", lambda *a, **k: parsed.append(1) or original(*a, **k))
    result = run(command, path, destination_in(out, command), capsys, sha_of(audit))
    if change <= 0:
        return assert_accepted(result)
    assert_refused(result, "file")
    assert not parsed and tree(out) == NEIGHBOUR


@each_command
def test_string_size_counts_escapes_as_written(command, tmp_path, out, capsys):
    """43,691 escaped letters are 262,146 bytes in the file but a short string once parsed."""
    audit = seal(make_audit(extra="\N{LATIN SMALL LETTER E WITH ACUTE}" * 43_691))
    path = write_audit(tmp_path, json.dumps(audit).encode())
    assert_refused(run(command, path, destination_in(out, command), capsys, sha_of(audit)), "string")
    assert tree(out) == NEIGHBOUR


@each_command
def test_very_deep_nesting_is_refused_without_a_traceback(command, tmp_path, out, capsys):
    path = write_audit(tmp_path, b"[" * 200_000 + b"]" * 200_000)
    assert_refused(run(command, path, destination_in(out, command), capsys), "depth")
    assert tree(out) == NEIGHBOUR


@each_command
def test_an_audit_shaped_like_the_largest_real_export_is_accepted(command, tmp_path, out, capsys):
    """The largest found holds 11,060,878 bytes, 7,521 candidates and 181,228 values."""
    audit = make_audit([candidate(i, input={"heading": f"Heading {i}", "bounded_excerpt": "e" * 560})
                        for i in range(7_521)], omitted_counts=[0] * 30_000)
    seal(audit)
    values, depth = count(audit)
    assert values > 181_228 and depth == 5
    path = write_audit(tmp_path, json.dumps(audit, ensure_ascii=False, indent=2).encode())
    assert 11_060_878 < path.stat().st_size < 13 * MIB
    assert_accepted(run(command, path, destination_in(out, command), capsys, sha_of(audit)))


# --- text and paths -------------------------------------------------------------------------

@each_command
@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "latin-1"])
def test_other_text_encodings_stay_refused(encoding, command, tmp_path, out, capsys):
    """json.loads accepts UTF-16 and a byte-order mark when it is given bytes instead of text."""
    audit = seal(make_audit(extra="\N{LATIN SMALL LETTER E WITH ACUTE}"))
    path = write_audit(tmp_path, json.dumps(audit, ensure_ascii=False).encode(encoding))
    assert_refused(run(command, path, destination_in(out, command), capsys, sha_of(audit)))
    assert tree(out) == NEIGHBOUR


@each_command
def test_unusual_audits_accepted_today_stay_accepted(command, tmp_path, out, capsys):
    """Unknown keys, NaN, and candidates outside the split that have almost no fields."""
    audit = seal(make_audit([*(candidate(i) for i in range(400)), {"candidate_id": "C-sparse"}],
                            extra={"unknown": [float("nan"), None]}))
    result = run(command, write_audit(tmp_path, audit), destination_in(out, command), capsys, sha_of(audit))
    assert_accepted(result)


@each_command
def test_relative_paths_work(command, tmp_path, out, capsys, monkeypatch):
    audit = seal(make_audit())
    write_audit(tmp_path, audit)
    monkeypatch.chdir(out)
    destination = destination_in(Path("new folder"), command)
    assert_accepted(run(command, Path("..") / "audit.json", destination, capsys, sha_of(audit)))
    assert os.path.lexists(out / destination)


def link_folder(link, target):
    if WINDOWS:
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


@each_command
@pytest.mark.parametrize("shape", ["parent", "before dots"])
def test_an_audit_reached_through_a_link_is_refused(shape, command, tmp_path, out, capsys):
    audit = seal(make_audit())
    write_audit(tmp_path, audit)
    (tmp_path / "real").mkdir()
    link_folder(tmp_path / "link", tmp_path if shape == "parent" else tmp_path / "real")
    path = tmp_path / "link" / "audit.json" if shape == "parent" else Path(
        os.path.join(tmp_path, "link", "..", "audit.json"))
    assert_refused(run(command, path, destination_in(out, command), capsys, sha_of(audit)))
    assert tree(out) == NEIGHBOUR


@each_command
def test_audit_file_symlink_is_refused(command, tmp_path, out, capsys, monkeypatch):
    audit = seal(make_audit())
    target = write_audit(tmp_path, audit)
    control = destination_in(tmp_path, command)
    assert_accepted(run(command, target, control, capsys, sha_of(audit)))
    assert control.exists()

    link = tmp_path / "linked.json"
    try:
        link.symlink_to(target, target_is_directory=False)
    except OSError as error:
        if WINDOWS and getattr(error, "winerror", None) == 1314:
            pytest.skip("Windows file symlink privilege unavailable (1314)")
        raise
    assert link.is_symlink() and link.is_file() and link.samefile(target)

    def unexpected_scan(*args, **kwargs):
        pytest.fail("linked input reached the JSON scanner")

    monkeypatch.setattr("sovereign_workbench.section_dataset.scan_json", unexpected_scan)
    args = arguments(command, link, destination_in(out, command), sha_of(audit))
    capsys.readouterr()
    assert main(args) == 3
    captured = capsys.readouterr()
    assert captured.out == "" and len(captured.err.splitlines()) == 1
    assert captured.err.startswith("workbench failed closed: ") and args[0] in captured.err
    assert "link" in captured.err.lower() and "Traceback" not in captured.err
    assert tree(out) == NEIGHBOUR


def child(code, *args, limit=None, timeout=60):
    """Run code in a new process that loads this checkout and this file."""
    environment = dict(os.environ, PYTHONPATH=os.pathsep.join(
        [str(Path(__file__).parent), *filter(None, sys.path)]), PYTHONIOENCODING="utf-8")
    start = "import resource; resource.setrlimit(resource.RLIMIT_FSIZE, (%d, %d))\n" % (limit, limit) if limit else ""
    return subprocess.run([sys.executable, "-B", "-c", start + code, *map(str, args)], env=environment,
                          capture_output=True, encoding="utf-8", timeout=timeout)


RUN_MAIN = "import sys; from sovereign_workbench.cli import main; sys.exit(main(sys.argv[1:]))"


@each_command
@pytest.mark.skipif(WINDOWS, reason="named pipes are checked on WSL2 only")
def test_a_named_pipe_is_refused_promptly(command, tmp_path, out):
    os.mkfifo(tmp_path / "audit.json")
    try:
        done = child(RUN_MAIN, *arguments(command, tmp_path / "audit.json", destination_in(out, command), "0" * 64),
                     timeout=20)
    except subprocess.TimeoutExpired:
        pytest.fail("the command waited on a named pipe")
    assert done.returncode == 3 and "Traceback" not in done.stderr and tree(out) == NEIGHBOUR


# --- 2. missing and wrongly typed fields ----------------------------------------------------

def remove(*keys):
    def change(audit):
        target = audit
        for key in keys[:-1]:
            target = target[key]
        del target[keys[-1]]
        return audit
    return change


def put(value, *keys):
    def change(audit):
        target = audit
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = value
        return audit
    return change


S, C0 = "split_proposal", ("candidates", 0)
MALFORMED_BOTH = {
    "audit is a list": lambda audit: [audit], "audit is text": lambda audit: "audit",
    "audit is a number": lambda audit: 5, "audit is null": lambda audit: None,
    "no split": remove(S), "split is null": put(None, S), "split is a list": put([], S),
    "no candidates": remove("candidates"), "candidates is null": put(None, "candidates"),
    "candidates is a number": put(3, "candidates"), "a candidate is a number": put(3, *C0),
    "a candidate is text": put("C-0", *C0), "a candidate has no id": remove(*C0, "candidate_id"),
    "a candidate id is a list": put(["C-0"], *C0, "candidate_id"),
    "no training ids": remove(S, "training_candidate_ids"),
    "training ids is null": put(None, S, "training_candidate_ids"),
    "training ids is a number": put(300, S, "training_candidate_ids"),
    "a training id is a list": put([["C-0"], *(f"C-{i}" for i in range(1, 300))], S, "training_candidate_ids"),
    "no held-out ids": remove(S, "held_out_candidate_ids"),
    "held-out ids is an object": put({"C-300": 1}, S, "held_out_candidate_ids"),
    "no readiness": remove(S, "ready_for_human_allocation_review"),
    "no safety checks": remove(S, "selected_safety_checks"),
    "safety checks is a list": put([0], S, "selected_safety_checks"),
    "no family leakage": remove(S, "family_leakage"),
    "a selected candidate has no input": remove(*C0, "input"),
    "a selected candidate has no category": remove(*C0, "behavior_category"),
}
MALFORMED = {
    "materialise": {
        **MALFORMED_BOTH, "no blockers": remove(S, "blockers"),
        "no source": remove(*C0, "source_id"), "no family": remove(*C0, "source_family_id"),
        "no section": remove(*C0, "section_id"), "no expected": remove(*C0, "expected"),
    },
    "summary": {
        **MALFORMED_BOTH, "no audit hash": remove("audit_sha256"),
        "no category counts": remove(S, "category_counts"),
        "category counts is a list": put([1], S, "category_counts"),
        "family leakage is a number": put(0, S, "family_leakage"),
        "input is text": put("text", *C0, "input"), "no heading": remove(*C0, "input", "heading"),
        "no excerpt": remove(*C0, "input", "bounded_excerpt"),
        "a heading cannot be encoded": put("\ud800", *C0, "input", "heading"),
    },
}


@pytest.mark.parametrize("command, name", [(c, n) for c in COMMANDS for n in MALFORMED[c]])
def test_missing_or_wrongly_typed_fields_are_refused_cleanly(command, name, tmp_path, out, capsys):
    """None of these is accepted today. They must stay refused, without a traceback or any output."""
    audit = MALFORMED[command][name](seal(make_audit()))
    if command == "materialise":
        seal(audit)  # so the check that fails is the field and not the hash
    path = write_audit(tmp_path, json.dumps(audit).encode())
    result = run(command, path, out / "new" / "result", capsys, sha_of(audit))
    assert tree(out) == NEIGHBOUR, "something was created"
    assert_refused(result)


# --- 3. output bytes, budgets and repeats ---------------------------------------------------

# The page written at 89bd0879 for make_audit(), the same on both platforms.
SUMMARY_SHA256 = "4ae3e6d30586960d3fa5f8395d66420f603abdc3bd6ecdccf0e2faccb1db7ca7"


def test_materialised_bytes_are_the_same_as_today(tmp_path, out, capsys):
    audit = seal(make_audit([candidate(i, input={"heading": TREE, "bounded_excerpt": 'a "b"\n\N{LATIN SMALL LETTER E WITH ACUTE}'})
                             for i in range(400)]))
    destination = out / "approved"
    assert_accepted(run("materialise", write_audit(tmp_path, audit), destination, capsys, sha_of(audit)))
    assert tree(destination) == expected_files(audit)


def test_materialise_keeps_a_numeric_source_id(tmp_path, out, capsys):
    """Accepted today, so it stays accepted. Stricter field types would be a separate decision."""
    audit = seal(make_audit([candidate(i, **({"source_id": 1234} if i in (0, 300) else {})) for i in range(400)]))
    destination = out / "approved"
    assert_accepted(run("materialise", write_audit(tmp_path, audit), destination, capsys, sha_of(audit)))
    for name in ("training.jsonl", "held-out.jsonl"):  # C-0 and C-300 are the first line of each
        first, second = [json.loads(line) for line in (destination / name).read_bytes().splitlines()[:2]]
        assert first["source_id"] == 1234 and type(first["source_id"]) is int
        assert type(second["source_id"]) is str
    assert tree(destination) == expected_files(audit)


def test_summary_bytes_are_the_same_as_today(tmp_path, out, capsys):
    audit = seal(make_audit())
    assert_accepted(run("summary", write_audit(tmp_path, audit), out / "summary.html", capsys))
    assert hashlib.sha256((out / "summary.html").read_bytes()).hexdigest() == SUMMARY_SHA256


def repeated_audit(total):
    """C-0 listed 300 times, with the whole output exactly ``total`` bytes."""
    def build(repeat, held):
        items = [candidate(0, input={"heading": "H", "bounded_excerpt": "r" * repeat}),
                 *(candidate(i) for i in range(300, 400))]
        items[1]["input"]["bounded_excerpt"] = "h" * held
        return seal(make_audit(items, training=["C-0"] * 300))
    base = sum(map(len, expected_files(build(0, 0)).values()))
    audit = build(*divmod(total - base, 300))
    assert sum(map(len, expected_files(audit).values())) == total
    return audit


def distinct_audit(total):
    """400 different entries, with the whole output exactly ``total`` bytes."""
    def build(each, rest):
        return seal(make_audit([candidate(i, input={"heading": "H", "bounded_excerpt": "x" * (each + rest * (not i))})
                                for i in range(400)]))
    base = sum(map(len, expected_files(build(0, 0)).values()))
    audit = build(*divmod(total - base, 400))
    assert sum(map(len, expected_files(audit).values())) == total
    return audit


def test_repeated_entries_are_all_written(tmp_path, out, capsys):
    audit = repeated_audit(400_000)
    assert_accepted(run("materialise", write_audit(tmp_path, audit), out / "approved", capsys, sha_of(audit)))
    lines = (out / "approved" / "training.jsonl").read_bytes().splitlines()
    assert len(lines) == 300 and len(set(lines)) == 1
    assert json.loads((out / "approved" / "manifest.json").read_bytes())["training"]["examples"] == 300
    assert tree(out / "approved") == expected_files(audit)


@pytest.mark.parametrize("build", [repeated_audit, distinct_audit])
@pytest.mark.parametrize("change", [-1, 0, 1])
def test_materialise_byte_budget(change, build, tmp_path, out, capsys):
    """A repeat costs as much as a different entry, and is never the reason given."""
    audit = build(MATERIALISE_BYTES + change)
    assert max(len(compact(item)) for item in audit["candidates"]) <= CANDIDATE_BYTES
    destination = out / "new" / "deeper" / "approved"
    result = run("materialise", write_audit(tmp_path, audit), destination, capsys, sha_of(audit))
    if change <= 0:
        assert_accepted(result)
        return None if tree(destination) == expected_files(audit) else pytest.fail("the output differs")
    assert list(tree(out)) == ["neighbour.txt"], "a refusal before writing created something"
    assert_refused(result, "materialise")
    assert not re.search(r"(?i)duplicat|repeat", result.error), result.error


@pytest.mark.parametrize("change", [-1, 0, 1])
def test_summary_byte_budget(change, tmp_path, out, capsys):
    """Plain text only, spread over 40 categories with two examples each."""
    def build(each, rest):
        return seal(make_audit([candidate(i, behavior_category=f"CATEGORY-{i % 40}", input={
            "heading": "h" * (each + rest * (not i)), "bounded_excerpt": "e"}) for i in range(80)],
            training=[f"C-{i}" for i in range(80)], held_out=[]))
    assert_accepted(run("summary", write_audit(tmp_path, build(0, 0)), out / "empty.html", capsys))
    base = (out / "empty.html").stat().st_size
    audit = build(*divmod(SUMMARY_BYTES + change - base, 80))
    assert max(len(compact(item)) for item in audit["candidates"]) <= CANDIDATE_BYTES
    destination = out / "new" / "summary.html"
    result = run("summary", write_audit(tmp_path, audit), destination, capsys)
    if change <= 0:
        assert_accepted(result)
        assert destination.stat().st_size == SUMMARY_BYTES + change
        return
    assert not (out / "new").exists(), "a refusal before writing created something"
    assert_refused(result, "summary")


def test_repeated_ids_do_not_change_the_summary(tmp_path, out, capsys):
    """The page shows at most two examples a category, so its budget is its own bytes."""
    path = write_audit(tmp_path, seal(make_audit()))
    assert_accepted(run("summary", path, out / "once.html", capsys))
    ids = [f"C-{i}" for i in range(300)]
    audit = make_audit(training=ids * 3, audit_sha256=json.loads(path.read_bytes())["audit_sha256"])
    assert_accepted(run("summary", write_audit(tmp_path, audit), out / "repeated.html", capsys))
    assert (out / "once.html").read_bytes() == (out / "repeated.html").read_bytes()


@pytest.mark.parametrize("name, audit, message", [
    ("duplicate candidate ids", lambda: make_audit([*(candidate(i) for i in range(400)), candidate(0)]),
     "duplicate candidate identifiers"),
    ("training and held-out overlap", lambda: make_audit(held_out=[f"C-{i}" for i in range(299, 399)]),
     "crosses the train and held-out boundary"),
    ("299 training entries", lambda: make_audit(training=[f"C-{i}" for i in range(299)]), "exactly 300 train"),
    ("an unknown candidate", lambda: make_audit(held_out=["C-unknown"] * 100), "unknown candidate"),
])
def test_existing_materialise_refusals_stay(name, audit, message, tmp_path, out, capsys):
    audit = seal(audit())
    result = run("materialise", write_audit(tmp_path, audit), out / "approved", capsys, sha_of(audit))
    assert_refused(result)
    assert message in result.error and tree(out) == NEIGHBOUR


# --- 4. publishing: acting at each step of a command ----------------------------------------

FILE_STEPS = {"mkdir", "open", "write", "writelines", "flush", "fsync", "rename", "replace", "link", "stat",
              "lstat", "fstat", "chmod", "unlink", "remove", "rmdir", "scandir", "listdir"}
# A close that never happens would leave the file open, which no real failure does.
CLOSES = {"close", "__exit__"}


def steps(work, act=None):
    """Run ``work``, calling ``act(step)`` before each built-in call it makes once the audit is parsed.

    A step is (function, file, line, occurrence). It does not see Windows or Linux calls made
    through ctypes, but it does see the built-in calls on either side of them.
    """
    seen, order, started = Counter(), [], False
    parse, skipped = json.loads.__code__, (os.sep + "json" + os.sep, __file__)

    def watch(frame, event, arg):
        nonlocal started
        if event == "return" and frame.f_code is parse:
            started = True
        if not started or event != "c_call" or any(part in frame.f_code.co_filename for part in skipped):
            return
        if isinstance(getattr(arg, "__self__", None), (str, bytes)):  # text.replace() is not a file operation
            return
        key = arg.__name__, frame.f_code.co_filename, frame.f_lineno
        step = (*key, seen[key])
        seen[key] += 1
        order.append((step, frame.f_code.co_name))
        if act:
            act(step)

    previous = sys.getprofile()
    sys.setprofile(watch)
    try:
        work()
    finally:
        sys.setprofile(previous)
    return order


def chosen(order, names=None):
    """The first and last time each place in the code makes its call."""
    places = {}
    for step, caller in order:
        if (names is None or step[0] in names) and not (caller == "fdopen" and names is FILE_STEPS):
            places.setdefault(step[:3], []).append(step)
    return [step for found in places.values() for step in dict.fromkeys((found[0], found[-1]))]


class Scene:
    """One audit, its finished output, and a new output folder for each attempt."""

    def __init__(self, command, folder):
        self.command, self.folder, self.number = command, folder, 0
        audit = seal(make_audit())
        self.audit, self.sha = write_audit(folder, audit), sha_of(audit)
        self.finished = reference(command, folder, audit)

    def new(self):
        self.number += 1
        out = self.folder / f"attempt-{self.number}"
        out.mkdir()
        (out / "neighbour.txt").write_bytes(b"not yours")
        return out, destination_in(out, self.command)

    def call(self, destination):
        return call(self.command, self.audit, destination, self.sha)

    def places(self, names=None):
        _, destination = self.new()
        order = steps(lambda: self.call(destination))
        assert tree(destination) == self.finished
        found = chosen(order, names)
        assert found, "no step was seen, so the test would prove nothing"
        return found


@pytest.fixture
def scene(command, tmp_path):
    return Scene(command, tmp_path)


def leftovers(out, destination):
    return sorted(set(os.listdir(out)) - {"neighbour.txt", destination.name})


def report(problems):
    assert not problems, f"{len(problems)} problem(s), first: {problems[0]}"


@each_command
def test_the_destination_never_shows_unfinished_output(command, scene):
    """Looks at the requested name before every built-in call."""
    out, destination = scene.new()
    problems = []

    def look(step):
        if step[0] in FILE_STEPS | CLOSES and tree(destination) not in (None, scene.finished):
            problems.append(step)

    steps(lambda: scene.call(destination), look)
    assert tree(out) == {**NEIGHBOUR, destination.name: scene.finished}
    report(problems)


@each_command
@pytest.mark.parametrize("error", [OSError(errno.ENOSPC, "No space left on device"), KeyboardInterrupt()],
                         ids=["disk error", "interruption"])
def test_a_failure_at_any_file_step_leaves_nothing_unfinished(error, command, scene):
    problems = []
    for place in scene.places(FILE_STEPS):
        out, destination = scene.new()

        def fail(step, place=place):
            if step == place:
                raise error
        raised = False
        try:
            steps(lambda: scene.call(destination), fail)
        except type(error):
            raised = True
        left = tree(out)
        if left != {**NEIGHBOUR, destination.name: scene.finished} and not (raised and left == NEIGHBOUR):
            problems.append((place, sorted(left)))
    report(problems)


def die_at(command, audit, destination, sha, place):
    """For a child process: stop dead at one step, as if killed."""
    place = tuple(json.loads(place))
    steps(lambda: call(command, Path(audit), Path(destination), sha),
          lambda step: os._exit(99) if step == place else None)


@each_command
def test_a_killed_command_leaves_the_destination_absent_or_complete(command, scene):
    """Says nothing about power loss. Unfinished output may remain, under a clear name."""
    problems = []
    for place in scene.places(FILE_STEPS | CLOSES):
        out, destination = scene.new()
        done = child("import sys; import test_bounded_section_audit as t; t.die_at(*sys.argv[1:])",
                     command, scene.audit, destination, scene.sha, json.dumps(place))
        assert done.returncode == 99, (place, done.returncode, done.stderr)
        if tree(destination) not in (None, scene.finished):
            problems.append((place, "incomplete at the requested name"))
        for name in leftovers(out, destination):
            if not re.search(r"(?i)unfinished|incomplete|partial|pending|te?mp", name):
                problems.append((place, "unclear name", name))
        assert (out / "neighbour.txt").read_bytes() == b"not yours"
    report(problems)


@each_command
@pytest.mark.skipif(WINDOWS, reason="Windows has no per-process file-size limit")
def test_a_real_write_failure_part_way_through_a_file(command, scene):
    out, destination = scene.new()
    largest = scene.finished if command == "summary" else scene.finished["training.jsonl"]
    assert len(largest) > 1024, "the limit would never be reached"
    done = child(RUN_MAIN, *arguments(command, scene.audit, destination, scene.sha), limit=1024)
    assert done.returncode == 3 and "Traceback" not in done.stderr, done.stderr
    assert "File too large" in done.stderr
    assert tree(out) == NEIGHBOUR


@each_command
def test_failed_removal_is_reported_as_incomplete_output(command, scene, capsys, monkeypatch):
    place = [step for step in scene.places(FILE_STEPS) if step[0] == "write"][-1]
    out, destination = scene.new()

    def fail(step):
        if step == place:
            raise OSError(errno.ENOSPC, "No space left on device")

    def refuse(*args, **kwargs):
        raise PermissionError(errno.EACCES, "Removal refused")
    result = []
    with monkeypatch.context() as patch:
        for name in ("unlink", "remove", "rmdir"):
            patch.setattr(os, name, refuse)
        steps(lambda: result.append(run(command, scene.audit, destination, capsys, scene.sha)), fail)
    assert_refused(result[0])
    assert not os.path.lexists(destination), "unfinished output is under the requested name"
    left = leftovers(out, destination)
    assert len(left) == 1 and left[0] in result[0].error, (left, result[0].error)
    assert re.search(r"(?i)incomplete|unfinished", result[0].error), result[0].error


# --- 5. an existing destination is never replaced -------------------------------------------

OBSTACLES = ("file", "empty folder", "full folder", "broken link")
each_obstacle = pytest.mark.parametrize("kind", OBSTACLES)


def put_obstacle(path, kind):
    if kind == "file":
        path.write_bytes(b"already here")
    elif kind == "broken link":
        target = path.parent / "missing-target"
        if WINDOWS:
            target.mkdir()
            link_folder(path, target)
            target.rmdir()
        else:
            os.symlink(target, path)
        assert os.path.lexists(path) and not path.exists()
    else:
        path.mkdir()
        if kind == "full folder":
            (path / "keep.txt").write_bytes(b"already here")


@each_command
@each_obstacle
def test_an_existing_destination_is_refused_unchanged(kind, command, scene, capsys):
    out, destination = scene.new()
    put_obstacle(destination, kind)
    before = tree(out)
    result = run(command, scene.audit, destination, capsys, scene.sha)
    assert tree(out) == before
    assert_refused(result)


@each_command
@each_obstacle
def test_a_destination_that_appears_during_the_run_is_never_replaced(kind, command, scene):
    """Creates it at each step in turn, until the command has published its own output."""
    problems, tried = [], 0
    for place in scene.places():
        out, destination = scene.new()
        before = []

        def appear(step, place=place):
            if step == place and not os.path.lexists(destination):
                put_obstacle(destination, kind)
                before.append(tree(destination))
        raised = False
        try:
            steps(lambda: scene.call(destination), appear)
        except (OSError, ValueError):
            raised = True
        if before:
            tried += 1
            if not raised or tree(destination) != before[0] or leftovers(out, destination):
                problems.append((place, "refused" if raised else "reported success", leftovers(out, destination)))
        elif tree(destination) != scene.finished:
            problems.append((place, "published output differs"))
    assert tried, "the destination never appeared in time, so the test would prove nothing"
    report(problems)


# --- 6. who can read the output --------------------------------------------------------------

def windows_access(path):
    """Accounts other than this user with any access, read from Windows and not from mode bits."""
    import ctypes as c
    from ctypes import wintypes as w
    a, k = c.WinDLL("advapi32", use_last_error=True), c.WinDLL("kernel32", use_last_error=True)
    k.LocalFree.argtypes = [c.c_void_p]
    owner, dacl, descriptor, text = c.c_void_p(), c.c_void_p(), c.c_void_p(), w.LPWSTR()
    a.GetNamedSecurityInfoW.argtypes = [w.LPCWSTR, c.c_int, w.DWORD, *[c.POINTER(c.c_void_p)] * 5]
    error = a.GetNamedSecurityInfoW(str(path), 1, 1 | 4, c.byref(owner), None, c.byref(dacl), None,
                                    c.byref(descriptor))
    assert not error, c.WinError(error)
    a.ConvertSidToStringSidW.argtypes = [c.c_void_p, c.POINTER(w.LPWSTR)]
    a.ConvertStringSidToSidW.argtypes = [w.LPCWSTR, c.POINTER(c.c_void_p)]
    a.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        c.c_void_p, w.DWORD, w.DWORD, c.POINTER(w.LPWSTR), c.c_void_p]

    class Trustee(c.Structure):
        _fields_ = [("multiple", c.c_void_p), ("operation", c.c_int), ("form", c.c_int), ("type", c.c_int),
                    ("name", c.c_void_p)]
    a.GetEffectiveRightsFromAclW.argtypes = [c.c_void_p, c.POINTER(Trustee), c.POINTER(w.DWORD)]

    def rights(sid_text):
        sid, mask = c.c_void_p(), w.DWORD()
        assert a.ConvertStringSidToSidW(sid_text, c.byref(sid)), c.WinError(c.get_last_error())
        problem = a.GetEffectiveRightsFromAclW(dacl, c.byref(Trustee(None, 0, 0, 0, sid)), c.byref(mask))
        k.LocalFree(sid)
        assert not problem, c.WinError(problem)
        return mask.value

    def full(sid_text):
        """The full account ID. Windows may list an account by a two-letter name, such as LA."""
        sid, written = c.c_void_p(), w.LPWSTR()
        assert a.ConvertStringSidToSidW(sid_text, c.byref(sid)), c.WinError(c.get_last_error())
        assert a.ConvertSidToStringSidW(sid, c.byref(written))
        k.LocalFree(sid)
        return written.value

    me = subprocess.run(["whoami.exe", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True,
                        check=True).stdout.strip().split('"')[3]
    assert a.ConvertSidToStringSidW(owner, c.byref(text))
    problems = [] if text.value == me else [f"owner {text.value}"]
    assert a.ConvertSecurityDescriptorToStringSecurityDescriptorW(descriptor, 1, 4, c.byref(text), None)
    listed = text.value
    if not dacl.value or "NO_ACCESS_CONTROL" in listed:
        return [*problems, "no access list, so everyone has access"]
    # Every allow entry must name this user. Anything that is not a plain entry is reported.
    for entry in re.findall(r"\(([^()]*)\)", listed):
        kind, _flags, _mask, _object, _inherit, sid = entry.split(";")[:6]
        if kind != "D" and not (kind == "A" and full(sid) == me):
            problems.append(entry)
    for name, sid in (("Everyone", "S-1-1-0"), ("Authenticated Users", "S-1-5-11"), ("Users", "S-1-5-32-545"),
                      ("Administrators", "S-1-5-32-544"), ("SYSTEM", "S-1-5-18")):
        if rights(sid):
            problems.append(f"{name} has effective access {rights(sid):#x}")
    if rights(me) & 0x120089 != 0x120089:  # generic read
        problems.append("the owner cannot read it")
    k.LocalFree(descriptor)
    return problems


def other_access(path):
    """Why a path is not private to the current user, or an empty list."""
    if WINDOWS:
        return windows_access(path)
    info = os.lstat(path)
    problems = [] if info.st_uid == os.geteuid() else [f"owner {info.st_uid}"]
    if info.st_mode & 0o077:
        problems.append(f"mode {stat.S_IMODE(info.st_mode):o}")
    return problems + [name for name in os.listxattr(path) if "acl" in name]


@pytest.fixture
def shared(tmp_path, command):
    """A destination folder that shares whatever is created in it, unless the command prevents that."""
    made = Scene(command, tmp_path)
    original = made.new

    def new():
        out, destination = original()
        if WINDOWS:
            subprocess.run(["icacls.exe", str(out), "/grant", "*S-1-1-0:(OI)(CI)(RX)"], check=True,
                           capture_output=True)
        else:
            out.chmod(0o777)
        return out, destination
    made.new = new
    previous = os.umask(0)
    yield made
    os.umask(previous)


@pytest.mark.parametrize("command", ["summary"])
def test_the_access_check_notices_shared_files_and_folders(command, shared):
    """Shows that the two tests below can fail."""
    out, _ = shared.new()
    (out / "file").write_bytes(b"x")
    (out / "folder").mkdir()
    assert other_access(out / "file") and other_access(out / "folder")


@each_command
def test_published_output_is_private_to_the_owner(command, shared):
    _, destination = shared.new()
    shared.call(destination)
    assert tree(destination) == shared.finished
    paths = [destination, *(sorted(destination.iterdir()) if destination.is_dir() else [])]
    assert len(paths) == (1 if command == "summary" else 5)
    found = {path.name: other_access(path) for path in paths}
    assert not any(found.values()), found


@each_command
def test_unfinished_output_is_private_to_the_owner(command, shared):
    places = set(shared.places(FILE_STEPS | CLOSES))
    out, destination = shared.new()
    problems, looked = [], 0

    def look(step):
        nonlocal looked
        if step not in places:
            return
        for top, folders, files in os.walk(out):
            for name in (*folders, *files):
                if name != "neighbour.txt":
                    looked += 1
                    found = other_access(os.path.join(top, name))
                    if found:
                        problems.append((step, name, found))

    steps(lambda: shared.call(destination), look)
    assert looked, "nothing was seen while it was being written, so the test would prove nothing"
    report(problems)


# --- 7. helpers that do not exist yet -------------------------------------------------------

def helper(module, name):
    try:
        return getattr(importlib.import_module(f"sovereign_workbench.{module}"), name)
    except (ImportError, AttributeError):
        pytest.fail(f"NEW HELPER NOT WRITTEN YET: {module}.{name}")


# text, values, nesting, longest string as written
SCANNED = [
    (b'0', 1, 0, 0), (b'-1.5e+10', 1, 0, 0), (b'true', 1, 0, 0), (b' null ', 1, 0, 0), (b'""', 1, 0, 0),
    (b'[]', 1, 1, 0), (b'{}', 1, 1, 0), (b'[[],{}]', 3, 2, 0), (b'[NaN,-Infinity,Infinity]', 4, 1, 0),
    (b'{"key":"v"}', 2, 1, 3), (b'{"key" \t\r\n : 1 , "b":[1,2]}', 5, 2, 3), (b'{"a":1,"a":[2]}', 4, 2, 1),
    (rb'["a\"b","c\\","[{,:"]', 4, 1, 4), (rb'["\\\"",1]', 3, 1, 4), (rb'["\u00e9"]', 2, 1, 6),
    ('["\N{DECIDUOUS TREE}"]'.encode(), 2, 1, 4), (b'[1 , "x" ,[ "y" ] ]', 5, 2, 1),
]


@pytest.mark.parametrize("data, values, depth, longest", SCANNED)
def test_helper_scan_counts_exactly(data, values, depth, longest):
    scan = helper("bounded_import", "scan_json")
    json.loads(data.decode())  # every example is something the parser accepts
    scan(data, max_depth=depth, max_values=values, max_string=longest)
    for name, limit in (("max_values", values), ("max_depth", depth), ("max_string", longest)):
        if limit:
            with pytest.raises(ValueError):
                scan(data, **{"max_depth": depth, "max_values": values, "max_string": longest, name: limit - 1})


def test_helper_scan_never_counts_less_than_the_parser_builds():
    scan = helper("bounded_import", "scan_json")
    pick = random.Random(5)

    def make(level):
        kind = pick.randrange(8 if level else 5)
        if kind < 5:
            return pick.choice([None, True, -2.5, "", '"\\', "[{:,}]", "\\\\\"", TREE, 10 ** 30])
        size = range(pick.randrange(5))
        return [make(level - 1) for _ in size] if kind < 7 else {f'{i}":[': make(level - 1) for i in size}
    for _ in range(500):
        value = make(6)
        values, depth = count(value)
        data = json.dumps(value, ensure_ascii=pick.random() < .5, indent=pick.choice([None, 1])).encode()
        scan(data, max_depth=depth, max_values=values, max_string=len(data))
        with pytest.raises(ValueError):
            scan(data, max_depth=depth, max_values=values - 1, max_string=len(data))


FILES = [("one.txt", b"1"), ("two.txt", b"22"), ("three.txt", b"333"), ("four.txt", b"4444")]


def test_helper_one_extra_file_is_refused_by_the_file_budget_alone(out):
    publish = helper("bounded_output", "publish_files")
    publish(out / "four", FILES, max_files=4, max_bytes=MIB)
    assert tree(out / "four") == dict(FILES)
    before = tree(out)
    with pytest.raises(ValueError, match=r"\b4 files"):
        publish(out / "new" / "five", [*FILES, ("five.txt", b"")], max_files=4, max_bytes=MIB)
    with pytest.raises(ValueError, match=r"\b4 files"):  # the same name twice is two files
        publish(out / "new" / "again", [*FILES, FILES[0]], max_files=4, max_bytes=MIB)
    assert tree(out) == before


@pytest.mark.parametrize("source", ["file", "folder"])
@each_obstacle
def test_helper_the_final_move_itself_never_replaces(kind, source, out):
    move = helper("bounded_output", "move_new")
    made = out / "made"
    put_obstacle(made, "file" if source == "file" else "full folder")
    put_obstacle(out / "taken", kind)
    before = tree(out)
    with pytest.raises(OSError):
        move(made, out / "taken")
    assert tree(out) == before
    move(made, out / "free")
    assert tree(out / "free") == before["made"] and not os.path.lexists(made)


@each_command
@pytest.mark.skipif(WINDOWS, reason="renameat2 is Linux only")
@pytest.mark.parametrize("code", [errno.EINVAL, errno.ENOSYS])
def test_helper_a_filesystem_without_the_safe_rename_is_refused(code, command, scene, capsys, monkeypatch):
    """Simulated. It does not show what /mnt/c does."""
    helper("bounded_output", "_renameat2")

    def unsupported(*args, **kwargs):
        raise OSError(code, os.strerror(code))
    monkeypatch.setattr("sovereign_workbench.bounded_output._renameat2", unsupported)
    out, destination = scene.new()
    assert_refused(run(command, scene.audit, destination, capsys, scene.sha))
    assert tree(out) == NEIGHBOUR
