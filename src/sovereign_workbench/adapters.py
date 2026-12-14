from __future__ import annotations

from .private_paths import connect_state

import json
import hashlib
import os
import re
import shlex
import subprocess
import sqlite3
import secrets
from datetime import datetime, timezone
from importlib.resources import files
from pathlib import Path
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


class AdapterError(RuntimeError):
    pass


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
    source, candidate = source.resolve(strict=True), candidate.resolve(strict=True)

    def digest(path: Path) -> str:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    expected_source, expected_candidate = digest(source), digest(candidate)
    command = [
        os.environ.get("SKW_PYTHON", "python"), "-m", "tooling.normalization.cli",
        "--source", str(source), "--candidate", str(candidate),
        "--format", "bki.validation.v1",
    ]
    completed = subprocess.run(command, cwd=bki_root.resolve(), capture_output=True, timeout=30, check=False)
    if completed.returncode not in (0, 2):
        raise AdapterError(f"BKI failed closed with exit {completed.returncode}")
    try:
        result = json.loads(completed.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AdapterError("BKI returned malformed output") from exc
    try:
        validator.validate(result)
    except ValidationError as exc:
        raise AdapterError("BKI result failed schema validation") from exc
    if (result["source_sha256"] != expected_source
            or result["candidate_sha256"] != expected_candidate):
        raise AdapterError("BKI result does not match source and candidate hashes")
    if digest(source) != expected_source or digest(candidate) != expected_candidate:
        raise AdapterError("BKI inputs changed during validation")
    return result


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
