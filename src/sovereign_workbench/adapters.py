from __future__ import annotations

from .bounded_worker import MIB, Limits, WorkerLimitExceeded, run_bounded
from .guarded_io import private_copy, read_regular_within
from .private_paths import connect_state

import json
import hashlib
import os
import re
import shlex
import subprocess
import sqlite3
import secrets
import time
from datetime import datetime, timezone
from importlib.resources import files
from pathlib import Path
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


class AdapterError(RuntimeError):
    pass


BKI_TOTAL_SECONDS = 60.0  # reading, validation and the final re-read together
BKI_CHILD_SECONDS = 30.0
BKI_MEMORY_BYTES = 1024 * MIB
BKI_MAX_INPUT_BYTES = 4 * MIB
BKI_MAX_OUTPUT_BYTES = 32 * MIB  # the only large field is the diff of the two inputs
BKI_MAX_JSON_ITEMS = 100_000
BKI_MAX_LOG_ITEMS = 50_000
BKI_MAX_LOG_CHARS = 8_192
_JSON_STRING = re.compile(rb'"(?:[^"\\]|\\.)*+"', re.DOTALL)


def _receipt_payload(receipt: dict) -> bytes:
    if receipt.get("contract_version") == "sovereign.authorization.receipt.v4":
        decision = receipt.get("authorized")
        if type(decision) is not bool:
            raise AdapterError("A boolean authorization decision is required")
        value = bytearray(b"SOVEREIGN_AUTHORIZATION_RECEIPT_V4")
        value.append(int(decision))
    else:
        value = bytearray(b"SOVEREIGN_AUTHORIZATION_RECEIPT_V3")
    for name in ("grant_id", "proposal_sha256", "operation", "target", "policy_id",
                 "requester_identity", "capability_request_id", "authorization_nonce",
                 "issued_at", "expires_at"):
        field = str(receipt.get(name, "")).encode()
        value.extend(len(field).to_bytes(8, "big"))
        value.extend(field)
    return bytes(value)


def validate_with_bki(source: Path, candidate: Path, bki_root: Path) -> dict:
    try:
        from jsonschema import Draft202012Validator, FormatChecker, ValidationError
    except ImportError as exc:
        raise AdapterError("BKI validation requires the Workbench 'bki' extra") from exc
    schema = json.loads(
        files("sovereign_workbench").joinpath("schemas/bki-validation-result-v1.schema.json")
        .read_text(encoding="utf-8")
    )
    checker = FormatChecker()

    @checker.checks("date-time", raises=ValueError)
    def date_time(value: object) -> bool:
        # jsonschema's optional RFC 3339 dependency is not required by BKI.
        # Enforce this schema's sole format using the standard library.
        if not isinstance(value, str):
            return True
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})", value):
            return False
        return datetime.fromisoformat(value.upper().replace("Z", "+00:00")).tzinfo is not None

    validator = Draft202012Validator(schema, format_checker=checker)
    deadline = time.monotonic() + BKI_TOTAL_SECONDS

    def left() -> float:
        return deadline - time.monotonic()

    def read(path: Path) -> bytes:
        # A link as the final part is refused; the folder may be reached through one.
        path = path.absolute()
        return read_regular_within(path.parent.resolve(strict=True) / path.name, BKI_MAX_INPUT_BYTES, left())

    try:
        source_bytes, candidate_bytes = read(source), read(candidate)
        # BKI reads private copies, so the hashes below describe exactly what it was given.
        with (private_copy(source_bytes, source.name) as source_copy,
              private_copy(candidate_bytes, candidate.name) as candidate_copy):
            completed = run_bounded(
                [os.environ.get("SKW_PYTHON", "python"), "-m", "tooling.normalization.cli",
                 "--source", str(source_copy), "--candidate", str(candidate_copy),
                 "--format", "bki.validation.v1"],
                Limits(seconds=min(left(), BKI_CHILD_SECONDS), memory_bytes=BKI_MEMORY_BYTES,
                       stdout_bytes=BKI_MAX_OUTPUT_BYTES), cwd=bki_root.resolve())
        if completed.returncode not in (0, 2):
            raise AdapterError(f"BKI failed closed with exit {completed.returncode}")
        result = _bounded_json(completed.stdout)
        try:
            validator.validate(result)
        except ValidationError as exc:
            raise AdapterError("BKI result failed schema validation") from exc
        _check_bki_sizes(result)
        if (result["source_sha256"] != hashlib.sha256(source_bytes).hexdigest()
                or result["candidate_sha256"] != hashlib.sha256(candidate_bytes).hexdigest()):
            raise AdapterError("BKI result does not match source and candidate hashes")
        # Separate from integrity: is the result still about the files as they are now?
        if read(source) != source_bytes or read(candidate) != candidate_bytes:
            raise AdapterError("BKI inputs changed during validation")
    except WorkerLimitExceeded as exc:
        raise AdapterError(f"BKI validation stopped at its {exc.limit} limit") from exc
    return result


