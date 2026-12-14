from __future__ import annotations

from .private_paths import check_directory, check_copy, connect_state

from .adapters import AdapterError, consume_staging_grant, verify_staging_grant
from .guarded_io import hash_regular, read_regular, publish, remove_verified

import hashlib
import json
import os
import sqlite3
import secrets
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path


class StagingError(RuntimeError):
    pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS staged_operations (
  plan_id TEXT PRIMARY KEY,
  plan_json TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('planned','staging','staged','rollback_running','rolled_back','failed')),
  receipt_json TEXT,
  rollback_receipt_json TEXT,
  rollback_json TEXT,
  error TEXT
);
"""


def _canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _hash_file(path: Path, maximum: int) -> tuple[str, int]:
    return hash_regular(path, maximum)


def build_plan(source: Path, staging_root: Path, *, max_bytes: int = 100 * 1024 * 1024) -> dict:
    source = source.absolute()
    source.lstat()
    root = staging_root.absolute()
    if source.is_symlink() or not source.is_file() or not root.is_dir():
        raise StagingError("Source and staging root must be regular contained objects")
    check_directory(root)
    source_hash, size = _hash_file(source, max_bytes)
    core = {"contract_version":"sovereign.workbench.stage-plan.v1", "operation":"stage_copy",
            "source_path":str(source), "source_sha256":source_hash, "source_size":size,
            "staging_root":str(root), "authority":"none"}
    plan_id = hashlib.sha256(b"SOVEREIGN_WORKBENCH_STAGE_PLAN_V1" + _canonical(core)).hexdigest()
    core["plan_id"] = plan_id
    core["staged_path"] = str(root / plan_id / source.name)
    return core


def verify_plan(plan: dict) -> None:
    required = {"contract_version","operation","source_path","source_sha256","source_size",
                "staging_root","authority","plan_id","staged_path"}
    version = plan.get("contract_version") if isinstance(plan, dict) else None
    retry = version == "sovereign.workbench.stage-plan.v2"
    if retry:
        required |= {"retry_of_plan_id", "parent_snapshot_sha256", "attempt_nonce"}
        for field in ("retry_of_plan_id", "parent_snapshot_sha256", "attempt_nonce"):
            value = plan.get(field)
            if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
                raise StagingError("Invalid retry attempt identity")
    if not isinstance(plan, dict) or set(plan) != required or version not in {
            "sovereign.workbench.stage-plan.v1", "sovereign.workbench.stage-plan.v2"} \
            or plan["operation"] != "stage_copy" or plan["authority"] != "none":
        raise StagingError("Invalid staging plan contract")
    core = {key:plan[key] for key in required - {"plan_id","staged_path"}}
    domain = b"SOVEREIGN_WORKBENCH_STAGE_PLAN_V2" if retry else b"SOVEREIGN_WORKBENCH_STAGE_PLAN_V1"
    expected = hashlib.sha256(domain + _canonical(core)).hexdigest()
    for name in ("source_path", "staging_root", "staged_path"):
        path = Path(plan[name])
        if not path.is_absolute() or ".." in path.parts:
            raise StagingError("Staging paths must be absolute without parent traversal")
    root = Path(plan["staging_root"])
    check_directory(root)
    target = Path(plan["staged_path"])
    if plan["plan_id"] != expected or target != root / expected / Path(plan["source_path"]).name:
        raise StagingError("Staging plan identity or containment mismatch")


def connect(path: Path) -> sqlite3.Connection:
    database = connect_state(path)
    database.executescript(SCHEMA)
    columns = {row[1] for row in database.execute("PRAGMA table_info(staged_operations)")}
    if "rollback_receipt_json" not in columns:
        database.execute("ALTER TABLE staged_operations ADD COLUMN rollback_receipt_json TEXT")
    if "publication_state" not in columns:
        # NULL means legacy/unknown, never proof that publication was not attempted.
        database.execute("ALTER TABLE staged_operations ADD COLUMN publication_state TEXT "
                         "CHECK(publication_state IN ('not_attempted','publication_pending','published'))")
    if "rollback_attempt_id" not in columns or "rollback_phase" not in columns:
        # Serialize first opens of a legacy database and recheck under the lock.
        with database:
            database.execute("BEGIN IMMEDIATE")
            current = {row[1] for row in database.execute("PRAGMA table_info(staged_operations)")}
            if "rollback_attempt_id" not in current:
                database.execute("ALTER TABLE staged_operations ADD COLUMN rollback_attempt_id TEXT")
            if "rollback_phase" not in current:
                database.execute("ALTER TABLE staged_operations ADD COLUMN rollback_phase TEXT "
                                 "CHECK(rollback_phase IN ('awaiting_approval','authorization_pending','removal_pending'))")
    database.executescript("""
    CREATE TABLE IF NOT EXISTS staging_retry_links (
      retry_plan_id TEXT PRIMARY KEY,
      parent_plan_id TEXT NOT NULL UNIQUE,
      parent_snapshot_json TEXT NOT NULL,
      parent_snapshot_sha256 TEXT NOT NULL,
      reason TEXT NOT NULL,
      created_at TEXT NOT NULL,
      authority TEXT NOT NULL CHECK(authority='none')
    );
    CREATE TRIGGER IF NOT EXISTS staging_retry_links_no_update
      BEFORE UPDATE ON staging_retry_links BEGIN SELECT RAISE(ABORT, 'retry links are immutable'); END;
    CREATE TRIGGER IF NOT EXISTS staging_retry_links_no_delete
      BEFORE DELETE ON staging_retry_links BEGIN SELECT RAISE(ABORT, 'retry links are immutable'); END;
    """)
    database.execute("PRAGMA journal_mode=WAL")
    database.execute("PRAGMA synchronous=FULL")
    return database


def _attempt_snapshot(database: sqlite3.Connection, plan_id: str) -> dict:
    cursor = database.execute("SELECT * FROM staged_operations WHERE plan_id=?", (plan_id,))
    row = cursor.fetchone()
    if row is None:
        raise StagingError("Unknown parent staging attempt")
    return dict(zip((column[0] for column in cursor.description), row))


def prepare_retry(database: sqlite3.Connection, parent_plan_id: str, *, reason: str,
                  max_bytes: int = 100 * 1024 * 1024) -> dict:
    """Record a linked proposal, never permission to repeat a prior effect.

    Uncertain and legacy attempts may have a linked proposal recorded for review,
    but remain ineligible for execution. No authorizer or filesystem writer runs.
    """
    if database.in_transaction:
        raise StagingError("Retry preparation requires a committed connection")
    if not isinstance(reason, str) or not reason.strip() or len(reason.encode()) > 1000:
        raise StagingError("Retry requires a bounded nonempty review reason")
    database.execute("BEGIN IMMEDIATE")
    try:
        if database.execute("SELECT 1 FROM staging_retry_links WHERE parent_plan_id=?", (parent_plan_id,)).fetchone():
            raise StagingError("Parent already has a linked retry; inspect that attempt instead")
        parent = _attempt_snapshot(database, parent_plan_id)
        if parent["status"] != "failed":
            raise StagingError("Only an inspected failed attempt may receive a retry proposal")
        parent_plan = json.loads(parent["plan_json"])
        verify_plan(parent_plan)
        if parent_plan["plan_id"] != parent_plan_id:
            raise StagingError("Parent plan identity mismatch")
        snapshot_json = _canonical(parent).decode()
        snapshot_sha = hashlib.sha256(snapshot_json.encode()).hexdigest()
        plan = build_plan(Path(parent_plan["source_path"]), Path(parent_plan["staging_root"]), max_bytes=max_bytes)
        plan.update(contract_version="sovereign.workbench.stage-plan.v2",
                    retry_of_plan_id=parent_plan_id, parent_snapshot_sha256=snapshot_sha,
                    attempt_nonce=secrets.token_hex(32))
        core = {key: value for key, value in plan.items() if key not in {"plan_id", "staged_path"}}
        plan_id = hashlib.sha256(b"SOVEREIGN_WORKBENCH_STAGE_PLAN_V2" + _canonical(core)).hexdigest()
        plan["plan_id"] = plan_id
        plan["staged_path"] = str(Path(plan["staging_root"]) / plan_id / Path(plan["source_path"]).name)
        verify_plan(plan)
        database.execute("INSERT INTO staged_operations(plan_id,plan_json,status) VALUES(?,?,'planned')",
                         (plan_id, _canonical(plan).decode()))
        database.execute("INSERT INTO staging_retry_links VALUES(?,?,?,?,?,?,?)",
                         (plan_id, parent_plan_id, snapshot_json, snapshot_sha, reason.strip(),
                          datetime.now(timezone.utc).isoformat(), "none"))
        database.commit()
        return plan
    except BaseException:
        database.rollback()
        raise


def validate_execution_preconditions(database: sqlite3.Connection, plan: dict) -> None:
    """Preflight before fresh authorization; execute rechecks before claiming.

    Local phase evidence does not prove absence of an arbitrary external effect.
    Legacy or possibly published attempts require a separate repair contract.
    """
    verify_plan(plan)
    existing = database.execute("SELECT plan_json,status,receipt_json,rollback_json,rollback_receipt_json "
                                "FROM staged_operations WHERE plan_id=?", (plan["plan_id"],)).fetchone()
    if existing and existing[0] != _canonical(plan).decode():
        raise StagingError("Plan identity was reused with altered content")
    if existing and (existing[1] != "planned" or any(v is not None for v in existing[2:])):
        raise StagingError("Prior staging attempt requires explicit review; evidence was preserved")
    if plan["contract_version"] != "sovereign.workbench.stage-plan.v2":
        return
    link = database.execute("SELECT parent_plan_id,parent_snapshot_json,parent_snapshot_sha256 "
                            "FROM staging_retry_links WHERE retry_plan_id=?", (plan["plan_id"],)).fetchone()
    if not link or link[0] != plan["retry_of_plan_id"] or link[2] != plan["parent_snapshot_sha256"]:
        raise StagingError("Retry lacks an intact recorded parent link")
    if hashlib.sha256(link[1].encode()).hexdigest() != link[2]:
        raise StagingError("Retry parent provenance hash mismatch")
    parent = _attempt_snapshot(database, link[0])
    # Prior retry links predate these two nullable fields. Only absent/null
    # ownership evidence can be equivalent to a pre-migration snapshot.
    recorded = json.loads(link[1])
    for field in ("rollback_attempt_id", "rollback_phase"):
        if field not in recorded and parent.get(field) is None:
            parent.pop(field, None)
    if _canonical(parent).decode() != link[1]:
        raise StagingError("Parent attempt changed since retry proposal; review required")
    if parent["status"] != "failed" or parent["publication_state"] != "not_attempted" or parent["rollback_json"] is not None:
        raise StagingError("Prior effect is uncertain or published; linked retry is not authorization to repeat it")
    parent_plan = json.loads(parent["plan_json"])
    verify_plan(parent_plan)
    target = Path(parent_plan["staged_path"])
    if target.exists() or target.is_symlink():
        raise StagingError("Prior destination exists; retry requires explicit reconciliation")
    # The effect, source/root and lineage are fixed by the new plan hash, which
    # the existing caller binds into a freshly signed and consumed proposal.
    if (plan["source_path"], plan["staging_root"]) != (parent_plan["source_path"], parent_plan["staging_root"]):
        raise StagingError("Retry changed source/root outside its recorded lineage")


def staging_proposal(plan: dict, *, rollback: bool = False) -> dict:
    verify_plan(plan)
    return {"operation": "rollback_stage_copy" if rollback else "stage_copy",
            "target": plan["staged_path"], "source_path": plan["source_path"],
            "source_sha256": plan["source_sha256"], "staging_root": plan["staging_root"],
            "report_sha256": plan["plan_id"]}


def _require_approval(receipt: dict, proposal: dict) -> None:
    try:
        consume_staging_grant(receipt, proposal)
    except AdapterError as exc:
        raise StagingError(f"Authorization receipt does not bind the requested effect: {exc}") from exc


def execute(database: sqlite3.Connection, plan: dict, receipt: dict,
            *, max_bytes: int = 100 * 1024 * 1024) -> dict:
    plan = dict(plan)
    validate_execution_preconditions(database, plan)
    _require_approval(receipt, staging_proposal(plan))
    encoded = json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    # A prior attempt is retained for inspected recovery, never overwritten by
    # retry.
    receipt_json = json.dumps(receipt, sort_keys=True)
    existing = database.execute(
        "SELECT plan_json,status,receipt_json,rollback_json,rollback_receipt_json "
        "FROM staged_operations WHERE plan_id=?", (plan["plan_id"],)).fetchone()
    if existing and existing[0] != encoded:
        raise StagingError("Plan identity was reused with altered content")
    if existing and (existing[1] != "planned" or any(value is not None for value in existing[2:])):
        raise StagingError("Prior staging attempt requires explicit review; evidence was preserved")
    database.execute("INSERT OR IGNORE INTO staged_operations(plan_id,plan_json,status) VALUES(?,?,?)",
                     (plan["plan_id"], encoded, "planned"))
    claim = database.execute(
        "UPDATE staged_operations SET status='staging',receipt_json=?,publication_state='not_attempted',error=NULL "
        "WHERE plan_id=? AND status='planned' AND receipt_json IS NULL "
        "AND rollback_json IS NULL AND rollback_receipt_json IS NULL",
        (receipt_json, plan["plan_id"]))
    if claim.rowcount != 1:
        database.rollback()
        raise StagingError("Staging attempt claim failed; publication was not attempted")
    database.commit()
    rollback_json = None
    source, target = Path(plan["source_path"]), Path(plan["staged_path"])
    try:
        data, _ = read_regular(source, max_bytes)
        actual_hash, actual_size = hashlib.sha256(data).hexdigest(), len(data)
        if actual_hash != plan["source_sha256"] or actual_size != plan["source_size"]:
            raise StagingError("Source changed after staging plan creation")
        staged_hash = actual_hash
        rollback = {"contract_version":"sovereign.workbench.rollback-manifest.v1",
                    "operation":"rollback_stage_copy", "plan_id":plan["plan_id"],
                    "staged_path":str(target), "staged_sha256":staged_hash,
                    "source_path":str(source), "source_sha256":actual_hash, "authority":"none"}
        # Durable rollback intent precedes publication. Intent alone is not a
        # completed effect, and never authorizes recovery to publish a partial.
        rollback_json = json.dumps(rollback, sort_keys=True)
        intent = database.execute(
            "UPDATE staged_operations SET rollback_json=?,publication_state='publication_pending' WHERE plan_id=? AND status='staging' "
            "AND receipt_json=? AND rollback_json IS NULL",
            (rollback_json, plan["plan_id"], receipt_json))
        if intent.rowcount != 1:
            database.rollback()
            raise StagingError("Durable rollback intent transition failed; publication was not attempted")
        # Do not publish unless this commit returns successfully. A database
        # exception leaves the destination unpublished for inspected recovery.
        database.commit()
        publish(target, data, stage=True)
        if _hash_file(target, max_bytes) != (actual_hash, actual_size):
            raise StagingError("Staged copy verification failed")
        completion = database.execute(
            "UPDATE staged_operations SET status='staged',publication_state='published' WHERE plan_id=? AND status='staging' "
            "AND receipt_json=? AND rollback_json=?",
            (plan["plan_id"], receipt_json, rollback_json))
        if completion.rowcount != 1:
            database.rollback()
            raise StagingError("Staging state changed after publication; explicit review required")
        database.commit()
        return rollback
    except (OSError, StagingError) as exc:
        # Preserve intent and avoid clobbering an independently changed attempt.
        database.execute(
            "UPDATE staged_operations SET status='failed',error=? WHERE plan_id=? "
            "AND status='staging' AND receipt_json=? AND rollback_json IS ?",
            (str(exc)[:1000], plan["plan_id"], receipt_json, rollback_json))
        database.commit()
        raise StagingError(str(exc)) from exc



def recover(database: sqlite3.Connection) -> int:
    """Observe quiesced attempts; stored receipt shape is not signature verification.

    Callers must preserve verified receipt/ledger provenance. This function does
    not consume a grant or authorize publication, deletion, or retry.
    """
    # Active and interrupted rollback claims (including legacy rows) cannot
    # be distinguished here. Never take over, release or infer deletion.
    rows = database.execute("SELECT plan_id,plan_json,status,receipt_json,rollback_json "
                            "FROM staged_operations WHERE status='staging'").fetchall()
    for plan_id, plan_json, interrupted_status, receipt_json, rollback_json in rows:
        status, error = "failed", "interrupted operation requires explicit review and reauthorization"
        try:
            plan = json.loads(plan_json)
            verify_plan(plan)
            if plan_id != plan["plan_id"]:
                raise StagingError("Stored plan identity mismatch")
            target, source = Path(plan["staged_path"]), Path(plan["source_path"])
            expected = {"contract_version":"sovereign.workbench.rollback-manifest.v1",
                        "operation":"rollback_stage_copy", "plan_id":plan_id,
                        "staged_path":str(target), "staged_sha256":plan["source_sha256"],
                        "source_path":str(source), "source_sha256":plan["source_sha256"], "authority":"none"}
            if not rollback_json or json.loads(rollback_json) != expected:
                raise StagingError("Missing or inconsistent durable rollback intent")
            receipt = json.loads(receipt_json) if receipt_json else {}
            if (not isinstance(receipt, dict) or receipt.get("operation") != "stage_copy" or receipt.get("target") != str(target)
                    or not receipt.get("proposal_sha256")):
                raise StagingError("Missing original bound authorization evidence")
            if source.is_symlink() or not source.is_file():
                raise StagingError("Source is not a regular file")
            wanted = (plan["source_sha256"], int(plan["source_size"]))
            if _hash_file(source, wanted[1]) != wanted:
                raise StagingError("Source changed since original staging")
            if interrupted_status == "staging" and target.is_file() and not target.is_symlink():
                if _hash_file(target, wanted[1]) == wanted:
                    status, error = "staged", None
        except (OSError, ValueError, TypeError, KeyError, StagingError) as exc:
            error = f"interrupted operation requires explicit review and reauthorization: {exc}"
        database.execute("UPDATE staged_operations SET status=?,error=? WHERE plan_id=? AND status=?",
                         (status,error,plan_id,interrupted_status))
    database.commit()
    return len(rows)



def _rollback_write(database, sql, parameters):
    """A lost commit acknowledgement never authorizes the next step."""
    try:
        if database.execute(sql, parameters).rowcount != 1:
            raise StagingError("Rollback claim unavailable or changed; operation stopped")
        database.commit()
    except BaseException:
        database.rollback()
        raise


def _rollback_copy(plan, manifest):
    verify_plan(plan)
    target = Path(plan["staged_path"])
    expected = {"contract_version": "sovereign.workbench.rollback-manifest.v1",
                "operation": "rollback_stage_copy", "plan_id": plan["plan_id"],
                "staged_path": str(target), "staged_sha256": plan["source_sha256"],
                "source_path": plan["source_path"], "source_sha256": plan["source_sha256"],
                "authority": "none"}
    if manifest != expected:
        raise StagingError("Rollback manifest mismatch")
    check_copy(target)
    size = int(plan["source_size"])
    data, identity = read_regular(target, size)
    wanted = (plan["source_sha256"], size)
    if ((hashlib.sha256(data).hexdigest(), len(data)) != wanted
            or _hash_file(Path(plan["source_path"]), size) != wanted):
        raise StagingError("Rollback identity verification failed")
    return identity


def rollback(database: sqlite3.Connection, plan_id: str, authorize: Callable[[dict], dict]) -> dict:
    """Claim before requesting a fresh grant. Never resume an interrupted attempt."""
    if database.in_transaction or not callable(authorize):
        raise StagingError("Rollback requires a committed connection and an authorizer")
    try:
        return _rollback_owned(database, plan_id, authorize)
    except sqlite3.Error as exc:
        raise StagingError("Rollback database error; inspect durable state before proceeding") from exc


def _rollback_owned(database, plan_id, authorize):
    attempt = secrets.token_hex(32)
    _rollback_write(database,
        "UPDATE staged_operations SET status='rollback_running',rollback_attempt_id=?,"
        "rollback_phase='awaiting_approval' WHERE plan_id=? AND status='staged' "
        "AND rollback_json IS NOT NULL AND rollback_receipt_json IS NULL "
        "AND rollback_attempt_id IS NULL AND rollback_phase IS NULL", (attempt, plan_id))
    plan_json, manifest_json = database.execute(
        "SELECT plan_json,rollback_json FROM staged_operations WHERE plan_id=?", (plan_id,)
    ).fetchone()
    owner = (plan_id, attempt, plan_json, manifest_json)
    guard = (" WHERE plan_id=? AND status='rollback_running' AND rollback_attempt_id=? "
             "AND plan_json=? AND rollback_json=? AND rollback_phase=? AND rollback_receipt_json IS ?")

    def transition(update, params, phase, receipt=None):
        _rollback_write(database, "UPDATE staged_operations SET " + update + guard,
                        (*params, *owner, phase, receipt))

    # No transaction spans the callback. Even a denial may only release a
    # still-valid staged copy. Invalid evidence stays unavailable for rollback.
    try:
        plan, manifest = json.loads(plan_json), json.loads(manifest_json)
        proposal = staging_proposal(plan, rollback=True)
        if plan["plan_id"] != plan_id:
            raise StagingError("Rollback plan identity mismatch")
        check_copy(Path(plan["staged_path"]))
        refusal = None
        try:
            receipt_json = json.dumps(authorize(dict(proposal)), sort_keys=True)
            receipt = json.loads(receipt_json)
            verify_staging_grant(receipt, proposal)
        except (AdapterError, OSError, ValueError, TypeError) as exc:
            refusal = exc
        identity = _rollback_copy(plan, manifest)
    except (StagingError, OSError, TypeError, KeyError, ValueError) as exc:
        transition("status='failed',error=?,rollback_phase=NULL", (str(exc)[:1000],), "awaiting_approval")
        raise StagingError(str(exc)) from exc

    if refusal is not None:
        transition("status='staged',rollback_attempt_id=NULL,rollback_phase=NULL",
                   (), "awaiting_approval")
        raise StagingError(f"Authorization receipt does not bind the requested effect: {refusal}") from refusal

    # Separate commits, in this order. Any error from this point leaves the
    # durable phase alone. Neither a missing target nor an expired grant is
    # evidence that recovery may repeat the operation.
    transition("rollback_phase='authorization_pending',rollback_receipt_json=?",
               (receipt_json,), "awaiting_approval")
    _require_approval(receipt, proposal)
    transition("rollback_phase='removal_pending'", (), "authorization_pending", receipt_json)
    try:
        remove_verified(Path(plan["staged_path"]), identity)
    except OSError as exc:
        raise StagingError("Rollback removal outcome uncertain; explicit review required") from exc
    result = dict(manifest, status="rolled_back")
    transition("status='rolled_back',rollback_json=?,rollback_phase=NULL,error=NULL",
               (json.dumps(result, sort_keys=True),), "removal_pending", receipt_json)
    return result


def status_counts(database: sqlite3.Connection) -> dict[str, int]:
    values = {key:0 for key in ("planned","staging","staged","rollback_running","rolled_back","failed")}
    for status, count in database.execute("SELECT status,COUNT(*) FROM staged_operations GROUP BY status"):
        values[status] = count
    return values
