"""Synthetic staging decisions. No external signer or real user files."""
import json
from pathlib import Path

import pytest
import stage_signer
from stage_signer import stage_keys  # noqa: F401
from sovereign_workbench import adapters, staging, cli


@pytest.fixture
def plan(tmp_path):
    source = tmp_path / "file"
    source.write_bytes(b"synthetic")
    root = tmp_path / "stage"
    root.mkdir()
    return staging.build_plan(source, root)


@pytest.mark.parametrize("decision", [None, False, 1, "true", True])
def test_no_unsigned_write(tmp_path, plan, decision):
    receipt = dict(operation="stage_copy", target=plan["staged_path"], proposal_sha256="0"*64)
    if decision is not None:
        receipt["authorized"] = decision
    with staging.connect(tmp_path / "db") as db:
        with pytest.raises(staging.StagingError):
            staging.execute(db, plan, receipt)
        assert not db.execute("SELECT * FROM staged_operations").fetchall()
    assert not Path(plan["staged_path"]).exists()


def test_cli_proposes_full_source(monkeypatch, tmp_path, plan):
    seen = []
    def refuse(proposal):
        seen.append(proposal)
        raise adapters.AdapterError("refused")
    monkeypatch.setattr(cli, "request_sovereign_authorization", refuse)
    p = tmp_path / "plan.json"
    p.write_text(json.dumps(plan))
    assert cli.main(["stage-execute", "--plan", str(p), "--state-db", str(tmp_path / "db")]) == 3
    assert not (tmp_path / "db").exists()
    assert seen == [dict(operation="stage_copy", target=plan["staged_path"],
                        report_sha256=plan["plan_id"], source_path=plan["source_path"],
                        source_sha256=plan["source_sha256"], staging_root=plan["staging_root"])]
    assert not Path(plan["staged_path"]).exists()


def test_decision_is_signed():
    r = dict(contract_version="sovereign.authorization.receipt.v4", authorized=False)
    assert adapters._receipt_payload(r) != adapters._receipt_payload(dict(r, authorized=True))


@pytest.mark.parametrize("mode", ["deny", "flip", "legacy", "other-source", "wrong-op"])
def test_signed_refusal_keeps_destination_and_ledger_absent(tmp_path, plan, mode):
    proposal = staging.staging_proposal(plan, rollback=mode == "wrong-op")
    if mode == "other-source":
        proposal["source_path"] += ".other"
    r = stage_signer.sign(proposal, mode not in ("deny", "flip"), "v3" if mode == "legacy" else "v4")
    if mode == "flip":
        r["authorized"] = True
    with staging.connect(tmp_path / "db") as db:
        with pytest.raises(staging.StagingError):
            staging.execute(db, plan, r)
        assert not db.execute("SELECT * FROM staged_operations").fetchall()
    assert not (tmp_path / "test-grants.db").exists()
    assert not Path(plan["staged_path"]).exists()


def test_denied_rollback_keeps_staged_file(tmp_path, plan):
    with staging.connect(tmp_path / "db") as db:
        staging.execute(db, plan, stage_signer.grant(plan))
        denied = stage_signer.sign(staging.staging_proposal(plan, rollback=True), False)
        with pytest.raises(staging.StagingError):
            staging.rollback(db, plan["plan_id"], lambda _: denied)
        assert db.execute("SELECT status FROM staged_operations").fetchone() == ("staged",)
        assert Path(plan["staged_path"]).read_bytes() == b"synthetic"
