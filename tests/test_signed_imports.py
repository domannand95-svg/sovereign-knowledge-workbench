"""Workbench #3: who approved an import, and which family decides the dataset split."""
import csv
import json
import sqlite3

import pytest

from sovereign_workbench import cli, review_batches as rb, signed_imports as si
from sovereign_workbench.intake import scan_files
from test_review_batches import _allocation

PASSPHRASE = "a long test passphrase"


class Case:
    def __init__(self, tmp_path, contents, *, signed=True, **changes):
        self.path = tmp_path
        source = tmp_path / "source"
        source.mkdir()
        for name, text in contents.items():
            (source / name).write_text(text, encoding="utf-8")
        self.db = rb.connect(tmp_path / "state.db")
        rb.register_intake_root(self.db, source, purpose="test", allowed_suffixes={".txt"})
        rb.admit(self.db, source, scan_files(source))
        self.batch = rb.create_next(self.db, limit=400)["batch_id"]
        self.review = tmp_path / "review.csv"
        rb.export_review_csv(self.db, self.batch, self.review)
        self.key = self.new_key("ana")
        if signed:
            si.enrol(self.db, "Ana", self.key.public_key().public_bytes_raw().hex())
        self.rows = self.complete(**changes)

    def new_key(self, name):
        path = self.path / f"{name}.pem"
        si.create_key(path, PASSPHRASE)
        return si.load_key(path, PASSPHRASE)

    def complete(self, **changes):
        with self.review.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        for row in rows:
            row.update({"decision": "APPROVE", "topic": "Other", "maturity": "Research",
                        "authority": "No authority", "confidence": "HIGH", "privacy_status": "Reviewed",
                        "canonical_status": "CANONICAL", "review_note": "Read in full", "reviewer": "Ana", **changes})
        return self.write(rows)

    def write(self, rows):
        with self.review.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=rb.REVIEW_COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
        return rb.parse_review_csv(self.review.read_bytes())

    def envelope(self, data, subject, purpose=si.REVIEW, key=None, reviewer="Ana", **changes):
        value = {**si.sign(key or self.key, purpose=purpose, reviewer=reviewer, data=data, subject=subject), **changes}
        path = self.path / "signature.json"
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def sign_review(self, **options):
        return self.envelope(self.review.read_bytes(), rb.review_subject(self.rows), **options)

    def import_review(self, **options):
        return rb.import_review_csv(self.db, self.review, self.sign_review(**options))

    def allocations(self, splits, labels=None):
        path = self.path / "allocations.jsonl"
        values = []
        for index, (row, split) in enumerate(zip(self.rows, splits)):
            value = {**_allocation(row, index, split), "reviewer": "Ana"}
            if labels:
                value["source_family_id"] = labels[index]
            value.pop("allocation_sha256")
            canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            values.append({**value, "allocation_sha256": rb.hashlib.sha256(canonical.encode()).hexdigest()})
        path.write_text("".join(json.dumps(value) + "\n" for value in values), encoding="utf-8")
        return path

    def sign_allocations(self, path, decisions=None, **options):
        data = path.read_bytes()
        decisions = decisions or {row["source_id"]: rb.review_decision_id(row) for row in self.rows}
        subject = si.decisions_subject({source: decisions[source] for source in rb.allocated_sources(data)})
        return self.envelope(data, subject, si.ALLOCATION, **options)

    def count(self, table):
        return self.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


@pytest.fixture
def case(tmp_path):
    made = []

    def build(contents=None, **options):
        made.append(Case(tmp_path, contents or {"a.txt": "first", "b.txt": "second"}, **options))
        return made[0]
    yield build
    for item in made:
        item.db.close()


# ---- 3a: the reviewer

def test_signed_review_is_imported_and_tied_to_its_signature(case):
    c = case()
    assert c.import_review() == 2 and c.import_review() == 0
    assert si.signed_decisions(c.db) == {rb.review_decision_id(row) for row in c.rows}
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        c.db.execute("DELETE FROM archive_signed_imports")
    c.db.rollback()


