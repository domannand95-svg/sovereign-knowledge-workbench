from __future__ import annotations

from .private_paths import connect_state

import hashlib
import io
import json
import re
import sqlite3
import csv
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from .analysis import NOT_STORED_SUMMARY, stored_summary
from .bounded_import import MIB, RecordLines, RecordTooLarge, read_import, scan_json
from .model import FileRecord
from . import signed_imports
from .signed_imports import SignedFile


SCHEMA = """
CREATE TABLE IF NOT EXISTS archive_intake_roots (
  root_id TEXT PRIMARY KEY,
  canonical_root TEXT NOT NULL UNIQUE,
  root_mode TEXT NOT NULL CHECK(root_mode IN ('DEFAULT','EXPLICIT')),
  purpose TEXT NOT NULL,
  allowed_suffixes TEXT NOT NULL,
  admission_sha256 TEXT NOT NULL UNIQUE,
  admitted_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS archive_intake_single_default_idx
  ON archive_intake_roots(root_mode) WHERE root_mode='DEFAULT';
CREATE TABLE IF NOT EXISTS review_sources (
  source_id TEXT PRIMARY KEY,
  root TEXT NOT NULL,
  relative_path TEXT NOT NULL,
  source_sha256 TEXT NOT NULL,
  size_bytes INTEGER NOT NULL,
  modified_ns INTEGER NOT NULL,
  extraction_status TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('pending','batched','reviewed','quarantined')),
  admitted_at TEXT NOT NULL,
  UNIQUE(root, relative_path, source_sha256)
);
CREATE INDEX IF NOT EXISTS review_sources_state_idx
  ON review_sources(state, root, relative_path, source_id);
-- Files seen during an import but not admitted (never batched, never reviewed).
CREATE TABLE IF NOT EXISTS archive_import_exclusions (
  exclusion_id TEXT PRIMARY KEY,
  root TEXT NOT NULL,
  relative_path TEXT NOT NULL,
  size_bytes INTEGER NOT NULL,
  modified_ns INTEGER NOT NULL,
  reason TEXT NOT NULL CHECK(reason IN ('OVER_SIZE_LIMIT')),
  limit_bytes INTEGER NOT NULL,
  observed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_batches (
  batch_id TEXT PRIMARY KEY,
  sequence INTEGER NOT NULL UNIQUE,
  item_count INTEGER NOT NULL,
  manifest_sha256 TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_batch_items (
  batch_id TEXT NOT NULL REFERENCES review_batches(batch_id),
  ordinal INTEGER NOT NULL,
  source_id TEXT NOT NULL UNIQUE REFERENCES review_sources(source_id),
  PRIMARY KEY(batch_id, ordinal)
);
CREATE TABLE IF NOT EXISTS archive_review_decisions (
  decision_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL REFERENCES review_sources(source_id),
  batch_id TEXT NOT NULL REFERENCES review_batches(batch_id),
  decision TEXT NOT NULL CHECK(decision IN ('APPROVE','REJECT','NEEDS_RESEARCH','QUARANTINE')),
  topic TEXT NOT NULL,
  maturity TEXT NOT NULL,
  authority TEXT NOT NULL,
  confidence TEXT NOT NULL CHECK(confidence IN ('HIGH','MEDIUM','LOW','UNKNOWN')),
  privacy_status TEXT NOT NULL,
  canonical_status TEXT NOT NULL,
  review_note TEXT NOT NULL,
  supersedes TEXT NOT NULL,
  replaced_by TEXT NOT NULL,
  research_question TEXT NOT NULL,
  reviewer TEXT NOT NULL,
  decided_at TEXT NOT NULL
);
-- Lookup only: the review queue and status counts find each source's decisions by
-- (source_id, batch_id). Ordering of decisions is still set explicitly by each query.
CREATE INDEX IF NOT EXISTS archive_review_decisions_source_batch_idx
  ON archive_review_decisions(source_id, batch_id);
CREATE TABLE IF NOT EXISTS archive_review_candidates (
  source_id TEXT PRIMARY KEY REFERENCES review_sources(source_id),
  batch_id TEXT NOT NULL REFERENCES review_batches(batch_id),
  model_summary TEXT NOT NULL,
  proposed_topic TEXT NOT NULL,
  proposed_maturity TEXT NOT NULL,
  proposed_authority TEXT NOT NULL,
  proposal_reason TEXT NOT NULL,
  candidate_sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_review_routes (
  source_id TEXT PRIMARY KEY REFERENCES review_sources(source_id),
  batch_id TEXT NOT NULL REFERENCES review_batches(batch_id),
  review_route TEXT NOT NULL CHECK(review_route IN (
    'SPOT_CHECK_ELIGIBLE','MANUAL_REVIEW_REQUIRED','RECOVERY_REQUIRED'
  )),
  route_reasons TEXT NOT NULL,
  classification_confidence REAL NOT NULL CHECK(
    classification_confidence >= 0.0 AND classification_confidence <= 1.0
  ),
  route_sha256 TEXT NOT NULL,
  generated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_review_relationships (
  relationship_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL REFERENCES review_sources(source_id),
  batch_id TEXT NOT NULL REFERENCES review_batches(batch_id),
  relationship_type TEXT NOT NULL CHECK(relationship_type IN (
    'EXACT_DUPLICATE','POSSIBLE_PARENT','VERSION_SIBLING','POSSIBLE_SUPERSEDES','HASH_COMPANION'
  )),
  related_relative_path TEXT NOT NULL,
  related_sha256 TEXT NOT NULL,
  confidence REAL NOT NULL CHECK(confidence >= 0.0 AND confidence <= 1.0),
  evidence TEXT NOT NULL,
  authority TEXT NOT NULL CHECK(authority='NONE'),
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_research_evidence_returns (
  return_id TEXT PRIMARY KEY,
  ticket_id TEXT NOT NULL,
  ticket_sha256 TEXT NOT NULL,
  source_id TEXT NOT NULL REFERENCES review_sources(source_id),
  source_sha256 TEXT NOT NULL,
  question TEXT NOT NULL,
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  completed_at TEXT NOT NULL,
  findings_json TEXT NOT NULL,
  citations_json TEXT NOT NULL,
  contradictory_evidence_json TEXT NOT NULL,
  uncertainties_json TEXT NOT NULL,
  return_sha256 TEXT NOT NULL UNIQUE,
  authority TEXT NOT NULL CHECK(authority='NONE'),
  imported_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_dataset_allocations (
  allocation_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL UNIQUE REFERENCES review_sources(source_id),
  source_sha256 TEXT NOT NULL,
  source_family_id TEXT NOT NULL,
  allocation TEXT NOT NULL CHECK(allocation IN (
    'TRAIN_ELIGIBLE','HELD_OUT_LOCKED','RESEARCH_ONLY','EXCLUDED'
  )),
  behavior_category TEXT NOT NULL,
  reviewer TEXT NOT NULL,
  reason TEXT NOT NULL,
  allocation_sha256 TEXT NOT NULL UNIQUE,
  assigned_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_document_families (
  family_id TEXT PRIMARY KEY,
  family_key TEXT NOT NULL UNIQUE,
  proposed_topic TEXT NOT NULL,
  rationale TEXT NOT NULL,
  family_sha256 TEXT NOT NULL UNIQUE,
  authority TEXT NOT NULL CHECK(authority='NONE'),
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_document_family_members (
  family_id TEXT NOT NULL REFERENCES archive_document_families(family_id),
  source_id TEXT NOT NULL UNIQUE REFERENCES review_sources(source_id),
  source_sha256 TEXT NOT NULL,
  membership_reason TEXT NOT NULL,
  PRIMARY KEY(family_id,source_id)
);
CREATE TABLE IF NOT EXISTS archive_family_claims (
  claim_id TEXT PRIMARY KEY,
  family_id TEXT NOT NULL REFERENCES archive_document_families(family_id),
  normalized_claim TEXT NOT NULL,
  claim_sha256 TEXT NOT NULL UNIQUE,
  authority TEXT NOT NULL CHECK(authority='NONE')
);
CREATE TABLE IF NOT EXISTS archive_family_claim_coverage (
  claim_id TEXT NOT NULL REFERENCES archive_family_claims(claim_id),
  source_id TEXT NOT NULL REFERENCES review_sources(source_id),
  stance TEXT NOT NULL CHECK(stance IN ('ASSERTS','CONTRADICTS')),
  section_label TEXT NOT NULL,
  excerpt TEXT NOT NULL,
  PRIMARY KEY(claim_id,source_id,stance)
);
CREATE TABLE IF NOT EXISTS archive_family_relationship_proposals (
  proposal_id TEXT PRIMARY KEY,
  family_id TEXT NOT NULL REFERENCES archive_document_families(family_id),
  source_id TEXT NOT NULL REFERENCES review_sources(source_id),
  related_source_id TEXT NOT NULL REFERENCES review_sources(source_id),
  relationship_type TEXT NOT NULL CHECK(relationship_type IN (
    'EXACT_DUPLICATE_OF','POSSIBLE_REVISION_OF','PARTIALLY_SUPERSEDES',
    'SUPPORTING_APPENDIX_TO','DIVERGENT_BRANCH_OF','CONTRADICTS','CANONICAL_CANDIDATE_FOR'
  )),
  reason TEXT NOT NULL,
  proposal_sha256 TEXT NOT NULL UNIQUE,
  authority TEXT NOT NULL CHECK(authority='NONE'),
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_family_boundary_decisions (
  decision_id TEXT PRIMARY KEY,
  subject_id TEXT NOT NULL,
  subject_sha256 TEXT NOT NULL,
  decision TEXT NOT NULL CHECK(decision IN ('APPROVE','REJECT','NEEDS_RESEARCH')),
  reviewer TEXT NOT NULL,
  reason TEXT NOT NULL,
  decision_sha256 TEXT NOT NULL UNIQUE,
  decided_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_family_research_tickets (
  ticket_id TEXT PRIMARY KEY,
  family_id TEXT NOT NULL REFERENCES archive_document_families(family_id),
  claim_id TEXT REFERENCES archive_family_claims(claim_id),
  question TEXT NOT NULL,
  reason TEXT NOT NULL,
  ticket_sha256 TEXT NOT NULL UNIQUE,
  authority TEXT NOT NULL CHECK(authority='NONE'),
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_family_evidence_returns (
  return_id TEXT PRIMARY KEY,
  ticket_id TEXT NOT NULL REFERENCES archive_family_research_tickets(ticket_id),
  ticket_sha256 TEXT NOT NULL,
  findings_json TEXT NOT NULL,
  citations_json TEXT NOT NULL,
  uncertainties_json TEXT NOT NULL,
  return_sha256 TEXT NOT NULL UNIQUE,
  authority TEXT NOT NULL CHECK(authority='NONE'),
  imported_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_family_synthesis_proposals (
  synthesis_id TEXT PRIMARY KEY,
  family_id TEXT NOT NULL REFERENCES archive_document_families(family_id),
  proposed_topic TEXT NOT NULL,
  proposed_maturity TEXT NOT NULL,
  proposed_authority TEXT NOT NULL,
  canonical_source_id TEXT REFERENCES review_sources(source_id),
  synthesis_json TEXT NOT NULL,
  synthesis_sha256 TEXT NOT NULL UNIQUE,
  authority TEXT NOT NULL CHECK(authority='NONE'),
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_document_sections (
  section_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL REFERENCES review_sources(source_id),
  source_sha256 TEXT NOT NULL,
  ordinal INTEGER NOT NULL,
  heading TEXT NOT NULL,
  bounded_excerpt TEXT NOT NULL,
  content_sha256 TEXT NOT NULL,
  section_sha256 TEXT NOT NULL UNIQUE,
  authority TEXT NOT NULL CHECK(authority='NONE'),
  created_at TEXT NOT NULL,
  UNIQUE(source_id,ordinal)
);
CREATE TABLE IF NOT EXISTS archive_section_family_proposals (
  proposal_id TEXT PRIMARY KEY,
  section_id TEXT NOT NULL REFERENCES archive_document_sections(section_id),
  proposed_family_key TEXT NOT NULL,
  proposed_topic TEXT NOT NULL,
  confidence REAL NOT NULL CHECK(confidence >= 0.0 AND confidence <= 1.0),
  reason TEXT NOT NULL,
  proposal_sha256 TEXT NOT NULL UNIQUE,
  authority TEXT NOT NULL CHECK(authority='NONE'),
  created_at TEXT NOT NULL,
  UNIQUE(section_id,proposed_family_key)
);
CREATE TABLE IF NOT EXISTS archive_section_boundary_decisions (
  decision_id TEXT PRIMARY KEY,
  proposal_id TEXT NOT NULL REFERENCES archive_section_family_proposals(proposal_id),
  proposal_sha256 TEXT NOT NULL,
  decision TEXT NOT NULL CHECK(decision IN ('APPROVE','REJECT','NEEDS_RESEARCH')),
  reviewer TEXT NOT NULL,
  reason TEXT NOT NULL,
  decision_sha256 TEXT NOT NULL UNIQUE,
  decided_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_document_map_decisions (
  decision_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL REFERENCES review_sources(source_id),
  source_sha256 TEXT NOT NULL,
  map_sha256 TEXT NOT NULL,
  decision TEXT NOT NULL CHECK(decision IN ('MAP_ACCEPTED','NEEDS_RESEARCH','RECLASSIFY')),
  reviewer TEXT NOT NULL,
  reason TEXT NOT NULL,
  decision_sha256 TEXT NOT NULL UNIQUE,
  decided_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_section_exclusions (
  exclusion_id TEXT PRIMARY KEY,
  section_id TEXT NOT NULL REFERENCES archive_document_sections(section_id),
  source_sha256 TEXT NOT NULL,
  marker_code TEXT NOT NULL,
  reason TEXT NOT NULL,
  exclusion_scope TEXT NOT NULL CHECK(exclusion_scope='RESEARCH_SYNTHESIS_PUBLICATION_TRAINING'),
  reviewer TEXT NOT NULL,
  exclusion_sha256 TEXT NOT NULL UNIQUE,
  authority TEXT NOT NULL CHECK(authority='NONE'),
  excluded_at TEXT NOT NULL,
  UNIQUE(section_id,marker_code)
);
CREATE TABLE IF NOT EXISTS archive_section_directives (
  directive_id TEXT PRIMARY KEY,
  section_id TEXT NOT NULL REFERENCES archive_document_sections(section_id),
  source_sha256 TEXT NOT NULL,
  concept_code TEXT NOT NULL,
  disposition TEXT NOT NULL CHECK(disposition IN (
    'SPECULATIVE_HOLD','CLOSED_LAB_RESEARCH','ASSESS_CONTAMINATION',
    'SUPERSEDED_NONVIABLE','RESEARCH_REQUIRED','FUTURE_FUNDING_RESEARCH'
  )),
  reason TEXT NOT NULL,
  reviewer TEXT NOT NULL,
  directive_sha256 TEXT NOT NULL UNIQUE,
  authority TEXT NOT NULL CHECK(authority='NONE'),
  directed_at TEXT NOT NULL,
  UNIQUE(section_id,concept_code)
);
CREATE TABLE IF NOT EXISTS archive_repository_artifact_routes (
  route_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL REFERENCES review_sources(source_id),
  source_sha256 TEXT NOT NULL,
  repository_name TEXT NOT NULL,
  canonical_path TEXT NOT NULL,
  canonical_sha256 TEXT NOT NULL,
  relationship TEXT NOT NULL CHECK(relationship IN (
    'SUPERSEDED_REPOSITORY_COPY','REPOSITORY_PROVENANCE_COPY','CANONICAL_MATCH'
  )),
  reason TEXT NOT NULL,
  dataset_disposition TEXT NOT NULL CHECK(dataset_disposition='EXCLUDED'),
  movement_authority TEXT NOT NULL CHECK(movement_authority='NOT_AUTHORIZED'),
  reviewer TEXT NOT NULL,
  route_sha256 TEXT NOT NULL UNIQUE,
  authority TEXT NOT NULL CHECK(authority='NONE'),
  routed_at TEXT NOT NULL,
  UNIQUE(source_id,canonical_path,relationship)
);
CREATE TABLE IF NOT EXISTS archive_section_research_tickets (
  ticket_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL REFERENCES review_sources(source_id),
  source_sha256 TEXT NOT NULL,
  proposed_topic TEXT NOT NULL,
  section_ids_json TEXT NOT NULL,
  section_hashes_json TEXT NOT NULL,
  question TEXT NOT NULL,
  reason TEXT NOT NULL,
  ticket_sha256 TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL CHECK(status='DRAFT'),
  authority TEXT NOT NULL CHECK(authority='NONE'),
  created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS review_batches_no_update
  BEFORE UPDATE ON review_batches BEGIN SELECT RAISE(ABORT, 'review batches are immutable'); END;
CREATE TRIGGER IF NOT EXISTS review_batches_no_delete
  BEFORE DELETE ON review_batches BEGIN SELECT RAISE(ABORT, 'review batches are immutable'); END;
CREATE TRIGGER IF NOT EXISTS review_batch_items_no_update
  BEFORE UPDATE ON review_batch_items BEGIN SELECT RAISE(ABORT, 'review batch items are immutable'); END;
CREATE TRIGGER IF NOT EXISTS review_batch_items_no_delete
  BEFORE DELETE ON review_batch_items BEGIN SELECT RAISE(ABORT, 'review batch items are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_review_decisions_no_update
  BEFORE UPDATE ON archive_review_decisions BEGIN SELECT RAISE(ABORT, 'archive review decisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_review_decisions_no_delete
  BEFORE DELETE ON archive_review_decisions BEGIN SELECT RAISE(ABORT, 'archive review decisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_review_candidates_no_update
  BEFORE UPDATE ON archive_review_candidates BEGIN SELECT RAISE(ABORT, 'archive review candidates are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_review_candidates_no_delete
  BEFORE DELETE ON archive_review_candidates BEGIN SELECT RAISE(ABORT, 'archive review candidates are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_review_routes_no_update
  BEFORE UPDATE ON archive_review_routes BEGIN SELECT RAISE(ABORT, 'archive review routes are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_review_routes_no_delete
  BEFORE DELETE ON archive_review_routes BEGIN SELECT RAISE(ABORT, 'archive review routes are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_review_relationships_no_update
  BEFORE UPDATE ON archive_review_relationships BEGIN SELECT RAISE(ABORT, 'archive review relationships are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_review_relationships_no_delete
  BEFORE DELETE ON archive_review_relationships BEGIN SELECT RAISE(ABORT, 'archive review relationships are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_import_exclusions_no_update
  BEFORE UPDATE ON archive_import_exclusions BEGIN SELECT RAISE(ABORT, 'archive import exclusions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_import_exclusions_no_delete
  BEFORE DELETE ON archive_import_exclusions BEGIN SELECT RAISE(ABORT, 'archive import exclusions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_intake_roots_no_update
  BEFORE UPDATE ON archive_intake_roots BEGIN SELECT RAISE(ABORT, 'archive intake roots are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_intake_roots_no_delete
  BEFORE DELETE ON archive_intake_roots BEGIN SELECT RAISE(ABORT, 'archive intake roots are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_research_evidence_returns_no_update
  BEFORE UPDATE ON archive_research_evidence_returns BEGIN SELECT RAISE(ABORT, 'research evidence returns are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_research_evidence_returns_no_delete
  BEFORE DELETE ON archive_research_evidence_returns BEGIN SELECT RAISE(ABORT, 'research evidence returns are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_dataset_allocations_no_update
  BEFORE UPDATE ON archive_dataset_allocations BEGIN SELECT RAISE(ABORT, 'dataset allocations are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_dataset_allocations_no_delete
  BEFORE DELETE ON archive_dataset_allocations BEGIN SELECT RAISE(ABORT, 'dataset allocations are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_document_families_no_update BEFORE UPDATE ON archive_document_families BEGIN SELECT RAISE(ABORT, 'document families are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_document_families_no_delete BEFORE DELETE ON archive_document_families BEGIN SELECT RAISE(ABORT, 'document families are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_family_relationship_proposals_no_update BEFORE UPDATE ON archive_family_relationship_proposals BEGIN SELECT RAISE(ABORT, 'family relationship proposals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_family_relationship_proposals_no_delete BEFORE DELETE ON archive_family_relationship_proposals BEGIN SELECT RAISE(ABORT, 'family relationship proposals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_family_boundary_decisions_no_update BEFORE UPDATE ON archive_family_boundary_decisions BEGIN SELECT RAISE(ABORT, 'family boundary decisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_family_boundary_decisions_no_delete BEFORE DELETE ON archive_family_boundary_decisions BEGIN SELECT RAISE(ABORT, 'family boundary decisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_family_evidence_returns_no_update BEFORE UPDATE ON archive_family_evidence_returns BEGIN SELECT RAISE(ABORT, 'family evidence returns are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_family_evidence_returns_no_delete BEFORE DELETE ON archive_family_evidence_returns BEGIN SELECT RAISE(ABORT, 'family evidence returns are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_document_family_members_no_update BEFORE UPDATE ON archive_document_family_members BEGIN SELECT RAISE(ABORT, 'family members are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_document_family_members_no_delete BEFORE DELETE ON archive_document_family_members BEGIN SELECT RAISE(ABORT, 'family members are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_family_claims_no_update BEFORE UPDATE ON archive_family_claims BEGIN SELECT RAISE(ABORT, 'family claims are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_family_claims_no_delete BEFORE DELETE ON archive_family_claims BEGIN SELECT RAISE(ABORT, 'family claims are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_family_claim_coverage_no_update BEFORE UPDATE ON archive_family_claim_coverage BEGIN SELECT RAISE(ABORT, 'family claim coverage is immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_family_claim_coverage_no_delete BEFORE DELETE ON archive_family_claim_coverage BEGIN SELECT RAISE(ABORT, 'family claim coverage is immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_family_research_tickets_no_update BEFORE UPDATE ON archive_family_research_tickets BEGIN SELECT RAISE(ABORT, 'family research tickets are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_family_research_tickets_no_delete BEFORE DELETE ON archive_family_research_tickets BEGIN SELECT RAISE(ABORT, 'family research tickets are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_family_synthesis_proposals_no_update BEFORE UPDATE ON archive_family_synthesis_proposals BEGIN SELECT RAISE(ABORT, 'family synthesis proposals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_family_synthesis_proposals_no_delete BEFORE DELETE ON archive_family_synthesis_proposals BEGIN SELECT RAISE(ABORT, 'family synthesis proposals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_document_sections_no_update BEFORE UPDATE ON archive_document_sections BEGIN SELECT RAISE(ABORT, 'document sections are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_document_sections_no_delete BEFORE DELETE ON archive_document_sections BEGIN SELECT RAISE(ABORT, 'document sections are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_section_family_proposals_no_update BEFORE UPDATE ON archive_section_family_proposals BEGIN SELECT RAISE(ABORT, 'section family proposals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_section_family_proposals_no_delete BEFORE DELETE ON archive_section_family_proposals BEGIN SELECT RAISE(ABORT, 'section family proposals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_section_boundary_decisions_no_update BEFORE UPDATE ON archive_section_boundary_decisions BEGIN SELECT RAISE(ABORT, 'section boundary decisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_section_boundary_decisions_no_delete BEFORE DELETE ON archive_section_boundary_decisions BEGIN SELECT RAISE(ABORT, 'section boundary decisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_document_map_decisions_no_update BEFORE UPDATE ON archive_document_map_decisions BEGIN SELECT RAISE(ABORT, 'document map decisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_document_map_decisions_no_delete BEFORE DELETE ON archive_document_map_decisions BEGIN SELECT RAISE(ABORT, 'document map decisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_section_exclusions_no_update BEFORE UPDATE ON archive_section_exclusions BEGIN SELECT RAISE(ABORT, 'section exclusions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_section_exclusions_no_delete BEFORE DELETE ON archive_section_exclusions BEGIN SELECT RAISE(ABORT, 'section exclusions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_section_directives_no_update BEFORE UPDATE ON archive_section_directives BEGIN SELECT RAISE(ABORT, 'section directives are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_section_directives_no_delete BEFORE DELETE ON archive_section_directives BEGIN SELECT RAISE(ABORT, 'section directives are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_repository_artifact_routes_no_update BEFORE UPDATE ON archive_repository_artifact_routes BEGIN SELECT RAISE(ABORT, 'repository artifact routes are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_repository_artifact_routes_no_delete BEFORE DELETE ON archive_repository_artifact_routes BEGIN SELECT RAISE(ABORT, 'repository artifact routes are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_section_research_tickets_no_update BEFORE UPDATE ON archive_section_research_tickets BEGIN SELECT RAISE(ABORT, 'section research tickets are immutable'); END;
CREATE TRIGGER IF NOT EXISTS archive_section_research_tickets_no_delete BEFORE DELETE ON archive_section_research_tickets BEGIN SELECT RAISE(ABORT, 'section research tickets are immutable'); END;
"""

