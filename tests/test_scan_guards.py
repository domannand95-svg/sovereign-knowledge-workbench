import sys
from types import SimpleNamespace

import pytest
from sovereign_workbench import companion, package, repository_artifacts, extract


def test_private_output_preserves_sibling(tmp_path):
    target = tmp_path / "out"
    sibling = tmp_path / "out.tmp"
    sibling.write_bytes(b"keep")
    package.write_review_package({}, target)
    assert sibling.read_bytes() == b"keep"


def test_companion_denies_unlisted_before_open(tmp_path):
    cfg = companion.CompanionConfig(tmp_path / "db", tmp_path / "staging", "token")
    with pytest.raises(companion.CompanionError):
        companion.CompanionService(cfg).plan(dict(source_path=str(tmp_path/"missing"), staging_root=str(tmp_path)))


def test_pdf_stops_at_limit(monkeypatch):
    def pages():
        yield SimpleNamespace(extract_text=lambda: "page")
        raise AssertionError("extra page")
    monkeypatch.setitem(sys.modules, "pypdf", SimpleNamespace(PdfReader=lambda _: SimpleNamespace(pages=pages())))
    assert extract.extract_text_from_bytes(b"", ".pdf", max_chars=4) == ("page", "extracted")


def test_regular_files_only(tmp_path):
    with pytest.raises((ValueError, OSError)):
        repository_artifacts._file_hash(tmp_path)


@pytest.mark.parametrize("value", ["-1", "+2", "65537", "1,1", " 5"])
def test_invalid_body_size(value):
    from email.message import Message
    from sovereign_workbench.http_limits import body_length
    headers = Message()
    headers["Content-Length"] = value
    with pytest.raises(ValueError):
        body_length(headers)


def test_spreadsheet_safe_strings():
    from sovereign_workbench.review_batches import _spreadsheet_cell
    for prefix in ("=", "+", "-", "@", "\t="):
        assert _spreadsheet_cell(prefix + "sample").startswith("'")
    assert _spreadsheet_cell("document") == "document"


def test_lineage_cannot_be_split_with_two_labels(tmp_path):
    from sovereign_workbench.review_batches import connect, admit, _trusted_splits, register_intake_root
    from sovereign_workbench.intake import scan_files
    root = tmp_path / "sources"
    root.mkdir()
    for name in ("alpha.txt", "beta.txt"):
        (root / name).write_text("same bytes")
    with connect(tmp_path / "lineage.db") as db:
        register_intake_root(db, root, purpose="test", allowed_suffixes={".txt"})
        admit(db, root, scan_files(root))
        ids = list(db.execute("SELECT source_id FROM review_sources"))
        check = _trusted_splits(db)
        check(ids[0][0], "TRAIN_ELIGIBLE")
        with pytest.raises(ValueError, match="cannot cross"):
            check(ids[1][0], "HELD_OUT_LOCKED")


def test_rebound_parent_refused(tmp_path):
    from sovereign_workbench.guarded_io import publish, read_regular, remove_verified
    root, other = tmp_path/"root", tmp_path/"other"
    root.mkdir()
    other.mkdir()
    same = other/"source.txt"
    same.write_bytes(b"same")
    identity = same.stat()
    try:
        (root/"directory").symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip("creating symlinks unavailable")
    alias = root/"directory"/same.name
    with pytest.raises(OSError):
        read_regular(alias, 100)
    with pytest.raises(OSError):
        publish(alias, b"other")
    with pytest.raises(OSError):
        remove_verified(alias, identity)
    assert same.read_bytes() == b"same"


def test_stage_uses_verified_snapshot(tmp_path, monkeypatch):
    from sovereign_workbench import staging
    source = tmp_path/"source"
    source.write_bytes(b"authorized")
    plan = staging.build_plan(source, tmp_path)
    original = staging.publish

    def change_before_publish(target, data, **kwargs):
        source.write_bytes(b"changed")
        return original(target, data, **kwargs)

    monkeypatch.setattr(staging, "publish", change_before_publish)
    with staging.connect(tmp_path/"db") as db:
        staging.execute(db, plan, {"operation": "stage_copy", "target": plan["staged_path"],
                                   "proposal_sha256": "0" * 64})
    from pathlib import Path
    assert Path(plan["staged_path"]).read_bytes() == b"authorized"


def test_fifo_is_rejected_before_read(tmp_path):
    import os
    if not hasattr(os, "mkfifo"):
        pytest.skip("Unix FIFO")
    path = tmp_path/"pipe"
    os.mkfifo(path)
    with pytest.raises(OSError):
        repository_artifacts._file_hash(path)


def test_relationship_uses_source_root_and_exact_digest(tmp_path):
    from sovereign_workbench.review_batches import connect, register_intake_root, admit, create_next, store_relationships
    from sovereign_workbench.intake import scan_files
    from sovereign_workbench.family_audit import audit_family_lineage
    with connect(tmp_path/"audit.db") as db:
        for name in ("a", "b"):
            root = tmp_path/name
            root.mkdir()
            (root/"target.txt").write_text(name)
            if name == "a":
                (root/"origin.txt").write_text("origin")
            register_intake_root(db, root, purpose="test", allowed_suffixes={".txt"})
            admit(db, root, scan_files(root))
        batch = create_next(db)
        source = db.execute("SELECT source_id FROM review_sources WHERE relative_path='origin.txt'").fetchone()[0]
        import hashlib
        edges = [{"source_id": source, "related_relative_path": "target.txt",
                  "related_sha256": hashlib.sha256(name).hexdigest(), "confidence": 0.8,
                  "relationship_type": "VERSION_SIBLING", "evidence": name.decode()} for name in (b"a", b"b")]
        store_relationships(db, batch["batch_id"], edges)
        result = audit_family_lineage(db)["explicit_relationships"]
        resolved = {row["evidence"]: row["related_source_id"] for row in result}
        assert resolved["a"] and resolved["b"] is None
