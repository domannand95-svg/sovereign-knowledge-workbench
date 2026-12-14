"""Rollback ownership v0.1. Real disposable SQLite files, synthetic v4 signer."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest
import stage_signer
from stage_signer import stage_keys  # noqa: F401
from sovereign_workbench import adapters, cli, companion, staging


@pytest.fixture
def op(tmp_path):
    source = tmp_path / "note.txt"
    source.write_bytes(b"ordinary")
    root = tmp_path / "stage"
    root.mkdir()
    plan = staging.build_plan(source, root)
    path = tmp_path / "journal.db"
    with closing(staging.connect(path)) as db:
        staging.execute(db, plan, stage_signer.grant(plan))
        yield SimpleNamespace(db=db, path=path, plan=plan, key=plan["plan_id"],
                              target=Path(plan["staged_path"]), source=source,
                              ledger=tmp_path / "test-grants.db")


def state(op):
    with closing(sqlite3.connect(op.path, timeout=0)) as reader:
        reader.row_factory = sqlite3.Row
        return dict(reader.execute("SELECT * FROM staged_operations WHERE plan_id=?", (op.key,)).fetchone())


def grants(op):
    with closing(sqlite3.connect(op.ledger)) as reader:
        return [json.loads(row[0]) for row in reader.execute("SELECT receipt_json FROM consumed_grants")
                if json.loads(row[0])["operation"] == "rollback_stage_copy"]


def service(op, authorize):
    return companion.CompanionService(companion.CompanionConfig(
        op.path.parent / "jobs.db", op.path, "inert"), authorizer=authorize)


def invoke_cli(op):
    return cli.main(["stage-rollback", op.key, "--state-db", str(op.path)])


def blocked(op):
    before = state(op)
    old = grants(op)
    with closing(staging.connect(op.path)) as fresh:
        staging.recover(fresh)
        assert state(op) == before
        with pytest.raises(staging.StagingError):
            staging.rollback(fresh, op.key, lambda _: pytest.fail("unexpected authorization"))
    assert state(op) == before and grants(op) == old


@pytest.mark.parametrize("first", ["cli", "companion"])
def test_r1_r2_r3_r4_r10_r11_cross_connection_claim(op, monkeypatch, first):
    calls = []

    def authorize(proposal):
        calls.append(proposal)
        assert len(calls) == 1
        before = state(op)
        assert before["status"] == "rollback_running"
        assert before["rollback_phase"] == "awaiting_approval"
        assert before["rollback_attempt_id"] and before["rollback_receipt_json"] is None
        with closing(sqlite3.connect(op.path, timeout=0)) as other:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
        staging.recover(op.db)
        if first == "cli":
            with pytest.raises((staging.StagingError, companion.CompanionError)):
                service(op, authorize).rollback(op.key, {})
        else:
            assert invoke_cli(op) == 3
        assert state(op) == before and grants(op) == []
        assert op.target.read_bytes() == b"ordinary"
        return stage_signer.sign(proposal)

    monkeypatch.setattr(cli, "request_sovereign_authorization", authorize)
    if first == "cli":
        assert invoke_cli(op) == 0
    else:
        assert service(op, authorize).rollback(op.key, {})["status"] == "rolled_back"
    assert state(op)["status"] == "rolled_back"
    blocked(op)
    assert len(calls) == len(grants(op)) == 1
    assert op.source.read_bytes() == b"ordinary" and not op.target.exists()


@pytest.mark.parametrize("mode", ["denied", "unavailable", "wrong-grant"])
def test_r5_r6_r7_no_effect_and_new_owner(op, mode):
    owners = []

    def approve(proposal):
        owners.append(state(op)["rollback_attempt_id"])
        if len(owners) == 1:
            if mode == "unavailable":
                raise adapters.AdapterError("no approval")
            if mode == "wrong-grant":
                return stage_signer.grant(op.plan)
            return stage_signer.sign(proposal, False)
        return stage_signer.sign(proposal)

    before = state(op)
    with pytest.raises((staging.StagingError, adapters.AdapterError)):
        staging.rollback(op.db, op.key, approve)
    row = state(op)
    assert row["status"] == "staged" and row["rollback_json"] == before["rollback_json"]
    assert row["rollback_phase"] is row["rollback_attempt_id"] is row["rollback_receipt_json"] is None
    assert grants(op) == [] and op.target.read_bytes() == b"ordinary"
    staging.rollback(op.db, op.key, approve)
    assert all(owners) and len(set(owners)) == 2


def test_r7_changed_copy_never_removed(op):
    def change(proposal):
        op.target.write_bytes(b"modified")
        return stage_signer.sign(proposal)

    with pytest.raises(staging.StagingError):
        staging.rollback(op.db, op.key, change)
    assert op.target.read_bytes() == b"modified"
    assert state(op)["status"] not in {"staged", "rolled_back"}


@pytest.mark.parametrize("stop", ["before", "after", "normal"])
def test_r8_r9_r11_r13_removal_boundary(op, monkeypatch, stop):
    original = staging.remove_verified
    observations = []

    def remove(target, identity):
        row = state(op)
        assert row["status"] == "rollback_running" and row["rollback_attempt_id"]
        assert row["rollback_phase"] == "removal_pending"
        assert grants(op) == [json.loads(row["rollback_receipt_json"])]
        observations.append(row)
        if stop == "before":
            raise OSError("before removal")
        original(target, identity)
        if stop == "after":
            raise OSError("after removal")

    monkeypatch.setattr(staging, "remove_verified", remove)
    if stop == "normal":
        assert staging.rollback(op.db, op.key, stage_signer.sign)["status"] == "rolled_back"
    else:
        with pytest.raises((staging.StagingError, OSError)):
            staging.rollback(op.db, op.key, stage_signer.sign)
        assert state(op) == observations[0]
        blocked(op)
    assert len(observations) == 1 and op.target.exists() == (stop == "before")


@pytest.mark.parametrize("phase", ["awaiting_approval", "authorization_pending", "removal_pending"])
def test_r6_r10_stale_owner_cannot_advance_or_finalize(op, monkeypatch, phase):
    changed = []
    real_consume = adapters._consume

    def replace_owner():
        assert state(op)["rollback_phase"] == phase
        with sqlite3.connect(op.path) as other:
            other.execute("UPDATE staged_operations SET rollback_attempt_id='successor'")
        changed.append(state(op))

    def authorize(proposal):
        if phase == "awaiting_approval":
            replace_owner()
            raise adapters.AdapterError("denied")
        return stage_signer.sign(proposal)

    def consume(receipt):
        real_consume(receipt)
        if phase == "authorization_pending":
            replace_owner()

    monkeypatch.setattr(adapters, "_consume", consume)
    monkeypatch.setattr(staging, "remove_verified", lambda *_: replace_owner())
    with pytest.raises((staging.StagingError, adapters.AdapterError)):
        staging.rollback(op.db, op.key, authorize)
    assert len(changed) == 1 and state(op) == changed[0]
    assert op.target.exists()


def test_r10_late_failure_preserves_success(op, monkeypatch):
    original = staging.remove_verified
    committed = []

    def remove(target, identity):
        original(target, identity)
        with sqlite3.connect(op.path) as other:
            other.execute("UPDATE staged_operations SET status='rolled_back',error=NULL")
        committed.append(state(op))
        raise OSError("late failure")

    monkeypatch.setattr(staging, "remove_verified", remove)
    with pytest.raises((staging.StagingError, OSError)):
        staging.rollback(op.db, op.key, stage_signer.sign)
    assert len(committed) == 1 and state(op) == committed[0]


def test_r12_legacy_interruption_preserved(op):
    with op.db:
        op.db.execute("UPDATE staged_operations SET status='rollback_running',rollback_receipt_json=?",
                      (json.dumps(stage_signer.grant(op.plan, rollback=True)),))
        columns = {r[1] for r in op.db.execute("PRAGMA table_info(staged_operations)")}
        if "rollback_phase" in columns:
            op.db.execute("ALTER TABLE staged_operations DROP COLUMN rollback_phase")
            op.db.execute("ALTER TABLE staged_operations DROP COLUMN rollback_attempt_id")
    op.target.unlink()
    with closing(staging.connect(op.path)):
        assert state(op)["rollback_attempt_id"] is state(op)["rollback_phase"] is None
    blocked(op)


class CommitFault:
    """Stop just before COMMIT or lose its acknowledgement after it returns."""
    def __init__(self, db, point, after):
        self.db, self.point, self.after = db, point, after
        self.hit = False

    def __getattr__(self, name):
        return getattr(self.db, name)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return self.db.__exit__(*args)

    def commit(self):
        if self.point != "ledger":
            status, phase = self.db.execute("SELECT status,rollback_phase FROM staged_operations").fetchone()
            if (status if status == "rolled_back" else phase) != self.point:
                return self.db.commit()
        self.hit = True
        if self.after:
            self.db.commit()
        raise sqlite3.OperationalError("injected commit interruption")


@pytest.mark.parametrize("point", ["authorization_pending", "ledger", "removal_pending", "rolled_back"])
@pytest.mark.parametrize("after", [False, True])
def test_r14_r15_r16_r17_interruption(op, monkeypatch, point, after):
    issued, faults = [], []
    original = adapters.connect_state

    def authorize(proposal):
        issued.append(stage_signer.sign(proposal))
        return issued[0]

    def wrapped(connection):
        faults.append(CommitFault(connection, point, after))
        return faults[-1]

    def ledger(path):
        row = state(op)
        assert row["rollback_phase"] == "authorization_pending"
        assert json.loads(row["rollback_receipt_json"]) == issued[0]
        return wrapped(original(path))

    db = op.db
    if point == "ledger":
        monkeypatch.setattr(adapters, "connect_state", ledger)
    else:
        db = wrapped(db)
    with pytest.raises((sqlite3.Error, staging.StagingError)):
        staging.rollback(db, op.key, authorize)
    assert len(faults) == 1 and faults[0].hit and not db.in_transaction
    assert len(issued) == 1
    row = state(op)
    assert row["status"] == ("rolled_back" if after and point == "rolled_back" else "rollback_running")
    if point != "rolled_back":
        expected = {"authorization_pending": "awaiting_approval", "ledger": "authorization_pending",
                    "removal_pending": "authorization_pending"}[point]
        assert row["rollback_phase"] == (point if after and point != "ledger" else expected)
    consumed = point in {"removal_pending", "rolled_back"} or (point == "ledger" and after)
    assert grants(op) == (issued if consumed else [])
    assert op.target.exists() == (point != "rolled_back")
    blocked(op)


def test_r8_r15_receipt_substitution_stops_before_removal(op, monkeypatch):
    consume = adapters._consume
    replaced = []

    def swap(receipt):
        consume(receipt)
        different = stage_signer.grant(op.plan, rollback=True)
        with sqlite3.connect(op.path) as other:
            other.execute("UPDATE staged_operations SET rollback_receipt_json=?", (json.dumps(different),))
        replaced.append(state(op))

    monkeypatch.setattr(adapters, "_consume", swap)
    with pytest.raises(staging.StagingError):
        staging.rollback(op.db, op.key, stage_signer.sign)
    assert replaced == [state(op)] and op.target.exists()
    blocked(op)


def test_r11_interruption_waiting_for_authorization(op):
    class Interrupted(BaseException):
        pass

    def stop(proposal):
        raise Interrupted

    with pytest.raises(Interrupted):
        staging.rollback(op.db, op.key, stop)
    assert state(op)["rollback_phase"] == "awaiting_approval"
    assert op.target.exists() and grants(op) == []
    blocked(op)