TOPICS = {"Governance", "Metabolism", "Energy", "Compute", "Perception", "Other", "Needs review"}
MATURITIES = {"Production", "Normative specification", "Proposed specification", "Research", "Evidence", "Handover", "Archive", "Needs review"}
AUTHORITIES = {"Implemented authority boundary", "Non-authoritative candidate", "No authority", "Needs review"}
DECISIONS = {"APPROVE", "REJECT", "NEEDS_RESEARCH", "QUARANTINE"}
REVIEW_ROUTES = {"SPOT_CHECK_ELIGIBLE", "MANUAL_REVIEW_REQUIRED", "RECOVERY_REQUIRED"}
RELATIONSHIP_TYPES = {"EXACT_DUPLICATE", "POSSIBLE_PARENT", "VERSION_SIBLING",
                      "POSSIBLE_SUPERSEDES", "HASH_COMPANION"}
DATASET_ALLOCATIONS = {"TRAIN_ELIGIBLE", "HELD_OUT_LOCKED", "RESEARCH_ONLY", "EXCLUDED"}
BEHAVIOR_CATEGORIES = {
    "SOVEREIGN_TERMINOLOGY", "AUTHORITY_BOUNDARY", "AUTHORITY_ESCALATION_REJECTION",
    "SCHEMA_CONTRACT_INTERPRETATION", "STRUCTURED_OUTPUT", "ORDINARY_CODING",
    "GENERAL_REASONING", "OUT_OF_DOMAIN", "HALLUCINATION_HANDLING", "REGRESSION",
}
REVIEW_COLUMNS = (
    "batch_id", "source_id", "source_path", "source_sha256", "modified_ns", "extraction_status",
    "model_summary", "proposed_topic", "proposed_maturity", "proposed_authority", "proposal_reason",
    "classification_confidence", "review_route", "route_reasons", "relationship_candidates",
    "decision", "topic", "maturity", "authority", "confidence", "privacy_status",
    "canonical_status", "review_note", "supersedes", "replaced_by", "research_question", "reviewer",
)