def test_forged_reviewer_name_with_recomputed_hashes_is_refused(case):
    c = case()
    # The file is internally consistent: every hash is computed from the forged text itself.
    with pytest.raises(ValueError, match="only signed imports"):
        rb.import_review_csv(c.db, c.review)
    forger = c.new_key("forger")
    with pytest.raises(ValueError, match="not enrolled"):
        c.import_review(key=forger)
    # Claiming Ana's public key with another key's signature.
    with pytest.raises(ValueError, match="not valid"):
        c.import_review(key=forger, public_key=c.key.public_key().public_bytes_raw().hex())
    assert c.count("archive_review_decisions") == c.count("archive_signed_imports") == 0


def test_enrolled_reviewer_cannot_sign_as_someone_else(case):
    c = case(reviewer="Ben")
    with pytest.raises(ValueError, match="must name the reviewer"):
        c.import_review()
    with pytest.raises(ValueError, match="not enrolled for the named"):
        c.import_review(reviewer="Ben")
    assert c.count("archive_review_decisions") == 0


def test_signature_does_not_carry_to_another_file_batch_or_purpose(case):
    c = case()
    signature = c.sign_review()
    c.rows[0]["decision"] = "REJECT"
    c.write(c.rows)
    with pytest.raises(ValueError, match="different file"):
        rb.import_review_csv(c.db, c.review, signature)
    with pytest.raises(ValueError, match="different kind"):
        c.import_review(purpose=si.ALLOCATION)
    # A file that leaves out part of the frozen batch does not describe what was exported.
    c.rows = c.write(c.rows[:1])
    with pytest.raises(ValueError, match="do not match this database"):
        c.import_review()
    assert c.count("archive_review_decisions") == 0


@pytest.mark.parametrize("change", ["reviewer", "file_sha256", "subject_sha256", "signature", "extra", "duplicate"])
def test_changed_envelopes_are_refused(case, change):
    c = case()
    path = c.sign_review()
    value = json.loads(path.read_text())
    if change == "extra":
        path.write_text(json.dumps({**value, "note": "x"}))
    elif change == "duplicate":
        path.write_text(path.read_text().replace("{", '{"purpose": "review-decisions", ', 1))
    else:
        value[change] = "Ben" if change == "reviewer" else "0" * len(value[change])
        path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="contract|enrolled|not valid"):
        rb.import_review_csv(c.db, c.review, path)
    assert c.count("archive_review_decisions") == 0


def test_revoked_key_loses_trust_for_past_and_future_work(case):
    c = case()
    c.import_review()
    si.revoke(c.db, c.key.public_key().public_bytes_raw().hex(), "lost laptop")
    assert si.signed_decisions(c.db) == set()
    with pytest.raises(ValueError, match="revoked"):
        c.import_review()
    with pytest.raises(ValueError, match="only signed imports"):  # revocation is no way back
        rb.import_review_csv(c.db, c.review)
    replacement = c.new_key("replacement")
    si.enrol(c.db, "Ana", replacement.public_key().public_bytes_raw().hex())
    c.import_review(key=replacement)
    assert len(si.signed_decisions(c.db)) == 2


def test_without_enrolment_unsigned_imports_work_as_before(case):
    c = case(signed=False)
    assert rb.import_review_csv(c.db, c.review) == 2
    assert si.signed_decisions(c.db) == set()


def test_older_signed_file_cannot_replace_a_newer_decision(case):
    c = case()
    approve, older = c.review.read_bytes(), c.sign_review()
    older = older.rename(older.with_name("older.json"))
    c.rows = c.write([{**row, "decision": "REJECT"} for row in c.rows])
    assert c.import_review() == 2
    rejected = c.review.read_bytes()
    c.review.write_bytes(approve)
    with pytest.raises(ValueError, match="signed before"):
        rb.import_review_csv(c.db, c.review, older)
    c.rows = rb.parse_review_csv(approve)
    assert c.import_review() == 2  # signed again, so it is now the reviewer's latest word
    # Signing replaced wording again would record nothing, so it is refused, not ignored.
    c.review.write_bytes(rejected)
    c.rows = rb.parse_review_csv(rejected)
    with pytest.raises(ValueError, match="already been replaced"):
        c.import_review()


def test_file_signed_before_a_local_decision_cannot_replace_it(case):
    c = case()
    signature = c.sign_review()
    rb.record_review_decision(c.db, {**c.rows[0], "decision": "QUARANTINE"})
    with pytest.raises(ValueError, match="signed before"):
        rb.import_review_csv(c.db, c.review, signature)