def _bounded_json(payload: bytes) -> object:
    """Count structure outside strings before building any objects."""
    structure = _JSON_STRING.sub(b"", payload)
    if sum(structure.count(mark) for mark in (b"[", b"{", b",")) > BKI_MAX_JSON_ITEMS:
        raise AdapterError("BKI output has too many items")
    try:
        return json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise AdapterError("BKI returned malformed output") from exc


def _check_bki_sizes(result: dict) -> None:
    """Maxima kept beside the packaged schema, which is BKI's published contract unchanged."""
    log = result["classification_log"]
    if (len(log) > BKI_MAX_LOG_ITEMS or any(len(item) > BKI_MAX_LOG_CHARS for item in log)
            or any(len(value) > 1024 for name, value in result.items()
                   if name != "diff" and isinstance(value, str))):
        raise AdapterError("BKI result exceeds its size limits")


def request_sovereign_authorization(proposal: dict) -> dict:
    raw_command = os.environ.get("SKW_SOVEREIGN_AUTHORIZER")
    if not raw_command:
        raise AdapterError("No Sovereign authorizer configured; effect remains proposed")
    requester_identity = os.environ.get("SKW_REQUESTER_ID")
    if not requester_identity:
        raise AdapterError("SKW_REQUESTER_ID is required for capability-bound authorization")
    bounded_proposal = dict(proposal)
    bounded_proposal.setdefault("requester_identity", requester_identity)
    bounded_proposal.setdefault("authorization_nonce", secrets.token_hex(32))
    if bounded_proposal["requester_identity"] != requester_identity:
        raise AdapterError("Proposal requester identity does not match configured identity")
    proposal_bytes = json.dumps(
        bounded_proposal, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")

    completed = subprocess.run(
        shlex.split(raw_command), input=proposal_bytes,
        capture_output=True, timeout=30, check=False,
    )
    if completed.returncode != 0:
        raise AdapterError("Sovereign authorizer denied or failed closed")
    try:
        receipt = json.loads(completed.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AdapterError("Sovereign authorizer returned malformed output") from exc
    _verify_grant(receipt, bounded_proposal)
    # Staging consumes its grant at the effect boundary, including direct callers.
    if bounded_proposal["operation"] not in STAGING_OPERATIONS:
        _consume(receipt)
    return receipt


STAGING_OPERATIONS = {"stage_copy", "rollback_stage_copy"}


def verify_staging_grant(receipt: dict, proposal: dict) -> None:
    if not isinstance(receipt, dict) or proposal.get("operation") not in STAGING_OPERATIONS:
        raise AdapterError("Invalid staging decision")
    bounded = dict(proposal, requester_identity=os.environ.get("SKW_REQUESTER_ID"),
                   authorization_nonce=receipt.get("authorization_nonce"))
    _verify_grant(receipt, bounded)


def consume_staging_grant(receipt: dict, proposal: dict) -> None:
    verify_staging_grant(receipt, proposal)
    _consume(receipt)


def _verify_grant(receipt: dict, bounded_proposal: dict) -> None:
    requester_identity = os.environ.get("SKW_REQUESTER_ID")
    staging = bounded_proposal["operation"] in STAGING_OPERATIONS
    version = "sovereign.authorization.receipt.v4" if staging else "sovereign.authorization.receipt.v3"
    encoded = json.dumps(bounded_proposal, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    proposal_digest = hashlib.sha256(encoded).hexdigest()
    if (
        not isinstance(receipt, dict)
        or not requester_identity
        or not isinstance(receipt.get("authorization_nonce"), str)
        or not receipt["authorization_nonce"]
        or receipt.get("contract_version") != version
        or receipt.get("authorized") is not True
        or not isinstance(receipt.get("grant_id"), str)
        or not receipt["grant_id"]
        or receipt.get("proposal_sha256") != proposal_digest
        or receipt.get("operation") != bounded_proposal.get("operation")
        or receipt.get("target") != bounded_proposal.get("target")
        or receipt.get("requester_identity") != requester_identity
        or receipt.get("authorization_nonce") != bounded_proposal.get("authorization_nonce")
        or len(str(receipt.get("capability_request_id", ""))) != 64
    ):
        raise AdapterError("Sovereign authorizer did not return a bounded grant")
    trusted_key = os.environ.get("SKW_SOVEREIGN_VERIFYING_KEY")
    if not trusted_key:
        raise AdapterError("SKW_SOVEREIGN_VERIFYING_KEY is required for independent receipt verification")
    if receipt.get("verifying_key") != trusted_key:
        raise AdapterError("Receipt was not signed by the configured Sovereign policy key")
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(trusted_key)).verify(
            bytes.fromhex(str(receipt.get("signature", ""))), _receipt_payload(receipt)
        )
    except (ValueError, InvalidSignature) as exc:
        raise AdapterError("Sovereign receipt signature is invalid") from exc
    try:
        issued_at = datetime.fromisoformat(str(receipt["issued_at"]).replace("Z", "+00:00"))
        expires_at = datetime.fromisoformat(str(receipt["expires_at"]).replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        if issued_at.tzinfo is None or expires_at.tzinfo is None or not (issued_at <= now < expires_at):
            raise ValueError("outside lifetime")
        if (expires_at - issued_at).total_seconds() > 900:
            raise ValueError("lifetime too broad")
    except (KeyError, TypeError, ValueError) as exc:
        raise AdapterError("Sovereign receipt is expired or has an invalid lifetime") from exc


def _consume(receipt: dict) -> None:
    ledger_path = os.environ.get("SKW_GRANT_LEDGER")
    if not ledger_path:
        raise AdapterError("SKW_GRANT_LEDGER is required for atomic one-time grant consumption")
    with connect_state(ledger_path) as ledger:
        ledger.execute("CREATE TABLE IF NOT EXISTS consumed_grants(grant_id TEXT PRIMARY KEY, authorization_nonce TEXT UNIQUE, receipt_json TEXT NOT NULL DEFAULT '{}', consumed_at TEXT DEFAULT CURRENT_TIMESTAMP)")
        columns = {row[1] for row in ledger.execute("PRAGMA table_info(consumed_grants)")}
        if "authorization_nonce" not in columns:
            ledger.execute("ALTER TABLE consumed_grants ADD COLUMN authorization_nonce TEXT")
            ledger.execute("CREATE UNIQUE INDEX IF NOT EXISTS consumed_grants_nonce_idx ON consumed_grants(authorization_nonce)")
        if "receipt_json" not in columns:
            ledger.execute("ALTER TABLE consumed_grants ADD COLUMN receipt_json TEXT NOT NULL DEFAULT '{}'")
        try:
            ledger.execute("INSERT INTO consumed_grants(grant_id,authorization_nonce,receipt_json) VALUES(?,?,?)",
                (receipt["grant_id"], receipt["authorization_nonce"],
                 json.dumps(receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":"))))
            ledger.commit()
        except sqlite3.IntegrityError as exc:
            raise AdapterError("Sovereign grant or authorization nonce was already consumed") from exc