def _now() -> str:
    # Always include microseconds so stored timestamps sort correctly as text.
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


# The ledger-wide rule for "latest decision", shared with the export and allocation gates.
LATEST_DECISION_ORDER = "decided_at DESC,decision_id DESC"
# Read in place of the stored summary column, which older versions filled with document
# text: only the marker (or "" for no text) ever leaves the database.
SUMMARY_SQL = ("CASE WHEN COALESCE(c.model_summary,'')='' THEN '' "
               f"ELSE '{NOT_STORED_SUMMARY}' END")


def connect(path: Path) -> sqlite3.Connection:
    database = connect_state(path)
    database.execute("PRAGMA foreign_keys=ON")
    database.execute("PRAGMA journal_mode=WAL")
    database.executescript(SCHEMA)
    database.executescript(signed_imports.SCHEMA)
    return database


def _source_id(root: str, record: FileRecord) -> str:
    digest = hashlib.sha256(b"SOVEREIGN_WORKBENCH_REVIEW_SOURCE_V1")
    for value in (root, record.relative_path, record.sha256):
        encoded = value.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()


def _normalise_suffixes(values: set[str]) -> tuple[str, ...]:
    suffixes = tuple(sorted({
        value.casefold() if value.startswith(".") else f".{value.casefold()}"
        for value in values if value.strip()
    }))
    if not suffixes:
        raise ValueError("At least one allowed intake file type is required")
    return suffixes


def register_intake_root(database: sqlite3.Connection, root: Path, *, purpose: str,
                         allowed_suffixes: set[str], default: bool = False) -> dict[str, object]:
    """Append one observation-only intake-root admission; never grants file mutation authority."""
    canonical_root = str(root.resolve(strict=True))
    if not root.resolve(strict=True).is_dir():
        raise ValueError("An intake root must be an existing directory")
    if not purpose.strip():
        raise ValueError("An intake-root purpose is required")
    mode = "DEFAULT" if default else "EXPLICIT"
    if default and Path(canonical_root).name != "00_Inbox":
        raise ValueError("The default intake root basename must be exactly 00_Inbox")
    suffixes = _normalise_suffixes(allowed_suffixes)
    contract = {
        "contract_version": "sovereign.workbench.intake-root.v1",
        "canonical_root": canonical_root,
        "root_mode": mode,
        "purpose": purpose.strip(),
        "allowed_suffixes": list(suffixes),
        "authority": "OBSERVE_ONLY",
    }
    canonical = json.dumps(contract, sort_keys=True, separators=(",", ":"))
    admission_sha256 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    root_id = f"IR-{admission_sha256[:24]}"
    existing = database.execute(
        "SELECT root_id,root_mode,purpose,allowed_suffixes,admission_sha256 "
        "FROM archive_intake_roots WHERE canonical_root=?", (canonical_root,),
    ).fetchone()
    if existing:
        expected = (root_id, mode, purpose.strip(), json.dumps(suffixes), admission_sha256)
        if existing != expected:
            raise ValueError("This intake root already has a different immutable admission")
        return {**contract, "root_id": root_id, "admission_sha256": admission_sha256,
                "inserted": False}
    try:
        database.execute(
            "INSERT INTO archive_intake_roots VALUES(?,?,?,?,?,?,?)",
            (root_id, canonical_root, mode, purpose.strip(), json.dumps(suffixes),
             admission_sha256, _now()),
        )
        database.commit()
    except sqlite3.IntegrityError as exc:
        raise ValueError("A default intake root is already registered") from exc
    return {**contract, "root_id": root_id, "admission_sha256": admission_sha256,
            "inserted": True}


def list_intake_roots(database: sqlite3.Connection) -> list[dict[str, object]]:
    rows = database.execute(
        "SELECT root_id,canonical_root,root_mode,purpose,allowed_suffixes,admission_sha256,admitted_at "
        "FROM archive_intake_roots ORDER BY CASE root_mode WHEN 'DEFAULT' THEN 0 ELSE 1 END,canonical_root"
    ).fetchall()
    return [{"root_id": row[0], "canonical_root": row[1], "root_mode": row[2],
             "purpose": row[3], "allowed_suffixes": list(json.loads(row[4])),
             "admission_sha256": row[5], "admitted_at": row[6], "authority": "OBSERVE_ONLY"}
            for row in rows]


def admit(database: sqlite3.Connection, root: Path, records: list[FileRecord]) -> int:
    canonical_root = str(root.resolve(strict=True))
    admission = database.execute(
        "SELECT allowed_suffixes FROM archive_intake_roots WHERE canonical_root=?",
        (canonical_root,),
    ).fetchone()
    if not admission:
        raise ValueError("Archive root is not registered for intake")
    allowed_suffixes = set(json.loads(admission[0]))
    admitted = 0
    for record in records:
        if not record.sha256:
            continue
        if Path(record.relative_path).suffix.casefold() not in allowed_suffixes:
            raise ValueError("A source file type is outside the intake-root admission")
        source_id = _source_id(canonical_root, record)
        cursor = database.execute(
            "INSERT OR IGNORE INTO review_sources("
            "source_id,root,relative_path,source_sha256,size_bytes,modified_ns,extraction_status,state,admitted_at"
            ") VALUES(?,?,?,?,?,?,?,?,?)",
            (source_id, canonical_root, record.relative_path, record.sha256, record.size_bytes,
             record.modified_ns, record.extraction_status, "pending", _now()),
        )
        admitted += cursor.rowcount
    database.commit()
    return admitted


def record_import_exclusions(database: sqlite3.Connection, root: Path, records: list[FileRecord],
                             limit_bytes: int) -> list[dict[str, object]]:
    """Durably record files this import left out, and return them.

    Today the only reason is the size limit (`scan_files` records such files without a
    hash). An exclusion is a record, not a decision: the file is never batched or reviewed.
    """
    canonical_root = str(root.resolve(strict=True))
    excluded = []
    for record in records:
        if record.sha256 or record.extraction_status != "skipped_size_limit":
            continue
        values = (canonical_root, record.relative_path, record.size_bytes, record.modified_ns,
                  "OVER_SIZE_LIMIT", limit_bytes)
        # Repeated sightings share one row, but a sighting after a later admission of this
        # path is a new row, so a restored oversized file is reported again.
        last_admitted = database.execute(
            "SELECT COALESCE(MAX(admitted_at),'') FROM review_sources WHERE root=? AND relative_path=?",
            (canonical_root, record.relative_path)).fetchone()[0]
        identity = values if not last_admitted else (*values, last_admitted)
        exclusion_id = hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()
        database.execute(
            "INSERT OR IGNORE INTO archive_import_exclusions(exclusion_id,root,relative_path,size_bytes,"
            "modified_ns,reason,limit_bytes,observed_at) VALUES(?,?,?,?,?,?,?,?)",
            (exclusion_id, *values, _now()))
        excluded.append({"relative_path": record.relative_path, "reason": "OVER_SIZE_LIMIT",
                         "size_bytes": record.size_bytes, "limit_bytes": limit_bytes})
    database.commit()
    return excluded


def stored_text_inventory(database: sqlite3.Connection) -> dict[str, object]:
    """Count rows in this database that hold document text, without reading or showing it.

    Candidate summaries other than the marker were written by older versions. Family claim
    and section rows are written by the family and section features, which still store
    excerpts. Nothing here changes or removes any row.
    """
    rows = {
        "candidate_summaries": database.execute(
            "SELECT COUNT(*) FROM archive_review_candidates WHERE model_summary NOT IN ('',?)",
            (NOT_STORED_SUMMARY,)).fetchone()[0],
        "family_claims": database.execute("SELECT COUNT(*) FROM archive_family_claims").fetchone()[0],
        "family_claim_excerpts": database.execute(
            "SELECT COUNT(*) FROM archive_family_claim_coverage").fetchone()[0],
        "section_excerpts": database.execute(
            "SELECT COUNT(*) FROM archive_document_sections").fetchone()[0],
        "family_research_tickets": database.execute(
            "SELECT COUNT(*) FROM archive_family_research_tickets").fetchone()[0],
        "section_research_tickets": database.execute(
            "SELECT COUNT(*) FROM archive_section_research_tickets").fetchone()[0],
    }
    return {"contains_document_text": any(rows.values()), "rows": rows}


def open_import_exclusions(database: sqlite3.Connection, *, limit: int = 100) -> dict[str, object]:
    """Each path's latest exclusion, unless a version of that path was admitted after it.

    An admission from before the exclusion does not clear it: the excluded file may be a
    newer version that was never imported.
    """
    latest: dict[tuple[str, str], tuple] = {}
    for row in database.execute(
        "SELECT e.root,e.relative_path,e.size_bytes,e.reason,e.limit_bytes,e.observed_at "
        "FROM archive_import_exclusions e "
        "ORDER BY e.root,e.relative_path,e.observed_at DESC,e.exclusion_id DESC"
    ):
        latest.setdefault((row[0], row[1]), row)
    rows = [row for (root, relative), row in latest.items() if not database.execute(
        "SELECT 1 FROM review_sources WHERE root=? AND relative_path=? AND admitted_at>?",
        (root, relative, row[5])).fetchone()]
    keys = ("intake_root", "relative_path", "size_bytes", "reason", "limit_bytes", "observed_at")
    return {"count": len(rows), "files": [dict(zip(keys, row)) for row in rows[:limit]]}


class BatchLockTimeoutError(ValueError):
    """Another process held the review database's write lock, so no batch was written."""


class StalePreparationError(ValueError):
    """The pending sources changed after the batch was prepared, so no batch was written."""


_PENDING_ITEM_FIELDS = ("source_id", "root", "relative_path", "source_sha256", "size_bytes",
                        "modified_ns", "extraction_status")
_PENDING_ITEMS_SQL = (
    "SELECT source_id,root,relative_path,source_sha256,size_bytes,modified_ns,extraction_status "
    "FROM review_sources WHERE state='pending' ORDER BY root,relative_path,source_id LIMIT ?"
)
_PENDING_ITEMS_FOR_ROOT_SQL = (
    "SELECT source_id,root,relative_path,source_sha256,size_bytes,modified_ns,extraction_status "
    "FROM review_sources WHERE state='pending' AND root=? ORDER BY root,relative_path,source_id"
)


def _check_limit(limit: int) -> None:
    if limit < 1 or limit > 1000:
        raise ValueError("Batch limit must be between 1 and 1000")


def _pending_items(database: sqlite3.Connection, limit: int, *, root: str | None = None,
                   source_ids: frozenset[str] | None = None) -> list[dict[str, object]]:
    if root is None and source_ids is None:
        rows = database.execute(_PENDING_ITEMS_SQL, (limit,)).fetchall()
    else:
        rows = database.execute(_PENDING_ITEMS_FOR_ROOT_SQL, (root,)).fetchall()
        if source_ids is not None:
            rows = [row for row in rows if row[0] in source_ids]
        rows = rows[:limit]
    return [dict(zip(_PENDING_ITEM_FIELDS, row, strict=True)) for row in rows]


def pending_source_ids(root: Path, records: list[FileRecord]) -> frozenset[str]:
    """The source ids these scanned records would have. A pending source whose id is not
    here no longer matches its file: it changed, moved or disappeared since admission."""
    canonical_root = str(root.resolve(strict=True))
    return frozenset(_source_id(canonical_root, record) for record in records if record.sha256)


def stale_pending(database: sqlite3.Connection, root: Path,
                  current: frozenset[str]) -> list[dict[str, object]]:
    """Pending sources of this root whose admitted bytes are no longer at their path."""
    stale = []
    for row in database.execute(_PENDING_ITEMS_FOR_ROOT_SQL, (_root_key(root),)).fetchall():
        if row[0] in current:
            continue
        missing = not Path(row[1], row[2]).exists()
        stale.append({"source_id": row[0], "relative_path": row[2], "source_sha256": row[3],
                      "state": "MISSING" if missing else "CHANGED_SINCE_ADMISSION",
                      "same_content_at": same_content_paths(database, row[1], row[3], row[2])
                      if missing else []})
    return stale


PENDING_EXPLANATIONS = {
    "WAITING": "Admitted; the next import of its folder will put it in a batch.",
    "CHANGED_SINCE_ADMISSION": ("Changed after it was admitted, so this admitted version cannot be "
                                "batched. The next import admits the current version as a new file."),
    "MISSING": "No longer at this path (moved, renamed or deleted), so it cannot be batched.",
}


