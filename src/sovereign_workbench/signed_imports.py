"""Bind imported review decisions and dataset allocations to an enrolled reviewer's signature.

A reviewer signs the exact file they return, together with the frozen subject it is about:

* review decisions: every source in the batches the file names, with its file name and hash;
* dataset allocations: the exact review decision each allocated source rests on.

The signer needs only the files, never this database. Enrolment is a local operator command,
so whoever supplies a file cannot also make its signer trusted. Once a database has enrolled a
reviewer, unsigned imports are refused for good, even if every key is later revoked.

The signing time is part of what is signed, so an older file cannot replace a newer decision.
That relies on the clocks of the reviewer and this computer.

A signature shows which key approved a file. It does not cover the advisory columns of a review
CSV, such as proposals, against changes made before the reviewer received it. It does not show that the review was careful, or
that the key's owner kept it private.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .bounded_import import read_import, scan_json

CONTRACT = "sovereign.workbench.signed-import.v1"
REVIEW, ALLOCATION = "review-decisions", "dataset-allocations"
ENVELOPE_BYTES = 16 * 1024
FIELDS = ("contract_version", "purpose", "reviewer", "public_key", "file_sha256",
          "subject_sha256", "signed_at", "signature")
CLOCK_ALLOWANCE = timedelta(minutes=5)

SCHEMA = """
CREATE TABLE IF NOT EXISTS archive_enrolled_reviewers (
  public_key TEXT PRIMARY KEY,
  reviewer TEXT NOT NULL,
  enrolled_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_reviewer_revocations (
  public_key TEXT PRIMARY KEY REFERENCES archive_enrolled_reviewers(public_key),
  reason TEXT NOT NULL,
  revoked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_signed_imports (
  envelope_sha256 TEXT PRIMARY KEY,
  purpose TEXT NOT NULL CHECK(purpose IN ('review-decisions','dataset-allocations')),
  public_key TEXT NOT NULL REFERENCES archive_enrolled_reviewers(public_key),
  file_sha256 TEXT NOT NULL,
  subject_sha256 TEXT NOT NULL,
  signed_at TEXT NOT NULL,
  signature TEXT NOT NULL,
  imported_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_signed_decisions (
  decision_id TEXT NOT NULL REFERENCES archive_review_decisions(decision_id),
  envelope_sha256 TEXT NOT NULL REFERENCES archive_signed_imports(envelope_sha256),
  PRIMARY KEY(decision_id, envelope_sha256)
);
CREATE TABLE IF NOT EXISTS archive_signed_allocations (
  allocation_id TEXT NOT NULL REFERENCES archive_dataset_allocations(allocation_id),
  decision_id TEXT NOT NULL REFERENCES archive_review_decisions(decision_id),
  envelope_sha256 TEXT NOT NULL REFERENCES archive_signed_imports(envelope_sha256),
  PRIMARY KEY(allocation_id, decision_id, envelope_sha256)
);
""" + "".join(
    f"CREATE TRIGGER IF NOT EXISTS {table}_no_{action.lower()} BEFORE {action} ON {table} "
    f"BEGIN SELECT RAISE(ABORT, 'signed import records are immutable'); END;\n"
    for table in ("archive_enrolled_reviewers", "archive_reviewer_revocations", "archive_signed_imports",
                  "archive_signed_decisions", "archive_signed_allocations")
    for action in ("UPDATE", "DELETE"))


@dataclass(frozen=True)
class SignedFile:
    """An envelope and the digest of the bytes that were actually parsed. Not yet verified."""
    envelope: dict[str, str]
    file_sha256: str


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _digest(domain: str, value: object) -> str:
    return hashlib.sha256(f"{domain}\0".encode() + _canonical(value)).hexdigest()


def _message(envelope: dict[str, str]) -> bytes:
    return b"SOVEREIGN_WORKBENCH_SIGNED_IMPORT_V1\0" + _canonical(
        {key: envelope[key] for key in FIELDS if key != "signature"})


def _public_key(text: str) -> Ed25519PublicKey:
    try:
        raw = bytes.fromhex(text)
        if len(raw) != 32 or raw.hex() != text:
            raise ValueError
        return Ed25519PublicKey.from_public_bytes(raw)
    except ValueError:
        raise ValueError("A reviewer public key must be 64 lowercase hexadecimal characters") from None


def batches_subject(members: set[tuple[str, str, str, str]]) -> str:
    """Digest (batch_id, source_id, source_path, source_sha256) for every source in the named batches."""
    return _digest("SOVEREIGN_WORKBENCH_FROZEN_BATCHES_V1", sorted(members))


def decisions_subject(decisions: dict[str, str]) -> str:
    """Digest the decision_id that each allocated source_id rests on."""
    return _digest("SOVEREIGN_WORKBENCH_ALLOCATED_DECISIONS_V1", sorted(decisions.items()))


# ---- the reviewer's side: needs the files and a private key, not the database

def create_key(path: Path, passphrase: str) -> str:
    """Write a new passphrase-protected private key and return the public key to enrol."""
    if len(passphrase) < 12:
        raise ValueError("Use a passphrase of at least 12 characters")
    key = Ed25519PrivateKey.generate()
    data = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.BestAvailableEncryption(passphrase.encode("utf-8")))
    with open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
        stream.write(data)
    return key.public_key().public_bytes_raw().hex()


def load_key(path: Path, passphrase: str) -> Ed25519PrivateKey:
    data = read_import(path, ENVELOPE_BYTES, "Reviewer private key")
    try:
        key = serialization.load_pem_private_key(data, passphrase.encode("utf-8"))
    except (TypeError, ValueError):
        raise ValueError("The private key could not be opened with that passphrase") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("The private key is not an Ed25519 key")
    return key


def sign(key: Ed25519PrivateKey, *, purpose: str, reviewer: str, data: bytes, subject: str) -> dict[str, str]:
    envelope = {"contract_version": CONTRACT, "purpose": purpose, "reviewer": reviewer.strip(),
                "public_key": key.public_key().public_bytes_raw().hex(),
                "file_sha256": hashlib.sha256(data).hexdigest(), "subject_sha256": subject,
                "signed_at": _now()}
    return {**envelope, "signature": key.sign(_message(envelope)).hex()}


# ---- the operator's side

def enrol(database: sqlite3.Connection, reviewer: str, public_key: str) -> None:
    """Trust one key for one reviewer. From now on this database refuses unsigned imports."""
    _public_key(public_key)
    if not reviewer.strip():
        raise ValueError("A reviewer name is required")
    try:
        with database:
            database.execute("INSERT INTO archive_enrolled_reviewers VALUES(?,?,?)",
                             (public_key, reviewer.strip(), _now()))
    except sqlite3.IntegrityError as error:
        raise ValueError("This key is already enrolled") from error


def revoke(database: sqlite3.Connection, public_key: str, reason: str) -> None:
    """Stop trusting a key, including for what it already signed."""
    if not reason.strip():
        raise ValueError("A revocation reason is required")
    try:
        with database:
            database.execute("INSERT INTO archive_reviewer_revocations VALUES(?,?,?)",
                             (public_key, reason.strip(), _now()))
    except sqlite3.IntegrityError as error:
        raise ValueError("This key is not enrolled, or is already revoked") from error


def signatures_required(database: sqlite3.Connection) -> bool:
    return database.execute("SELECT 1 FROM archive_enrolled_reviewers LIMIT 1").fetchone() is not None


def read_envelope(path: Path, data: bytes) -> SignedFile:
    """Read an envelope for ``data``, the bytes of the signed file. Nothing is trusted yet."""
    raw = read_import(path, ENVELOPE_BYTES, "Import signature")
    try:
        scan_json(raw, max_depth=1, max_values=16, max_string=4096)
        pairs = json.loads(raw.decode("utf-8"), object_pairs_hook=list)
        value = dict(pairs)
        if (len(pairs) != len(FIELDS) or set(value) != set(FIELDS)
                or not all(isinstance(item, str) for item in value.values())):
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("The import signature file does not match its contract") from None
    return SignedFile(value, hashlib.sha256(data).hexdigest())


def verify(database: sqlite3.Connection, signed: SignedFile | None, *, purpose: str, reviewers: set[str],
           subject: str) -> str | None:
    """Check an import inside its own transaction and record its envelope.

    Returns the envelope's digest, or None where no reviewer has ever been enrolled.
    """
    if signed is None:
        if signatures_required(database):
            raise ValueError("This database accepts only signed imports. Supply the reviewer's signature file")
        return None
    envelope = signed.envelope
    if envelope["contract_version"] != CONTRACT or envelope["purpose"] != purpose:
        raise ValueError("The signature is for a different kind of import")
    enrolled = database.execute(
        "SELECT e.reviewer,r.public_key FROM archive_enrolled_reviewers e "
        "LEFT JOIN archive_reviewer_revocations r ON r.public_key=e.public_key WHERE e.public_key=?",
        (envelope["public_key"],)).fetchone()
    if enrolled is None or enrolled[0] != envelope["reviewer"]:
        raise ValueError("The signing key is not enrolled for the named reviewer")
    if enrolled[1] is not None:
        raise ValueError("The signing key has been revoked")
    try:
        _public_key(envelope["public_key"]).verify(bytes.fromhex(envelope["signature"]), _message(envelope))
    except (InvalidSignature, ValueError):
        raise ValueError("The import signature is not valid") from None
    if envelope["file_sha256"] != signed.file_sha256:
        raise ValueError("The signature is for a different file")
    if reviewers != {envelope["reviewer"]}:
        raise ValueError("Every row must name the reviewer who signed the file")
    if envelope["subject_sha256"] != subject:
        raise ValueError("The signed batch or decisions do not match this database")
    try:
        signed_at = datetime.fromisoformat(envelope["signed_at"])
        possible = signed_at.utcoffset() == timedelta(0) and signed_at <= datetime.now(timezone.utc) + CLOCK_ALLOWANCE
    except ValueError:
        possible = False
    if not possible:
        raise ValueError("The signing time is not valid, or is in the future")
    identity = _digest(CONTRACT, envelope)
    database.execute("INSERT OR IGNORE INTO archive_signed_imports VALUES(?,?,?,?,?,?,?,?)",
                     (identity, purpose, envelope["public_key"], envelope["file_sha256"],
                      envelope["subject_sha256"], envelope["signed_at"], envelope["signature"], _now()))
    return identity


def check_order(database: sqlite3.Connection, signed: SignedFile, decision_id: str, decided_at: str,
                latest: tuple[str, str] | None) -> None:
    """Refuse a decision that is older than the source's latest one, given as (decision_id, decided_at)."""
    if latest is None or latest[0] == decision_id:
        return
    if database.execute("SELECT 1 FROM archive_review_decisions WHERE decision_id=?", (decision_id,)).fetchone():
        raise ValueError("this exact decision has already been replaced by a later one; to return to it, "
                         "change the review note and sign again")
    times = [row[0] for row in database.execute(
        "SELECT i.signed_at FROM archive_signed_decisions s JOIN archive_signed_imports i "
        "ON i.envelope_sha256=s.envelope_sha256 WHERE s.decision_id=?", (latest[0],))] or [latest[1]]
    if datetime.fromisoformat(signed.envelope["signed_at"]) <= max(map(datetime.fromisoformat, times)):
        raise ValueError("this file was signed before the source's latest decision was made")
    # The latest decision is the one with the latest import time. Accepting an earlier one would
    # report success and change nothing.
    if (decided_at, decision_id) <= (latest[1], latest[0]):
        raise ValueError("this computer's clock is behind the time of the source's latest decision, so the "
                         "new decision would not take effect; check the clock, or import again after that time")


_TRUSTED = ("JOIN archive_signed_imports i ON i.envelope_sha256=s.envelope_sha256 "
            "WHERE NOT EXISTS (SELECT 1 FROM archive_reviewer_revocations r WHERE r.public_key=i.public_key)")


def signed_decisions(database: sqlite3.Connection) -> set[str]:
    """Decisions signed by a key that is still trusted."""
    return {row[0] for row in database.execute(
        f"SELECT DISTINCT s.decision_id FROM archive_signed_decisions s {_TRUSTED}")}


def signed_allocations(database: sqlite3.Connection) -> set[tuple[str, str]]:
    """(source_id, decision_id) pairs whose allocation was signed by a key that is still trusted."""
    return set(database.execute(
        "SELECT DISTINCT a.source_id,s.decision_id FROM archive_signed_allocations s "
        "JOIN archive_dataset_allocations a ON a.allocation_id=s.allocation_id " + _TRUSTED))