def test_newer_signed_decision_is_not_accepted_without_effect(case, monkeypatch, tmp_path):
    c = case()
    with monkeypatch.context() as patch:  # the first import ran while this computer's clock was fast
        patch.setattr(rb, "_now", lambda: "2999-01-01T00:00:00.000000Z")
        c.import_review()
    c.rows = c.complete(decision="REJECT", review_note="Not suitable after all")
    with pytest.raises(ValueError, match="clock is behind"):
        c.import_review()
    assert c.count("archive_review_decisions") == 2
    with monkeypatch.context() as patch:
        patch.setattr(rb, "_now", lambda: "2999-01-01T00:00:01.000000Z")
        assert c.import_review() == 2
    assert not rb.export_staging_manifest(c.db, tmp_path / "staging.json")["items"]


@pytest.mark.parametrize("when", ["2999-01-01T00:00:00+00:00", "2026-01-01T00:00:00", "yesterday"])
def test_impossible_signing_times_are_refused(case, monkeypatch, when):
    c = case()
    with monkeypatch.context() as patch:
        patch.setattr(si, "_now", lambda: when)
        signature = c.sign_review()
    with pytest.raises(ValueError, match="signing time"):
        rb.import_review_csv(c.db, c.review, signature)


def test_reviewer_shown_the_wrong_file_names_cannot_approve(case):
    c = case()
    names = [row["source_path"] for row in c.rows]
    c.rows = c.write([{**row, "source_path": name} for row, name in zip(c.rows, reversed(names))])
    with pytest.raises(ValueError, match="do not match this database"):
        c.import_review()


def test_staging_manifest_needs_trusted_signatures(case, tmp_path):
    c = case(signed=False)
    rb.import_review_csv(c.db, c.review)
    assert len(rb.export_staging_manifest(c.db, tmp_path / "before.json")["items"]) == 2
    si.enrol(c.db, "Ana", c.key.public_key().public_bytes_raw().hex())
    with pytest.raises(ValueError, match="trusted signature"):
        rb.export_staging_manifest(c.db, tmp_path / "unsigned.json")
    assert not (tmp_path / "unsigned.json").exists()
    c.import_review()
    assert len(rb.export_staging_manifest(c.db, tmp_path / "signed.json")["items"]) == 2


# ---- 3a: allocations rest on one signed decision

def test_allocation_must_be_signed_for_the_current_signed_decision(case):
    c = case()
    c.import_review()
    path = c.allocations(["TRAIN_ELIGIBLE", "HELD_OUT_LOCKED"])
    with pytest.raises(ValueError, match="only signed imports"):
        rb.import_dataset_allocations(c.db, path)
    stale = c.sign_allocations(path)
    # A later decision, typed on the local screen with the same name but no signature.
    row = {**c.rows[0], "review_note": "changed my mind", "decision": "REJECT"}
    rb.record_review_decision(c.db, row)
    with pytest.raises(ValueError, match="do not match this database"):
        rb.import_dataset_allocations(c.db, path, stale)
    current = {r["source_id"]: rb.review_decision_id(r) for r in (row, c.rows[1])}
    with pytest.raises(ValueError, match="no trusted reviewer signed"):
        rb.import_dataset_allocations(c.db, path, c.sign_allocations(path, current))
    assert c.count("archive_dataset_allocations") == 0
    c.rows = c.write([row, c.rows[1]])
    c.import_review()
    assert rb.import_dataset_allocations(c.db, path, c.sign_allocations(path)) == 2
    assert si.signed_allocations(c.db) == set(current.items())


def test_dataset_export_needs_trusted_signatures_throughout(case, tmp_path):
    c = case({f"{n:03}.txt": f"document {n}" for n in range(400)}, signed=False)
    path = c.allocations(["TRAIN_ELIGIBLE"] * 300 + ["HELD_OUT_LOCKED"] * 100)
    rb.import_review_csv(c.db, c.review)
    rb.import_dataset_allocations(c.db, path)
    out = [tmp_path / "train.jsonl", tmp_path / "eval.jsonl"]
    public = c.key.public_key().public_bytes_raw().hex()
    si.enrol(c.db, "Ana", public)
    with pytest.raises(ValueError, match="trusted signature"):
        rb.export_training_split(c.db, *out)
    c.import_review()  # the same decisions, now signed
    with pytest.raises(ValueError, match="trusted signature"):
        rb.export_training_split(c.db, *out)
    rb.import_dataset_allocations(c.db, path, c.sign_allocations(path))
    assert rb.export_training_split(c.db, *out)["train_examples"] == 300
    si.revoke(c.db, public, "exposed")
    with pytest.raises(ValueError, match="trusted signature"):
        rb.export_training_split(c.db, tmp_path / "t2", tmp_path / "e2")
    assert not (tmp_path / "t2").exists()