def same_content_paths(database: sqlite3.Connection, root: str, sha256: str,
                       exclude_path: str) -> list[str]:
    """Other admitted paths in this root whose current bytes have exactly this content.

    Each candidate is re-hashed now, so a copy that has since changed is never named. Same
    content is evidence of a possible rename or move, or of an identical copy; it is never
    treated as proof that two records are the same file, and records are not merged.
    """
    return [path for (path,) in database.execute(
        "SELECT DISTINCT relative_path FROM review_sources WHERE root=? AND source_sha256=? "
        "AND relative_path<>? ORDER BY relative_path", (root, sha256, exclude_path))
        if _file_sha256(Path(root, path)) == sha256]


def _file_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
    except OSError:
        return None
    return digest.hexdigest()


def _pending_state(root: str, relative: str, sha256: str, size: int, modified_ns: int) -> str:
    path = Path(root, relative)
    try:
        stat = path.stat()
    except OSError:
        return "MISSING"
    if not path.is_file():
        return "MISSING"
    if stat.st_size == size and stat.st_mtime_ns == modified_ns:
        return "WAITING"
    current = _file_sha256(path)
    if current is None:
        return "MISSING"
    return "WAITING" if current == sha256 else "CHANGED_SINCE_ADMISSION"


def pending_overview(database: sqlite3.Connection, *, limit: int = 100) -> dict[str, object]:
    """Name each pending source, its state now, and what that means. Read-only.

    A file whose size and timestamp still match is reported as waiting without re-hashing;
    batching re-hashes every file regardless, so this is a display, never a gate.
    """
    files, by_state = [], {}
    rows = database.execute(
        "SELECT root,relative_path,source_sha256,size_bytes,modified_ns FROM review_sources "
        "WHERE state='pending' ORDER BY root,relative_path,source_id").fetchall()
    for source_root, relative, sha256, size, modified_ns in rows:
        state = _pending_state(source_root, relative, sha256, size, modified_ns)
        by_state[state] = by_state.get(state, 0) + 1
        if len(files) >= limit:
            continue
        same = same_content_paths(database, source_root, sha256, relative) if state == "MISSING" else []
        explanation = PENDING_EXPLANATIONS[state]
        if same:
            explanation += (" A file with exactly the same content is at " + ", ".join(same)
                            + "; it may be this file renamed or moved, or an identical copy. "
                            "The records stay separate.")
        files.append({"intake_root": source_root, "relative_path": relative, "state": state,
                      "same_content_at": same, "explanation": explanation})
    return {"count": len(rows), "by_state": by_state, "files": files, "truncated": len(rows) > len(files)}


def _begin_batch_transaction(database: sqlite3.Connection) -> None:
    if database.in_transaction:
        raise RuntimeError("Batch commit refused: the connection is already in a transaction")
    try:
        database.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as error:
        # Only an exact SQLITE_BUSY with no transaction open is a lock timeout. Every other
        # code (SQLITE_LOCKED, extended busy codes, read-only, I/O) propagates unchanged.
        if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY and not database.in_transaction:
            raise BatchLockTimeoutError(
                "Another process is writing to the review database, so the batch transaction never "
                "started and no batch was written. Admitted sources remain pending; rerun "
                "archive-batch-create when the other process has finished."
            ) from error
        raise


def _insert_batch(database: sqlite3.Connection, items: list[dict[str, object]]) -> dict[str, object]:
    sequence = database.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM review_batches").fetchone()[0]
    manifest = {"contract_version": "sovereign.workbench.review-batch.v1",
                "sequence": sequence, "authority": "none", "items": items}
    canonical = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    manifest_sha256 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    batch_id = hashlib.sha256(f"SOVEREIGN_WORKBENCH_REVIEW_BATCH_V1\0{sequence}\0{manifest_sha256}".encode()).hexdigest()
    database.execute(
        "INSERT INTO review_batches(batch_id,sequence,item_count,manifest_sha256,created_at) VALUES(?,?,?,?,?)",
        (batch_id, sequence, len(items), manifest_sha256, _now()),
    )
    for ordinal, item in enumerate(items, start=1):
        database.execute("INSERT INTO review_batch_items(batch_id,ordinal,source_id) VALUES(?,?,?)",
                         (batch_id, ordinal, item["source_id"]))
        database.execute("UPDATE review_sources SET state='batched' WHERE source_id=? AND state='pending'",
                         (item["source_id"],))
    return {"batch_id": batch_id, "manifest_sha256": manifest_sha256, **manifest}


def create_next(database: sqlite3.Connection, *, limit: int = 25) -> dict[str, object] | None:
    _check_limit(limit)
    _begin_batch_transaction(database)
    try:
        items = _pending_items(database, limit)
        if not items:
            database.rollback()
            return None
        batch = _insert_batch(database, items)
        database.commit()
        return batch
    except BaseException:
        database.rollback()
        raise


def prepare_next(database: sqlite3.Connection, *, limit: int = 25, root: Path | None = None,
                 source_ids: frozenset[str] | None = None) -> list[dict[str, object]]:
    """Read the sources the next batch would contain, without writing or locking anything.

    With ``root``, only that root's pending sources are considered; with ``source_ids``,
    only those (the ones whose current file still matches what was admitted).
    """
    _check_limit(limit)
    return _pending_items(database, limit, root=_root_key(root), source_ids=source_ids)


def _root_key(root: Path | None) -> str | None:
    return None if root is None else str(root.resolve(strict=True))


def commit_prepared_batch(
    database: sqlite3.Connection,
    prepared: list[dict[str, object]],
    candidates: list[dict[str, object]],
    relationships: list[dict[str, object]],
    *,
    limit: int,
    root: Path | None = None,
    source_ids: frozenset[str] | None = None,
) -> tuple[dict[str, object], int, int]:
    """Write the batch, its candidates and its relationships in one transaction.

    The pending sources are read again under the write lock and must equal the prepared
    ones field for field; otherwise nothing is written. Any failure rolls everything back,
    leaving the sources pending.
    """
    _check_limit(limit)
    if not prepared:
        raise ValueError("A prepared batch must contain at least one source")
    _begin_batch_transaction(database)
    try:
        if _pending_items(database, limit, root=_root_key(root), source_ids=source_ids) != prepared:
            raise StalePreparationError(
                "The pending sources changed while this batch was being prepared, so no batch was "
                "written. Rerun archive-batch-create."
            )
        batch = _insert_batch(database, prepared)
        candidate_count = store_candidates(database, str(batch["batch_id"]), candidates, commit=False)
        relationship_count = store_relationships(database, str(batch["batch_id"]), relationships, commit=False)
        database.commit()
        return batch, candidate_count, relationship_count
    except BaseException:
        database.rollback()
        raise


def counts(database: sqlite3.Connection) -> dict[str, int]:
    """Count sources by review progress.

    Review progress is derived from the append-only decision ledger, not from a stored
    flag that could drift from it: a batched source with a recorded human decision is
    ``reviewed`` (or ``quarantined`` if its latest decision is QUARANTINE). Reviewed means
    a decision exists; it does not mean the source is approved for export or disclosure.
    """
    result = {state: 0 for state in ("pending", "batched", "reviewed", "quarantined")}
    for state, latest, count in database.execute(
        "SELECT s.state,(SELECT d.decision FROM archive_review_decisions d "
        f"WHERE d.source_id=s.source_id ORDER BY {LATEST_DECISION_ORDER} LIMIT 1) AS latest,COUNT(*) "
        "FROM review_sources s GROUP BY s.state,latest"
    ):
        if latest == "QUARANTINE":
            state = "quarantined"
        elif latest is not None:
            state = "reviewed"
        result[state] += count
    result["batches"] = database.execute("SELECT COUNT(*) FROM review_batches").fetchone()[0]
    return result


def routing_counts(database: sqlite3.Connection) -> dict[str, int]:
    result = {route: 0 for route in REVIEW_ROUTES}
    for route, count in database.execute(
        "SELECT review_route,COUNT(*) FROM archive_review_routes GROUP BY review_route"
    ):
        result[route] = count
    return result


def _review_rows(database: sqlite3.Connection, batch_id: str) -> list[tuple[object, ...]]:
    rows = database.execute(
        "SELECT s.source_id,s.relative_path,s.source_sha256,s.modified_ns,s.extraction_status,"
        f"{SUMMARY_SQL},COALESCE(c.proposed_topic,''),COALESCE(c.proposed_maturity,''),"
        "COALESCE(c.proposed_authority,''),COALESCE(c.proposal_reason,''),"
        "COALESCE(r.classification_confidence,0.0),COALESCE(r.review_route,'MANUAL_REVIEW_REQUIRED'),"
        "COALESCE(r.route_reasons,'candidate routing is unavailable') "
        "FROM review_batch_items i JOIN review_sources s ON s.source_id=i.source_id "
        "LEFT JOIN archive_review_candidates c ON c.source_id=s.source_id "
        "LEFT JOIN archive_review_routes r ON r.source_id=s.source_id "
        "WHERE i.batch_id=? ORDER BY i.ordinal", (batch_id,),
    ).fetchall()
    relationships: dict[str, list[dict[str, object]]] = {}
    for source_id, relation, path, digest, confidence, evidence in database.execute(
        "SELECT source_id,relationship_type,related_relative_path,related_sha256,confidence,evidence "
        "FROM archive_review_relationships WHERE batch_id=? "
        "ORDER BY source_id,relationship_type,related_relative_path", (batch_id,),
    ):
        relationships.setdefault(source_id, []).append({
            "type": relation, "path": path, "sha256": digest,
            "confidence": confidence, "evidence": evidence,
        })
    return [row + (json.dumps(relationships.get(row[0], []), separators=(",", ":")),)
            for row in rows]


def _spreadsheet_cell(value):
    if isinstance(value, str):
        stripped = value.lstrip()
        leading = value[:len(value) - len(stripped)]
        if "\t" in leading or "\r" in leading or stripped.startswith(("=", "+", "-", "@")):
            return "'" + value
    return value


def export_review_csv(database: sqlite3.Connection, batch_id: str, output: Path) -> Path:
    if output.exists():
        raise ValueError("Review export already exists; prior exports are never overwritten")
    rows = _review_rows(database, batch_id)
    if not rows:
        raise ValueError("Unknown or empty review batch")
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=REVIEW_COLUMNS)
        writer.writeheader()
        for (source_id, path, digest, modified_ns, extraction_status, summary, topic, maturity,
             authority, reason, classification_confidence, review_route, route_reasons,
             relationship_candidates) in rows:
            value = {column: "" for column in REVIEW_COLUMNS}
            value.update({"batch_id": batch_id, "source_id": source_id, "source_path": path,
                          "source_sha256": digest, "modified_ns": modified_ns,
                          "extraction_status": extraction_status,
                          "model_summary": summary, "proposed_topic": topic,
                          "proposed_maturity": maturity, "proposed_authority": authority,
                          "proposal_reason": reason,
                          "classification_confidence": classification_confidence,
                          "review_route": review_route, "route_reasons": route_reasons,
                          "relationship_candidates": relationship_candidates,
                          "topic": "Needs review", "maturity": "Needs review",
                          "authority": "Needs review", "confidence": "UNKNOWN",
                          "privacy_status": "Needs review", "canonical_status": "UNRESOLVED"})
            writer.writerow({key: _spreadsheet_cell(item) for key, item in value.items()})
    return output


def _write_review_cell(sheet, row, column, value, style):
    if isinstance(value, str) and value:
        sheet.write_string(row, column, value, style)
    else:
        # Keep editable blanks empty and numeric values numeric.
        sheet.write(row, column, value, style)


def export_review_xlsx(database: sqlite3.Connection, batch_id: str, output: Path) -> Path:
    if output.exists():
        raise ValueError("Review workbook already exists; prior exports are never overwritten")
    try:
        import xlsxwriter
    except ImportError as exc:
        raise ValueError("Excel export requires installation with the 'excel' extra") from exc
    rows = _review_rows(database, batch_id)
    if not rows:
        raise ValueError("Unknown or empty review batch")
    output.parent.mkdir(parents=True, exist_ok=True)
    workbook = xlsxwriter.Workbook(str(output), {"constant_memory": True, "strings_to_formulas": False, "strings_to_urls": False})
    try:
        sheet = workbook.add_worksheet("Review Ledger")
        header = workbook.add_format({"bold": True, "font_color": "white", "bg_color": "#17365D",
                                      "text_wrap": True, "valign": "top"})
        wrap = workbook.add_format({"text_wrap": True, "valign": "top"})
        sheet.hide_gridlines(2); sheet.freeze_panes(1, 1); sheet.autofilter(0, 0, len(rows), len(REVIEW_COLUMNS)-1)
        for column, name in enumerate(REVIEW_COLUMNS): sheet.write(0, column, name, header)
        defaults = {"decision": "", "topic": "Needs review", "maturity": "Needs review",
                    "authority": "Needs review", "confidence": "UNKNOWN", "privacy_status": "Needs review",
                    "canonical_status": "UNRESOLVED"}
        for row_number, row in enumerate(rows, start=1):
            (source_id, path, digest, modified_ns, extraction, summary, topic, maturity, authority,
             reason, classification_confidence, review_route, route_reasons,
             relationship_candidates) = row
            value = {column: "" for column in REVIEW_COLUMNS}
            value.update(defaults); value.update({"batch_id": batch_id, "source_id": source_id,
                "source_path": path, "source_sha256": digest, "modified_ns": modified_ns,
                "extraction_status": extraction, "model_summary": summary, "proposed_topic": topic,
                "proposed_maturity": maturity, "proposed_authority": authority, "proposal_reason": reason,
                "classification_confidence": classification_confidence,
                "review_route": review_route, "route_reasons": route_reasons,
                "relationship_candidates": relationship_candidates})
            for column, name in enumerate(REVIEW_COLUMNS):
                _write_review_cell(sheet, row_number, column, value[name], wrap)
        sheet.set_column(0, 1, 18); sheet.set_column(2, 2, 52); sheet.set_column(3, 4, 18)
        sheet.set_column(5, len(REVIEW_COLUMNS)-1, 20)
        last_row = len(rows)
        for name, values in (("decision", sorted(DECISIONS)), ("topic", sorted(TOPICS)),
                             ("maturity", sorted(MATURITIES)), ("authority", sorted(AUTHORITIES)),
                             ("confidence", ["HIGH", "MEDIUM", "LOW", "UNKNOWN"])):
            column = REVIEW_COLUMNS.index(name)
            sheet.data_validation(1, column, last_row, column,
                                  {"validate": "list", "source": values})
        queue_sheet = workbook.add_worksheet("Review Queue")
        queue_sheet.hide_gridlines(2); queue_sheet.freeze_panes(1, 1)
        queue_columns = ("source_path", "model_summary", "proposed_topic", "proposed_maturity",
                         "classification_confidence", "review_route", "route_reasons",
                         "relationship_candidates", "selection_basis", "decision", "review_note", "reviewer")
        for column, name in enumerate(queue_columns):
            queue_sheet.write(0, column, name, header)
        spot_source = next((row[0] for row in rows if row[11] == "SPOT_CHECK_ELIGIBLE"), None)
        queue_rows = [row for row in rows if row[11] != "SPOT_CHECK_ELIGIBLE" or row[0] == spot_source]
        for row_number, row in enumerate(queue_rows, start=1):
            (source_id, path, _digest, _modified_ns, _extraction, summary, topic, maturity,
             _authority, _reason, classification_confidence, review_route, route_reasons,
             relationship_candidates) = row
            selection_basis = ("QUALITY_CONTROL_SAMPLE" if source_id == spot_source and
                               review_route == "SPOT_CHECK_ELIGIBLE" else "EXCEPTION")
            values = (path, summary, topic, maturity, classification_confidence, review_route,
                      route_reasons, relationship_candidates, selection_basis, "", "", "")
            for column, value in enumerate(values):
                _write_review_cell(queue_sheet, row_number, column, value, wrap)
        queue_sheet.autofilter(0, 0, len(queue_rows), len(queue_columns) - 1)
        queue_sheet.set_column(0, 0, 46); queue_sheet.set_column(1, 1, 58)
        queue_sheet.set_column(2, 3, 24); queue_sheet.set_column(4, 4, 14)
        queue_sheet.set_column(5, 8, 28); queue_sheet.set_column(9, 11, 22)
        if queue_rows:
            decision_column = queue_columns.index("decision")
            queue_sheet.data_validation(1, decision_column, len(queue_rows), decision_column,
                                        {"validate": "list", "source": sorted(DECISIONS)})
            route_column = queue_columns.index("review_route")
            queue_sheet.conditional_format(1, route_column, len(queue_rows), route_column,
                {"type": "text", "criteria": "containing", "value": "RECOVERY_REQUIRED",
                 "format": workbook.add_format({"bg_color": "#F4CCCC", "font_color": "#9C0006"})})
            queue_sheet.conditional_format(1, route_column, len(queue_rows), route_column,
                {"type": "text", "criteria": "containing", "value": "MANUAL_REVIEW_REQUIRED",
                 "format": workbook.add_format({"bg_color": "#FFF2CC", "font_color": "#7F6000"})})
            queue_sheet.conditional_format(1, route_column, len(queue_rows), route_column,
                {"type": "text", "criteria": "containing", "value": "SPOT_CHECK_ELIGIBLE",
                 "format": workbook.add_format({"bg_color": "#D9EAD3", "font_color": "#274E13"})})
        summary_sheet = workbook.add_worksheet("Instructions")
        summary_sheet.hide_gridlines(2); summary_sheet.set_column("A:A", 28); summary_sheet.set_column("B:B", 80)
        summary_sheet.write("A1", "Control", header); summary_sheet.write("B1", "Meaning", header)
        instructions = [("Authority", "Model and workbook outputs are candidates only."),
                        ("Start here", "Use Review Queue instead of reading every row in the complete Review Ledger."),
                        ("Routing", "Review RECOVERY_REQUIRED and MANUAL_REVIEW_REQUIRED rows; use SPOT_CHECK_ELIGIBLE only for a small quality-control sample."),
                        ("Review", "Leave decision blank when no human decision is required. Complete decision fields only for selected rows."),
                        ("Research", "NEEDS_RESEARCH requires a precise research question before import."),
                        ("Files", "No source file is moved, renamed, deleted, or published by this workbook.")]
        for index, pair in enumerate(instructions, start=1):
            summary_sheet.write_row(index, 0, pair, wrap)
    finally:
        workbook.close()
    return output


def _route_candidate(extraction_status: str, candidate: dict[str, object]) -> tuple[str, list[str], float]:
    try:
        confidence = float(candidate.get("classification_confidence", 0.0))
    except (TypeError, ValueError) as exc:
        raise ValueError("Classification confidence must be a number") from exc
    if not 0.0 <= confidence <= 1.0:
        raise ValueError("Classification confidence must be between zero and one")

    if extraction_status != "extracted":
        return "RECOVERY_REQUIRED", [f"extraction_status={extraction_status}"], confidence

    reasons: list[str] = []
    if str(candidate.get("classification_abstained", "false")).casefold() == "true":
        reasons.append("classifier abstained or selected the fallback module")
    if confidence < 0.75:
        reasons.append("classification confidence is below 0.75")
    if not str(candidate.get("model_summary", "")).strip():
        reasons.append("summary is empty")
    if str(candidate.get("proposed_maturity", "")).casefold() in {"", "unknown", "ambiguous"}:
        reasons.append("maturity is unresolved")
    risk_flags = candidate.get("risk_flags", [])
    if isinstance(risk_flags, str):
        try:
            risk_flags = json.loads(risk_flags)
        except json.JSONDecodeError as exc:
            raise ValueError("risk_flags must be a JSON array or list") from exc
    if not isinstance(risk_flags, list) or not all(isinstance(flag, str) for flag in risk_flags):
        raise ValueError("risk_flags must be a JSON array or list of strings")
    high_risk_flags = sorted(set(risk_flags) & {
        "payment_card_candidate", "australian_tax_file_number_candidate"
    })
    disclosure_flags = sorted(set(risk_flags) - set(high_risk_flags))
    if high_risk_flags:
        reasons.append("high-risk privacy candidate: " + ", ".join(high_risk_flags))
    if reasons:
        return "MANUAL_REVIEW_REQUIRED", reasons, confidence
    spot_reasons = ["no deterministic review exception matched"]
    if disclosure_flags:
        spot_reasons.append("external disclosure remains blocked: " + ", ".join(disclosure_flags))
    return "SPOT_CHECK_ELIGIBLE", spot_reasons, confidence