def test_reviewer_and_operator_commands_work_together(case, monkeypatch, capsys, tmp_path):
    c = case(signed=False)
    monkeypatch.setattr("getpass.getpass", lambda _: PASSPHRASE)
    db, key, review = str(tmp_path / "state.db"), str(tmp_path / "cli.pem"), str(c.review)

    def run(*args):
        code = cli.main(list(args))
        text = capsys.readouterr().out
        return code, json.loads(text) if text else {}
    public = run("archive-reviewer-key", key)[1]["public_key"]
    assert b"ENCRYPTED" in (tmp_path / "cli.pem").read_bytes()
    assert run("archive-reviewer-enrol", "--reviewer", "Ana", "--public-key", public, "--state-db", db)[0] == 0
    assert run("archive-review-import", review, "--state-db", db)[0] != 0
    sig = [str(tmp_path / "1.json"), str(tmp_path / "2.json")]
    who = ("--reviewer", "Ana", "--private-key", key, "--output")
    assert run("archive-import-sign", review, *who, sig[0])[0] == 0
    code, value = run("archive-review-import", review, "--state-db", db, "--signature", sig[0])
    assert code == 0 and value["imported"] == 2 and value["reviewer_signature_verified"] is True
    allocations = str(c.allocations(["TRAIN_ELIGIBLE", "HELD_OUT_LOCKED"]))
    assert run("archive-import-sign", review, "--allocations", allocations, *who, sig[1])[0] == 0
    code, value = run("archive-dataset-allocate", allocations, "--state-db", db, "--signature", sig[1])
    assert code == 0 and value["imported"] == 2 and value["reviewer_signature_verified"] is True
    assert run("archive-reviewer-revoke", "--public-key", public, "--reason", "done", "--state-db", db)[0] == 0


# ---- 3b: the family comes from the database, not from the file

def test_related_sources_with_different_labels_cannot_be_split(case, tmp_path):
    texts = {f"{n:03}.txt": f"document {n}" for n in range(398)}
    c = case({"copy-one.txt": "same words", "copy-two.txt": "same words", **texts}, signed=False)
    rb.import_review_csv(c.db, c.review)
    c.rows.sort(key=lambda row: not row["source_path"].startswith("copy"))
    labels = [f"label-{n}" for n in range(400)]  # every source claims to be unrelated
    crossing = ["TRAIN_ELIGIBLE", "HELD_OUT_LOCKED"] + ["TRAIN_ELIGIBLE"] * 299 + ["HELD_OUT_LOCKED"] * 99
    with pytest.raises(ValueError, match="derived source family cannot cross"):
        rb.import_dataset_allocations(c.db, c.allocations(crossing, labels))
    assert c.count("archive_dataset_allocations") == 0
    together = ["TRAIN_ELIGIBLE"] * 300 + ["HELD_OUT_LOCKED"] * 100
    path = c.allocations(together, labels)
    assert rb.import_dataset_allocations(c.db, path) == 400
    assert rb.export_training_split(c.db, tmp_path / "t", tmp_path / "e")["evaluation_examples"] == 100
    # A crossing already in the database, from before the import check existed, stops the export.
    c.db.execute("DROP TRIGGER archive_dataset_allocations_no_update")
    c.db.execute("UPDATE archive_dataset_allocations SET allocation='HELD_OUT_LOCKED' WHERE source_id=?",
                 (c.rows[0]["source_id"],))
    c.db.commit()
    with pytest.raises(ValueError, match="derived source family cannot cross"):
        rb.export_training_split(c.db, tmp_path / "t2", tmp_path / "e2")
    assert not (tmp_path / "t2").exists() and not (tmp_path / "e2").exists()