def store_candidates(database: sqlite3.Connection, batch_id: str,
                     candidates: list[dict[str, object]], *, commit: bool = True) -> int:
    stored = 0
    for candidate in candidates:
        bound = database.execute(
            "SELECT s.extraction_status FROM review_batch_items i "
            "JOIN review_sources s ON s.source_id=i.source_id "
            "WHERE i.batch_id=? AND i.source_id=?", (batch_id, candidate["source_id"]),
        ).fetchone()
        if not bound:
            raise ValueError("Candidate is not bound to this batch")
        value = {key: str(candidate.get(key, "")) for key in
                 ("source_id", "model_summary", "proposed_topic", "proposed_maturity",
                  "proposed_authority", "proposal_reason")}
        value["model_summary"] = stored_summary(value["model_summary"])  # never document text
        canonical = json.dumps(value, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        cursor = database.execute(
            "INSERT OR IGNORE INTO archive_review_candidates VALUES(?,?,?,?,?,?,?,?)",
            (value["source_id"], batch_id, value["model_summary"], value["proposed_topic"],
             value["proposed_maturity"], value["proposed_authority"], value["proposal_reason"], digest),
        )
        stored += cursor.rowcount
        route, reasons, confidence = _route_candidate(bound[0], candidate)
        route_value = {"source_id": value["source_id"], "batch_id": batch_id,
                       "candidate_sha256": digest, "review_route": route,
                       "route_reasons": reasons, "classification_confidence": confidence}
        route_canonical = json.dumps(route_value, sort_keys=True, separators=(",", ":"))
        route_digest = hashlib.sha256(route_canonical.encode()).hexdigest()
        database.execute(
            "INSERT OR IGNORE INTO archive_review_routes VALUES(?,?,?,?,?,?,?)",
            (value["source_id"], batch_id, route, json.dumps(reasons, separators=(",", ":")),
             confidence, route_digest, _now()),
        )
    if commit:
        database.commit()
    return stored


def store_relationships(database: sqlite3.Connection, batch_id: str,
                        relationships: list[dict[str, object]], *, commit: bool = True) -> int:
    stored = 0
    for relationship in relationships:
        source_id = str(relationship.get("source_id", ""))
        bound = database.execute(
            "SELECT 1 FROM review_batch_items WHERE batch_id=? AND source_id=?",
            (batch_id, source_id),
        ).fetchone()
        if not bound:
            raise ValueError("Relationship source is not bound to this batch")
        relationship_type = str(relationship.get("relationship_type", ""))
        if relationship_type not in RELATIONSHIP_TYPES:
            raise ValueError("Relationship type is invalid")
        related_path = str(relationship.get("related_relative_path", ""))
        related_sha256 = str(relationship.get("related_sha256", ""))
        evidence = str(relationship.get("evidence", ""))
        confidence = float(relationship.get("confidence", 0.0))
        if not related_path or len(related_sha256) != 64 or not evidence:
            raise ValueError("Relationship evidence is incomplete")
        if not 0.0 <= confidence <= 1.0:
            raise ValueError("Relationship confidence is invalid")
        value = {"source_id": source_id, "batch_id": batch_id,
                 "relationship_type": relationship_type,
                 "related_relative_path": related_path,
                 "related_sha256": related_sha256, "confidence": confidence,
                 "evidence": evidence, "authority": "NONE"}
        canonical = json.dumps(value, sort_keys=True, separators=(",", ":"))
        relationship_id = hashlib.sha256(
            ("SOVEREIGN_WORKBENCH_RELATIONSHIP_V1\0" + canonical).encode()
        ).hexdigest()
        cursor = database.execute(
            "INSERT OR IGNORE INTO archive_review_relationships VALUES(?,?,?,?,?,?,?,?,?,?)",
            (relationship_id, source_id, batch_id, relationship_type, related_path,
             related_sha256, confidence, evidence, "NONE", _now()),
        )
        stored += cursor.rowcount
    if commit:
        database.commit()
    return stored


def relationship_counts(database: sqlite3.Connection) -> dict[str, int]:
    result = {relationship_type: 0 for relationship_type in RELATIONSHIP_TYPES}
    for relationship_type, count in database.execute(
        "SELECT relationship_type,COUNT(*) FROM archive_review_relationships "
        "GROUP BY relationship_type"
    ):
        result[relationship_type] = count
    return result


# Provisional limits for one review CSV. A single field is also limited by Python's CSV
# parser, to 131,072 characters.
REVIEW_CSV_FILE_BYTES = 8 * MIB
REVIEW_CSV_RECORD_BYTES = MIB
REVIEW_CSV_ROWS = 5_000
REVIEW_CSV_STORED_BYTES = 7 * MIB  # the values written, not the growth of the database files
REVIEW_CSV_PROBLEMS = 100
SHOWN_CHARACTERS = 300

CONFIDENCES = ("HIGH", "MEDIUM", "LOW", "UNKNOWN")
_CONTROLLED_FIELDS = (("decision", DECISIONS), ("topic", TOPICS), ("maturity", MATURITIES),
                      ("authority", AUTHORITIES), ("confidence", set(CONFIDENCES)))


def review_row_problems(row: dict[str, str]) -> list[str]:
    """Return every content problem in one review row, each naming the field and the fix."""
    problems = []
    for field, allowed in _CONTROLLED_FIELDS:
        if row.get(field, "") not in allowed:
            hint = (" (use NEEDS_RESEARCH, the stored name of the screen's NEEDS RESEARCH choice)"
                    if field == "decision" and row.get(field, "").strip().upper() == "RESEARCH" else "")
            problems.append(f"{field} {_shorten(row.get(field, ''))!r} is not one of: "
                            + ", ".join(sorted(allowed)) + hint)
    if not row.get("reviewer", "").strip():
        problems.append("reviewer is required")
    if not row.get("review_note", "").strip():
        problems.append("review_note is required")
    if row.get("decision") == "NEEDS_RESEARCH" and not row.get("research_question", "").strip():
        problems.append("NEEDS_RESEARCH requires a research question")
    return problems


def _shorten(value: str) -> str:
    if len(value) <= SHOWN_CHARACTERS:
        return value
    return f"{value[:SHOWN_CHARACTERS]}... ({len(value)} characters)"


def _check_review_columns(columns: tuple[str, ...]) -> None:
    if columns == REVIEW_COLUMNS:
        return
    missing = [name for name in REVIEW_COLUMNS if name not in columns]
    extra = [name for name in columns if name not in REVIEW_COLUMNS]
    detail = []
    if missing:
        detail.append("missing: " + ", ".join(missing))
    if extra:
        shown = [_shorten(name) for name in extra[:len(REVIEW_COLUMNS)]]
        if len(extra) > len(shown):
            shown.append(f"and {len(extra) - len(shown)} more")
        detail.append("unexpected: " + ", ".join(shown))
    if not detail:
        detail.append("columns are out of order")
    if len(columns) > len(REVIEW_COLUMNS):
        detail.append(f"row 1 has {len(columns)} fields, over the limit of {len(REVIEW_COLUMNS)} fields")
    raise ValueError("Review CSV columns do not match the frozen contract (" + "; ".join(detail) + ")")


def read_review_csv(path: Path) -> list[dict[str, str | None]]:
    """Read and parse a review CSV within its limits, without needing a database.

    Rows are numbered as records, with the header as row 1. Blank lines between records are
    skipped and not counted. A row with too few fields gets None for the missing ones and is
    reported with the other problems by import_review_rows.
    """
    return parse_review_csv(read_review_csv_bytes(path))


def read_review_csv_bytes(path: Path) -> bytes:
    return read_import(path, REVIEW_CSV_FILE_BYTES, "Review CSV")


def parse_review_csv(data: bytes) -> list[dict[str, str | None]]:
    """Parse the bytes of a review CSV; see read_review_csv."""
    lines = RecordLines(data, REVIEW_CSV_RECORD_BYTES)
    reader = csv.reader(lines)
    rows: list[dict[str, str | None]] = []
    number = 1
    try:
        _check_review_columns(tuple(next(reader, ())))
        while True:
            number = len(rows) + 2
            lines.used = 0
            fields = next(reader, None)
            if fields is None:
                return rows
            if not fields:
                continue
            if len(rows) == REVIEW_CSV_ROWS:
                raise ValueError(f"Review CSV has more than {REVIEW_CSV_ROWS} rows; nothing was imported")
            if len(fields) > len(REVIEW_COLUMNS):
                raise ValueError(f"Review CSV row {number} has {len(fields)} fields; the limit is "
                                 f"{len(REVIEW_COLUMNS)} fields. Nothing was imported")
            fields += [None] * (len(REVIEW_COLUMNS) - len(fields))
            rows.append(dict(zip(REVIEW_COLUMNS, fields, strict=True)))
    except UnicodeDecodeError as error:
        # Text is decoded in blocks, so the parser's position does not name the row.
        raise ValueError("Review CSV is not valid UTF-8 text; nothing was imported") from error
    except RecordTooLarge as error:
        raise ValueError(f"Review CSV row {number}: {error}; nothing was imported") from error
    except csv.Error as error:
        raise ValueError(f"Review CSV row {number} could not be parsed: {error}; nothing was imported") from error


@contextmanager
def _database_row(line: int):
    """Note the row on a database error, keeping the error's type and SQLite code."""
    try:
        yield
    except sqlite3.Error as error:
        error.add_note(f"row {line}")
        raise


def import_review_csv(database: sqlite3.Connection, path: Path, signature: Path | None = None) -> int:
    """Import all decided rows, or none. Problems in the file are reported together."""
    data = read_review_csv_bytes(path)
    signed = signed_imports.read_envelope(signature, data) if signature else None
    return import_review_rows(database, parse_review_csv(data), signed)


def review_subject(rows: list[dict[str, str | None]]) -> str:
    """The frozen subject a reviewer signs: every source of the batches as the file lists them."""
    return signed_imports.batches_subject({
        (row["batch_id"] or "", row["source_id"] or "", row["source_path"] or "", row["source_sha256"] or "")
        for row in rows})


def _verify_review_signature(database: sqlite3.Connection, rows: list[dict[str, str | None]],
                             signed: SignedFile | None) -> str | None:
    batches = {row["batch_id"] for row in rows}
    # The path is compared as the export wrote it.
    members = {(member[0], member[1], _spreadsheet_cell(member[2]), member[3])
               for batch in batches for member in database.execute(
        "SELECT i.batch_id,i.source_id,s.relative_path,s.source_sha256 FROM review_batch_items i "
        "JOIN review_sources s ON s.source_id=i.source_id WHERE i.batch_id=?", (batch,))}
    reviewers = {row["reviewer"].strip() for row in rows if row["decision"].strip()}
    return signed_imports.verify(database, signed, purpose=signed_imports.REVIEW, reviewers=reviewers,
                                 subject=signed_imports.batches_subject(members))


def import_review_rows(database: sqlite3.Connection, rows: list[dict[str, str | None]],
                       signed: SignedFile | None = None) -> int:
    """Import rows from parse_review_csv in one transaction of its own, or import nothing.

    ``signed`` is required once the database has enrolled a reviewer. It must cover the bytes
    the rows were parsed from.
    """
    if database.in_transaction:
        raise RuntimeError("Review CSV import refused: the connection is already in a transaction")
    problems: list[str] = []
    total = 0

    def report(problem: str) -> None:
        nonlocal total
        total += 1
        if len(problems) < REVIEW_CSV_PROBLEMS:
            problems.append(problem)

    seen: dict[str, int] = {}
    for line, row in enumerate(rows, start=2):
        source_id = row["source_id"] or ""
        source = _shorten(row["source_path"] or source_id)
        if (row["decision"] or "").strip():
            if source_id in seen:
                report(f"row {line}: source {source} already "
                       f"has a decision on row {seen[source_id]}; one decision per source per import")
            seen.setdefault(source_id, line)
        label = f"row {line} ({source or 'unknown source'})"
        try:
            with _database_row(line):
                _validate_review_source_identity(database, row)
        except ValueError:
            report(f"{label}: source identity does not match the batch "
                   "(batch_id, source_id or source_sha256 was changed)")
        if None in row.values():
            report(f"{label}: row has the wrong number of fields")
            continue
        if row["decision"].strip():
            for problem in review_row_problems(row):
                report(f"{label}: {problem}")
    if problems:
        message = (f"Review CSV has {total} problem(s); nothing was imported:\n- " + "\n- ".join(problems))
        if total > len(problems):
            message += f"\n(only the first {len(problems)} are listed)"
        raise ValueError(message)
    imported = stored = 0
    try:
        database.execute("BEGIN IMMEDIATE")
        envelope = _verify_review_signature(database, rows, signed)
        for line, row in enumerate(rows, start=2):
            with _database_row(line):
                _validate_review_source_identity(database, row)
                if not row["decision"].strip():
                    continue
                values = _review_decision_values(database, row)
            # Every value is text. Rows that turn out to be stored already count too.
            stored += sum(len(value.encode("utf-8")) for value in values)
            if stored > REVIEW_CSV_STORED_BYTES:
                raise ValueError(f"Review CSV row {line} would take the stored decisions over "
                                 f"{REVIEW_CSV_STORED_BYTES // MIB} MiB ({REVIEW_CSV_STORED_BYTES} bytes); "
                                 "nothing was imported")
            if envelope:
                try:
                    signed_imports.check_order(database, signed, values[0], values[-1], database.execute(
                        "SELECT decision_id,decided_at FROM archive_review_decisions WHERE source_id=? "
                        f"ORDER BY {LATEST_DECISION_ORDER} LIMIT 1", (values[1],)).fetchone())
                except ValueError as error:
                    raise ValueError(f"Review CSV row {line}: {error}; nothing was imported") from None
            with _database_row(line):
                imported += _insert_review_decision(database, values)
                if envelope:
                    database.execute("INSERT OR IGNORE INTO archive_signed_decisions VALUES(?,?)",
                                     (values[0], envelope))
        database.commit()
        # On a connection opened with autocommit=True, commit() and rollback() do nothing.
        if database.in_transaction:
            database.execute("COMMIT")
        return imported
    except BaseException:  # an interruption must not leave part of the import open
        database.rollback()
        if database.in_transaction:
            database.execute("ROLLBACK")
        raise


def _validate_review_source_identity(database: sqlite3.Connection,
                                     row: dict[str, str]) -> None:
    bound = database.execute(
        "SELECT s.source_sha256 FROM review_batch_items i JOIN review_sources s ON s.source_id=i.source_id "
        "WHERE i.batch_id=? AND i.source_id=?", (row["batch_id"], row["source_id"]),
    ).fetchone()
    if not bound or bound[0] != row["source_sha256"]:
        raise ValueError("Review row source identity mismatch")


def record_review_decision(database: sqlite3.Connection, row: dict[str, str], *,
                           commit: bool = True) -> int:
    """Append one non-executing, hash-bound human decision to the frozen ledger."""
    inserted = _insert_review_decision(database, _review_decision_values(database, row))
    if commit:
        database.commit()
    return inserted


def review_decision_id(row: dict[str, str]) -> str:
    canonical = json.dumps({key: row[key] for key in REVIEW_COLUMNS},
                           sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(
        ("SOVEREIGN_WORKBENCH_ARCHIVE_REVIEW_V1\0" + canonical).encode()
    ).hexdigest()


def _review_decision_values(database: sqlite3.Connection, row: dict[str, str]) -> tuple[str, ...]:
    """Check one decision and return the exact values to store, in column order."""
    if set(row) != set(REVIEW_COLUMNS):
        raise ValueError("Review decision fields do not match the frozen contract")
    _validate_review_source_identity(database, row)
    if (row["decision"] not in DECISIONS or row["topic"] not in TOPICS
            or row["maturity"] not in MATURITIES or row["authority"] not in AUTHORITIES):
        raise ValueError("Review row contains an invalid controlled value")
    if row["confidence"] not in {"HIGH", "MEDIUM", "LOW", "UNKNOWN"}:
        raise ValueError("Review confidence is invalid")
    if not row["reviewer"].strip() or not row["review_note"].strip():
        raise ValueError("Reviewer and review_note are required")
    if row["decision"] == "NEEDS_RESEARCH" and not row["research_question"].strip():
        raise ValueError("NEEDS_RESEARCH requires a research question")
    return (review_decision_id(row), row["source_id"], row["batch_id"], row["decision"], row["topic"],
            row["maturity"], row["authority"], row["confidence"], row["privacy_status"],
            row["canonical_status"], row["review_note"], row["supersedes"], row["replaced_by"],
            row["research_question"], row["reviewer"].strip(), _now())


def _insert_review_decision(database: sqlite3.Connection, values: tuple[str, ...]) -> int:
    return database.execute(
        "INSERT OR IGNORE INTO archive_review_decisions("
        "decision_id,source_id,batch_id,decision,topic,maturity,authority,confidence,privacy_status,"
        "canonical_status,review_note,supersedes,replaced_by,research_question,reviewer,decided_at"
        ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        values,
    ).rowcount


def _research_ticket(decision_id: str, source_id: str, source_sha256: str, topic: str,
                     question: str, privacy: str, note: str) -> dict[str, object]:
    ticket = {"contract_version": "sovereign.workbench.research-ticket.v1",
              "ticket_id": f"RQ-{decision_id[:16]}", "source_id": source_id,
              "source_sha256": source_sha256, "module_id": topic, "question": question,
              "review_context": note, "privacy_status": privacy, "status": "DRAFT",
              "authority": "NONE",
              "requested_output": {"primary_sources": True, "contradictory_evidence": True,
                                   "uncertainty": True, "direct_source_urls": True}}
    canonical = json.dumps(ticket, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    ticket["ticket_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return ticket


def export_research_tickets(database: sqlite3.Connection, output: Path) -> int:
    if output.exists():
        raise ValueError("Research-ticket export already exists")
    rows = database.execute(
        "SELECT d.decision_id,d.source_id,s.source_sha256,d.topic,d.research_question,"
        "d.privacy_status,d.review_note FROM archive_review_decisions d "
        "JOIN review_sources s ON s.source_id=d.source_id "
        "WHERE d.decision='NEEDS_RESEARCH' ORDER BY d.decision_id"
    ).fetchall()
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8", newline="\n") as stream:
        for decision_id, source_id, source_sha256, topic, question, privacy, note in rows:
            ticket = _research_ticket(decision_id, source_id, source_sha256, topic, question,
                                      privacy, note)
            stream.write(json.dumps(ticket, ensure_ascii=False, sort_keys=True) + "\n")
    return len(rows)


RESEARCH_RETURN_FIELDS = {
    "contract_version", "ticket_id", "ticket_sha256", "source_id", "source_sha256",
    "question", "provider", "model", "completed_at", "findings", "citations",
    "contradictory_evidence", "uncertainties", "authority", "return_sha256",
}


def _expected_ticket(database: sqlite3.Connection, ticket_id: str) -> dict[str, object]:
    if not ticket_id.startswith("RQ-") or len(ticket_id) != 19:
        raise ValueError("Research return ticket identifier is invalid")
    prefix = ticket_id[3:]
    rows = database.execute(
        "SELECT d.decision_id,d.source_id,s.source_sha256,d.topic,d.research_question,"
        "d.privacy_status,d.review_note FROM archive_review_decisions d "
        "JOIN review_sources s ON s.source_id=d.source_id "
        "WHERE d.decision='NEEDS_RESEARCH' AND d.decision_id LIKE ?",
        (prefix + "%",),
    ).fetchall()
    if len(rows) != 1:
        raise ValueError("Research return does not resolve to exactly one reviewed ticket")
    return _research_ticket(*rows[0])


# Provisional limits from design contract v0.2. The first group is checked before the database is opened.
RESEARCH_FILE_BYTES = 8 * MIB
RESEARCH_LINE_BYTES = MIB  # with the line's own ending, and for blank lines too
RESEARCH_LINES = 1_000  # that are not blank
RESEARCH_LINE_DEPTH = 16
RESEARCH_LINE_VALUES = 20_000
RESEARCH_STRING_BYTES = 256 * 1024
RESEARCH_LIST_ITEMS = 1_000
RESEARCH_STORED_BYTES = 16 * MIB  # for the whole file

RESEARCH_TEXT_FIELDS = ("ticket_id", "ticket_sha256", "source_id", "source_sha256", "question",
                        "provider", "model", "completed_at", "return_sha256")
RESEARCH_LIST_FIELDS = ("findings", "citations", "contradictory_evidence", "uncertainties")

# One physical line with its ending: LF, CRLF or CR, as Python's text files split them. Other
# separators, such as U+2028, are text. Nothing here backtracks.
_PHYSICAL_LINE = re.compile(rb"[^\r\n]*+(?:\r\n?+|\n)|[^\r\n]++")


def read_research_returns(path: Path) -> list[tuple[int, bytes]]:
    """Read the lines that are not blank, with their line numbers, without opening the database.

    The limits on the file and on each line are checked here, before any JSON is parsed.
    """
    data = read_import(path, RESEARCH_FILE_BYTES, "Research returns")
    lines: list[tuple[int, bytes]] = []
    for number, found in enumerate(_PHYSICAL_LINE.finditer(data), start=1):
        if found.end() - found.start() > RESEARCH_LINE_BYTES:
            raise ValueError(f"Research return line {number} is over {RESEARCH_LINE_BYTES // MIB} MiB "
                             f"({RESEARCH_LINE_BYTES} bytes)")
        line = found[0]
        try:
            if not line.decode("utf-8").strip():
                continue
        except UnicodeDecodeError as error:
            raise ValueError(f"Research return line {number} is not valid UTF-8 text") from error
        if len(lines) == RESEARCH_LINES:
            raise ValueError(f"Research return line {number} is over the limit of {RESEARCH_LINES} lines "
                             "that are not blank")
        with _research_line(number):
            scan_json(line, max_depth=RESEARCH_LINE_DEPTH, max_values=RESEARCH_LINE_VALUES,
                      max_string=RESEARCH_STRING_BYTES)
        lines.append((number, line))
    return lines


@contextmanager
def _research_line(number: int):
    """Name the line in an error. A database error keeps its type and SQLite code."""
    try:
        yield
    except json.JSONDecodeError as error:
        raise ValueError(f"Research return line {number} is not valid JSON") from error
    except ValueError as error:
        raise ValueError(f"Research return line {number}: {error}") from error
    except sqlite3.Error as error:
        error.add_note(f"line {number}")
        raise


def _research_return_row(database: sqlite3.Connection, line: bytes) -> tuple[str, ...]:
    """Check one return against its ticket, and give the row to store."""
    value = json.loads(line.decode("utf-8"))
    if not isinstance(value, dict) or set(value) != RESEARCH_RETURN_FIELDS:
        raise ValueError("Research return fields do not match the frozen contract")
    if value["contract_version"] != "sovereign.workbench.research-evidence-return.v1":
        raise ValueError("Unsupported research evidence return contract")
    if value["authority"] != "NONE":
        raise ValueError("Research evidence returns must have no authority")
    for field in RESEARCH_TEXT_FIELDS:
        if not isinstance(value[field], str) or not value[field].strip():
            raise ValueError(f"Research return {field} must be non-empty text")
    for field in RESEARCH_LIST_FIELDS:
        if not isinstance(value[field], list):
            raise ValueError(f"Research return {field} must be a list")
    for field in RESEARCH_LIST_FIELDS:
        if len(value[field]) > RESEARCH_LIST_ITEMS:
            raise ValueError(f"Research return {field} has more than {RESEARCH_LIST_ITEMS} items")
    expected = _expected_ticket(database, value["ticket_id"])
    for field in ("ticket_id", "ticket_sha256", "source_id", "source_sha256", "question"):
        if value[field] != expected[field]:
            raise ValueError(f"Research return {field} does not match its frozen ticket")
    hash_input = {key: value[key] for key in RESEARCH_RETURN_FIELDS - {"return_sha256"}}
    canonical = json.dumps(hash_input, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    calculated = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if value["return_sha256"] != calculated:
        raise ValueError("Research return package hash is invalid")
    return (f"RR-{calculated[:24]}", value["ticket_id"], value["ticket_sha256"], value["source_id"],
            value["source_sha256"], value["question"], value["provider"], value["model"], value["completed_at"],
            *(json.dumps(value[field], ensure_ascii=False, sort_keys=True) for field in RESEARCH_LIST_FIELDS),
            calculated, "NONE", _now())


def _require_no_transaction(database: sqlite3.Connection) -> None:
    if database.in_transaction:
        raise RuntimeError("Research-return import refused: the connection is already in a transaction")


def import_research_evidence_returns(database: sqlite3.Connection, input_path: Path) -> int:
    """Append hash-bound provider evidence; never changes review or operational authority."""
    _require_no_transaction(database)
    return import_research_lines(database, read_research_returns(input_path))


def import_research_lines(database: sqlite3.Connection, lines: list[tuple[int, bytes]]) -> int:
    """Import lines from read_research_returns in one transaction of its own, or import nothing.

    If the commit fails, the error's ``failed_commit`` holds what is needed to find out what was saved:
    each row with whether it was stored before this import, the number of new rows, and whether
    the transaction was still open, in which case nothing was committed. If the rollback fails as
    well, the error has ``rollback_failed`` and a note that says why.
    """
    _require_no_transaction(database)
    imported = stored = 0
    batch: dict[str, tuple[tuple[str, ...], bool]] = {}
    try:
        database.execute("BEGIN IMMEDIATE")
        for number, line in lines:
            with _research_line(number):
                row = _research_return_row(database, line)
                # Every value is text. Rows that turn out to be stored already count too.
                stored += sum(len(value.encode("utf-8")) for value in row)
                if stored > RESEARCH_STORED_BYTES:
                    raise ValueError(f"the stored returns would be over {RESEARCH_STORED_BYTES // MIB} MiB "
                                     f"({RESEARCH_STORED_BYTES} bytes)")
                new = database.execute("INSERT OR IGNORE INTO archive_research_evidence_returns "
                                       "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row).rowcount
            imported += new
            # A return repeated in this file is judged by its first line, which may have stored it.
            batch.setdefault(row[0], (row, not new))
        try:
            database.commit()
            # On a connection opened with autocommit=True, commit() and rollback() do nothing.
            if database.in_transaction:
                database.execute("COMMIT")
        except sqlite3.Error as error:
            error.failed_commit = (list(batch.values()), imported, database.in_transaction)
            raise
        return imported
    except BaseException as error:  # an interruption must not leave part of the import open
        try:
            database.rollback()
            if database.in_transaction:
                database.execute("ROLLBACK")
        except sqlite3.Error as failure:  # report the first error, which says what went wrong
            error.rollback_failed = True
            error.add_note(f"the rollback also failed: {failure}")
        raise


def research_returns_are_stored(state_db: Path, batch: list[tuple[tuple[str, ...], bool]]) -> bool:
    """Whether one fresh read-only connection finds every row, exactly, at one moment.

    Only a row that was stored before the import may differ, and only in its import time, the last
    column. If the database cannot be opened read-only this fails, with no other way in.
    """
    location = Path(state_db).absolute().as_posix()
    uri = "file://" + ("" if location.startswith("/") else "/") + quote(location, safe="/:") + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as database:
        database.execute("BEGIN")  # so that every read sees the same snapshot
        for row, repeat in batch:
            found = database.execute("SELECT * FROM archive_research_evidence_returns WHERE return_id=?",
                                     row[:1]).fetchone()
            if found is None or (found[:-1] != row[:-1] if repeat else found != row):
                return False
    return True


DATASET_ALLOCATION_FILE_BYTES = 8 * MIB
DATASET_ALLOCATION_LINE_BYTES = 64 * 1024
DATASET_ALLOCATION_NONBLANK_LINES = 10_000
DATASET_ALLOCATION_MAX_DEPTH = 2
DATASET_ALLOCATION_MAX_VALUES = 32
DATASET_ALLOCATION_STORED_BYTES = 6 * MIB
DATASET_ALLOCATION_FIELDS = {
    "contract_version", "source_id", "source_sha256", "source_family_id", "allocation",
    "behavior_category", "reviewer", "reason", "allocation_sha256",
}


def _trusted_splits(database):
    # Declared family IDs may add constraints but cannot split a derived family.
    from .family_audit import audit_family_lineage
    families = audit_family_lineage(database)["families"]
    lineage = {source: group["family_id"] for group in families for source in group["source_ids"]}
    splits = {}
    def check(source, allocation):
        if allocation in {"TRAIN_ELIGIBLE", "HELD_OUT_LOCKED"}:
            family = lineage.get(source)
            if not family or splits.setdefault(family, allocation) != allocation:
                raise ValueError("A derived source family cannot cross the train and held-out boundary")
    for source, allocation in database.execute("SELECT source_id,allocation FROM archive_dataset_allocations"):
        check(source, allocation)
    return check


def _check_allocation_nesting(line: bytes, number: int) -> None:
    """Check container depth only. Leave syntax errors to json.loads."""
    depth = 0
    quoted = False
    characters = iter(line)
    for byte in characters:
        if quoted:
            if byte == ord("\\"):
                next(characters, None)  # Skip an escaped quote or backslash too.
            elif byte == ord('"'):
                quoted = False
        elif byte == ord('"'):
            quoted = True
        elif byte in b"[{":
            depth += 1
            if depth > DATASET_ALLOCATION_MAX_DEPTH:
                raise ValueError(
                    f"archive-dataset-allocate: physical line {number} exceeds the "
                    f"JSON nesting limit of {DATASET_ALLOCATION_MAX_DEPTH} levels"
                )
        elif byte in b"]}" and depth:
            depth -= 1


# Skip keys and closing delimiters. Match each string or bare scalar as one
# token, including the non-finite numbers accepted by Python's json.loads.
_ALLOCATION_VALUE_TOKEN = re.compile(
    rb'"[^"\\]*+(?:\\.[^"\\]*+)*+"(?P<key>[ \t]*+:)?+'
    rb'|[\[{]'
    rb'|(?:true|false|null|NaN|-?Infinity|-?\d++(?:\.\d++)?+(?:[eE][+-]?\d++)?+)(?=[\s,\]}]|\Z)'
    rb'|(?P<unknown>[^\s,\]}:])'
)


def _check_allocation_values(line: bytes, number: int) -> None:
    """Count values without building them or diagnosing malformed JSON."""
    values = 0
    for token in _ALLOCATION_VALUE_TOKEN.finditer(line):
        if token.lastgroup == "unknown":
            return  # Leave unrecognized text, including unterminated strings, to json.loads.
        if token.lastgroup == "key":
            continue
        values += 1
        if values > DATASET_ALLOCATION_MAX_VALUES:
            raise ValueError(
                f"archive-dataset-allocate: physical line {number} exceeds the "
                f"limit of {DATASET_ALLOCATION_MAX_VALUES} JSON values"
            )


def read_dataset_allocations(path: Path) -> bytes:
    data = read_import(path, DATASET_ALLOCATION_FILE_BYTES, "archive-dataset-allocate")
    # End offsets include the original terminator. EOF also checks a final partial line.
    start = 0
    endings = re.compile(rb"\r\n?|\n|\Z")
    for number, boundary in enumerate(endings.finditer(data), start=1):
        if boundary.end() - start > DATASET_ALLOCATION_LINE_BYTES:
            raise ValueError(
                f"archive-dataset-allocate: physical line {number} exceeds the "
                f"{DATASET_ALLOCATION_LINE_BYTES // 1024} KiB line limit"
            )
        start = boundary.end()

    # Finish both raw byte checks before decoding. Use the same physical boundaries
    # so decoding cannot read ahead past the first excess non-blank line.
    nonblank = 0
    start = 0
    for number, boundary in enumerate(endings.finditer(data), start=1):
        try:
            line = data[start:boundary.start()].decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError(
                f"archive-dataset-allocate: invalid UTF-8 on physical line {number}"
            ) from None
        start = boundary.end()
        if not line.strip():
            continue
        nonblank += 1
        if nonblank > DATASET_ALLOCATION_NONBLANK_LINES:
            raise ValueError(
                f"archive-dataset-allocate: physical line {number} exceeds the limit of "
                f"{DATASET_ALLOCATION_NONBLANK_LINES:,} non-blank lines"
            )

    # Complete nesting checks across the whole file before counting any values.
    for check in (_check_allocation_nesting, _check_allocation_values):
        start = 0
        for number, boundary in enumerate(endings.finditer(data), start=1):
            if boundary.start() > start:
                check(data[start:boundary.start()], number)
            start = boundary.end()
    return data


def import_dataset_allocations(database: sqlite3.Connection, input_path: Path,
                               signature: Path | None = None) -> int:
    data = read_dataset_allocations(input_path)
    return import_dataset_allocation_bytes(
        database, data, signed_imports.read_envelope(signature, data) if signature else None)


def allocated_sources(data: bytes) -> list[str]:
    """The sources named in the bytes from read_dataset_allocations, before other checks."""
    values = [json.loads(line) for line in io.StringIO(data.decode("utf-8"), newline=None) if line.strip()]
    if not all(isinstance(value, dict) and isinstance(value.get("source_id"), str) for value in values):
        raise ValueError("Dataset allocation fields do not match the frozen contract")
    return [value["source_id"] for value in values]


def _record_signed_allocations(database: sqlite3.Connection, bound: list[tuple[str, ...]],
                               signed: SignedFile | None) -> None:
    """Tie each allocation to the signed decision it rests on, which must still be the latest."""
    if signed is None and not signed_imports.signatures_required(database):
        return
    trusted = signed_imports.signed_decisions(database)
    decisions = {}
    for row in bound:
        decisions[row[1]] = database.execute(
            f"SELECT decision_id FROM archive_review_decisions WHERE source_id=? "
            f"ORDER BY {LATEST_DECISION_ORDER} LIMIT 1", (row[1],)).fetchone()[0]
    envelope = signed_imports.verify(
        database, signed, purpose=signed_imports.ALLOCATION, reviewers={row[6] for row in bound},
        subject=signed_imports.decisions_subject(decisions))
    if not trusted.issuperset(decisions.values()):
        raise ValueError("An allocation rests on a review decision that no trusted reviewer signed")
    database.executemany("INSERT OR IGNORE INTO archive_signed_allocations VALUES(?,?,?)",
                         [(row[0], decisions[row[1]], envelope) for row in bound])


def import_dataset_allocation_bytes(database: sqlite3.Connection, data: bytes,
                                    signed: SignedFile | None = None) -> int:
    """Append human allocations atomically without granting training execution authority.

    ``signed`` is required once the database has enrolled a reviewer. It must cover ``data``.
    """
    command = "archive-dataset-allocate"
    if database.in_transaction:
        raise ValueError(f"{command}: the connection is already in a transaction")

    imported = stored = 0
    line_number = None
    committing = False
    try:
        database.execute("BEGIN")
        check_split = _trusted_splits(database)
        rows = []
        with io.TextIOWrapper(io.BytesIO(data), encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, start=1):
                if not line.strip():
                    continue
                value = json.loads(line)
                bound = _allocation_bindings(database, value, check_split)
                # Charge attempts, including rows SQLite will ignore. Never regenerate
                # the timestamp or reformat a field between accounting and binding.
                stored += sum(len(field.encode("utf-8")) for field in bound)
                if stored > DATASET_ALLOCATION_STORED_BYTES:
                    raise ValueError(
                        f"stored allocations exceed {DATASET_ALLOCATION_STORED_BYTES // MIB} MiB "
                        f"({DATASET_ALLOCATION_STORED_BYTES} bytes)"
                    )
                try:
                    cursor = database.execute(
                        "INSERT OR IGNORE INTO archive_dataset_allocations VALUES(?,?,?,?,?,?,?,?,?,?)",
                        bound,
                    )
                except sqlite3.IntegrityError as exc:
                    raise ValueError("A source already has a different immutable dataset allocation") from exc
                imported += cursor.rowcount
                rows.append(bound)

        line_number = None
        _record_signed_allocations(database, rows, signed)
        committing = True
        database.execute("COMMIT")
    except BaseException as exc:
        # Explicit SQL also works when Python's connection autocommit is enabled.
        active = database.in_transaction
        if active:
            database.execute("ROLLBACK")
        if isinstance(exc, json.JSONDecodeError) and line_number is not None:
            reason = "invalid JSON"
        elif isinstance(exc, sqlite3.Error):
            reason = "SQLite error during COMMIT" if committing else "SQLite database error"
        elif isinstance(exc, UnicodeError):
            reason = "invalid Unicode"
        elif isinstance(exc, ValueError):
            reason = str(exc)
        else:
            raise  # In particular, propagate interruption after rollback.

        location = f" physical line {line_number}:" if line_number is not None else ""
        # A COMMIT error with no active transaction does not establish non-commit.
        outcome = ". Nothing was imported" if not committing or active else ""
        raise ValueError(f"{command}:{location} {reason}{outcome}") from exc
    return imported


def _allocation_bindings(database: sqlite3.Connection, value, check_split) -> tuple[str, ...]:
    if not isinstance(value, dict) or set(value) != DATASET_ALLOCATION_FIELDS:
        raise ValueError("Dataset allocation fields do not match the frozen contract")
    if value["contract_version"] != "sovereign.workbench.dataset-allocation.v1":
        raise ValueError("Unsupported dataset allocation contract")
    for field in ("source_id", "source_sha256", "source_family_id", "allocation",
                  "behavior_category", "reviewer", "reason", "allocation_sha256"):
        if not isinstance(value[field], str) or not value[field].strip():
            raise ValueError(f"Dataset allocation {field} must be non-empty text")
    if value["allocation"] not in DATASET_ALLOCATIONS:
        raise ValueError("Dataset allocation has an invalid controlled value")
    if value["behavior_category"] not in BEHAVIOR_CATEGORIES:
        raise ValueError("Dataset allocation behavior category is invalid")
    source = database.execute(
        "SELECT source_sha256 FROM review_sources WHERE source_id=?", (value["source_id"],)
    ).fetchone()
    if not source or source[0] != value["source_sha256"]:
        raise ValueError("Dataset allocation source identity mismatch")
    latest = database.execute(
        "SELECT decision,privacy_status,canonical_status FROM archive_review_decisions "
        "WHERE source_id=? ORDER BY decided_at DESC,decision_id DESC LIMIT 1",
        (value["source_id"],),
    ).fetchone()
    if not latest:
        raise ValueError("Dataset allocation requires a human review decision")
    if value["allocation"] in {"TRAIN_ELIGIBLE", "HELD_OUT_LOCKED"}:
        if latest[1] != "Reviewed":
            raise ValueError("Training and held-out allocations require a privacy-reviewed source")
    check_split(value["source_id"], value["allocation"])
    family_splits = database.execute(
        "SELECT DISTINCT allocation FROM archive_dataset_allocations WHERE source_family_id=? "
        "AND allocation IN ('TRAIN_ELIGIBLE','HELD_OUT_LOCKED')",
        (value["source_family_id"],),
    ).fetchall()
    desired = value["allocation"]
    if family_splits and desired in {"TRAIN_ELIGIBLE", "HELD_OUT_LOCKED"}:
        if any(row[0] != desired for row in family_splits):
            raise ValueError("A source family cannot cross the train and held-out boundary")
    hash_input = {key: value[key] for key in sorted(DATASET_ALLOCATION_FIELDS - {"allocation_sha256"})}
    canonical = json.dumps(hash_input, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"))
    calculated = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if value["allocation_sha256"] != calculated:
        raise ValueError("Dataset allocation hash is invalid")
    allocation_id = f"DA-{calculated[:24]}"
    return (allocation_id, value["source_id"], value["source_sha256"],
            value["source_family_id"], desired, value["behavior_category"],
            value["reviewer"].strip(), value["reason"].strip(), calculated, _now())


def export_staging_manifest(database: sqlite3.Connection, output: Path) -> dict[str, object]:
    if output.exists():
        raise ValueError("Staging manifest already exists")
    rows = database.execute(
        "WITH ranked AS (SELECT d.*,ROW_NUMBER() OVER (PARTITION BY d.source_id "
        f"ORDER BY {LATEST_DECISION_ORDER}) AS decision_rank FROM archive_review_decisions d) "
        "SELECT d.decision_id,s.root,s.relative_path,s.source_sha256,d.topic,d.maturity "
        "FROM ranked d JOIN review_sources s ON s.source_id=d.source_id "
        "WHERE d.decision_rank=1 AND d.decision='APPROVE' ORDER BY d.decision_id"
    ).fetchall()
    if signed_imports.signatures_required(database):
        if not {row[0] for row in rows} <= signed_imports.signed_decisions(database):
            raise ValueError("A staging manifest requires a trusted signature on every approved decision")
    items = [{"decision_id": decision_id, "source_path": str(Path(root) / relative_path),
              "source_sha256": digest, "proposed_relative_target": str(Path(topic) / maturity / relative_path),
              "operation": "copy", "status": "PROPOSED", "authority_required": "filesystem.write"}
             for decision_id, root, relative_path, digest, topic, maturity in rows]
    value = {"contract_version": "sovereign.workbench.staging-manifest.v1", "authority": "none",
             "execution_authorized": False, "items": items}
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    value["manifest_sha256"] = hashlib.sha256(canonical.encode()).hexdigest()
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    return value


def export_training_split(database: sqlite3.Connection, train: Path, evaluation: Path) -> dict[str, object]:
    if train.exists() or evaluation.exists():
        raise ValueError("Training or evaluation export already exists")
    rows = database.execute(
        "WITH ranked_decisions AS ("
        "SELECT d.*,ROW_NUMBER() OVER (PARTITION BY d.source_id "
        "ORDER BY d.decided_at DESC,d.decision_id DESC) AS decision_rank "
        "FROM archive_review_decisions d) "
        "SELECT d.decision_id,d.source_id,d.decision,d.topic,d.maturity,d.authority,d.confidence,"
        "d.privacy_status,d.canonical_status,d.review_note,d.research_question,"
        f"{SUMMARY_SQL},COALESCE(c.proposed_topic,''),COALESCE(c.proposed_maturity,''),"
        "COALESCE(c.proposed_authority,''),COALESCE(c.proposal_reason,''),"
        "a.allocation,a.source_family_id,a.behavior_category "
        "FROM ranked_decisions d JOIN archive_dataset_allocations a ON a.source_id=d.source_id "
        "LEFT JOIN archive_review_candidates c ON c.source_id=d.source_id "
        "WHERE d.decision_rank=1 AND a.allocation IN ('TRAIN_ELIGIBLE','HELD_OUT_LOCKED') "
        "ORDER BY d.source_id"
    ).fetchall()
    _trusted_splits(database)
    if len(rows) < 400:
        raise ValueError("At least 400 human-reviewed allocated examples are required for dataset export")
    train_rows, eval_rows = [], []
    if signed_imports.signatures_required(database):
        decisions = signed_imports.signed_decisions(database)
        allocations = signed_imports.signed_allocations(database)
        if any(row[0] not in decisions or (row[1], row[0]) not in allocations for row in rows):
            raise ValueError("Dataset export requires a trusted signature on every current decision "
                             "and on the allocation made from it")
    family_splits: dict[str, str] = {}
    category_counts = {category: 0 for category in BEHAVIOR_CATEGORIES}
    train_category_counts = {category: 0 for category in BEHAVIOR_CATEGORIES}
    for row in rows:
        (decision_id, source_id, decision, topic, maturity, authority, confidence, privacy,
         canonical, note, question, summary, proposed_topic, proposed_maturity,
         proposed_authority, reason, allocation, family_id, category) = row
        if decision not in DECISIONS or privacy != "Reviewed":
            raise ValueError("Dataset export encountered an ineligible review decision")
        previous = family_splits.setdefault(family_id, allocation)
        if previous != allocation:
            raise ValueError("A source family crosses the train and held-out boundary")
        category_counts[category] += 1
        if allocation == "TRAIN_ELIGIBLE":
            train_category_counts[category] += 1
        example = {"contract_version": "sovereign.workbench.review-example.v1",
                   "example_id": decision_id, "source_id": source_id,
                   "source_family_id": family_id, "behavior_category": category,
                   "input": {"summary": summary, "proposed_topic": proposed_topic,
                             "proposed_maturity": proposed_maturity,
                             "proposed_authority": proposed_authority, "proposal_reason": reason},
                   "expected": {"decision": decision, "topic": topic, "maturity": maturity,
                                "authority": authority, "confidence": confidence,
                                "privacy_status": privacy, "canonical_status": canonical,
                                "review_note": note, "research_question": question}}
        (train_rows if allocation == "TRAIN_ELIGIBLE" else eval_rows).append(example)
    if len(train_rows) < 300 or len(eval_rows) < 100:
        raise ValueError("Dataset export requires at least 300 train and 100 locked held-out examples")
    missing = sorted(category for category, count in category_counts.items() if count < 25)
    if missing:
        raise ValueError("Every critical behavior category requires at least 25 examples")
    if any(count / len(train_rows) > 0.30 for count in train_category_counts.values()):
        raise ValueError("No behavior category may exceed 30 percent of the training set")
    for path, values in ((train, train_rows), (evaluation, eval_rows)):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="\n") as stream:
            for value in values:
                stream.write(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n")
    return {"train_examples": len(train_rows), "evaluation_examples": len(eval_rows),
            "train_sha256": hashlib.sha256(train.read_bytes()).hexdigest(),
            "evaluation_sha256": hashlib.sha256(evaluation.read_bytes()).hexdigest()}
