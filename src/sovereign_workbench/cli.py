from __future__ import annotations

import argparse
import getpass
import json
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from traceback import walk_tb

from .adapters import AdapterError, request_sovereign_authorization, validate_with_bki
from .package import build_review_package, canonical_json, write_review_package
from .pipeline import analyze_workspace
from .plugins import PluginRuntimeError, list_plugins, run_plugin
from .jobs import connect, enqueue, failed_jobs, run_pending, status_counts
from .roles import RolePolicyError, evaluate_tool_eligibility, load_role_policy
from .reviews import admit_completed, decide, list_candidates, verify_decisions
from .scheduler import connect_schedule, enqueue_schedule, load_workers, run_pending_schedule, run_schedule, schedule_counts
from .staging import (StagingError, staging_proposal, build_plan as build_stage_plan, connect as connect_staging,
                      execute as execute_stage, recover as recover_staging, rollback as rollback_stage,
                      status_counts as staging_status_counts, prepare_retry, validate_execution_preconditions)
from .review_batches import (admit as admit_review_sources, connect as connect_review_batches,
                             counts as review_batch_counts, commit_prepared_batch as commit_prepared_review_batch,
                             prepare_next as prepare_review_batch,
                             pending_source_ids, stale_pending as stale_pending_sources,
                             export_review_csv, export_review_xlsx, import_review_rows, parse_review_csv, read_review_csv_bytes,
                             relationship_counts, routing_counts,
                             open_import_exclusions, record_import_exclusions,
                             stored_text_inventory, pending_overview)
from .readable import render_search, render_status
from .review_batches import _check_limit as check_batch_limit
from .review_batches import export_research_tickets, export_staging_manifest, export_training_split
from .review_batches import list_intake_roots, register_intake_root
from .search import connect_readonly, search_archive
from .bounded_import import MIB, _absolute
from .review_batches import DATASET_ALLOCATION_FILE_BYTES, import_dataset_allocation_bytes, read_dataset_allocations
from .review_batches import allocated_sources, review_decision_id, review_subject
from . import signed_imports
from .review_batches import import_research_lines, read_research_returns, research_returns_are_stored
from .intake import scan_files
from .analysis import classify, privacy_findings
from .epistemic import assess
from .taxonomy import load_taxonomy
from .local_model import ModelError, checked_config_from_environment, classify_with_local_model
from .relationships import detect_relationships
from .family_review import (build_family_proposals, decide_boundary, evidence_return_is_stored,
                            family_report, generate_research_tickets, import_evidence_return,
                            propose_synthesis, read_evidence_return)
from .family_audit import export_family_audit
from .section_dataset import (export_section_dataset_audit, export_section_dataset_summary,
                              materialize_approved_section_split)
from .section_review import (build_section_proposals, decide_section_boundary,
                             document_exception_maps, exception_queue, section_review_queue)
from .corpus_hardening import (apply_contamination_exclusions,
                               export_topic_research_tickets,
                               generate_topic_research_tickets)
from .concept_directives import apply_concept_directives
from .repository_artifacts import route_repository_artifact


def _select_manifest_records(root: Path, records: list, manifest_path: Path) -> list:
    value = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or set(value) != {"contract_version", "root", "items"}:
        raise ValueError("Archive selection manifest has missing or unexpected fields")
    if value["contract_version"] != "sovereign.workbench.archive-selection.v1":
        raise ValueError("Unsupported archive selection manifest")
    if value["root"] != str(root.resolve(strict=True)):
        raise ValueError("Archive selection root does not match the scanned root")
    if not isinstance(value["items"], list) or not value["items"]:
        raise ValueError("Archive selection must contain at least one item")
    by_path = {record.relative_path: record for record in records}
    selected = []
    seen = set()
    for item in value["items"]:
        if not isinstance(item, dict) or set(item) != {"relative_path", "sha256"}:
            raise ValueError("Archive selection item is invalid")
        relative_path = item["relative_path"]
        if relative_path in seen:
            raise ValueError("Archive selection contains a duplicate path")
        seen.add(relative_path)
        record = by_path.get(relative_path)
        if record is None or record.sha256 != item["sha256"]:
            raise ValueError("Archive selection identity mismatch")
        selected.append(record)
    return selected


def _wants_text(choice: str) -> bool:
    """Readable text when asked, or by default at an interactive terminal; JSON otherwise."""
    return choice == "text" or (choice == "auto" and sys.stdout.isatty())


def _deduplicate_records(records: list, admitted_hashes: set[str], limit: int) -> list:
    selected = []
    selected_hashes: set[str] = set()
    for record in records:
        if record.sha256 in admitted_hashes or record.sha256 in selected_hashes:
            continue
        selected.append(record)
        selected_hashes.add(record.sha256)
        if len(selected) >= limit:
            break
    return selected


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="skw", description="Local-first governed knowledge workbench")
    commands = root.add_subparsers(dest="command", required=True)

    scan = commands.add_parser("scan", help="Analyze files without changing them")
    scan.add_argument("root", type=Path)
    scan.add_argument("--routes", type=Path)
    scan.add_argument("--taxonomy", type=Path, help="Versioned deterministic classification taxonomy")
    scan.add_argument("--local-model", action="store_true")
    scan.add_argument("--max-file-mb", type=int, default=50)
    scan.add_argument("--max-files", type=int)
    scan.add_argument("--include", nargs="+", metavar="SUFFIX", help="Only scan suffixes such as .md .txt .pdf")
    scan.add_argument("--output", type=Path)
    scan.add_argument("--authorize-output", action="store_true", help="Request a Sovereign grant before writing output")

    validate = commands.add_parser("bki-validate", help="Invoke BKI's read-only validation boundary")
    validate.add_argument("--source", required=True, type=Path)
    validate.add_argument("--candidate", required=True, type=Path)
    validate.add_argument("--bki-root", required=True, type=Path)

    commands.add_parser("plugin-list", help="List installed governed plugins")
    plugin = commands.add_parser("plugin-run", help="Run one hash-bound candidate-only plugin")
    plugin.add_argument("plugin_id")
    plugin.add_argument("path", type=Path)
    plugin.add_argument("--max-file-mb", type=int, default=100)

    batch = commands.add_parser("plugin-batch", help="Queue and run a bounded resumable plugin batch")
    batch.add_argument("plugin_id")
    batch.add_argument("root", type=Path)
    batch.add_argument("--state-db", required=True, type=Path)
    batch.add_argument("--include", nargs="+", required=True)
    batch.add_argument("--limit", type=int, default=25)
    batch.add_argument("--max-file-mb", type=int, default=100)
    batch.add_argument("--role", required=True)
    batch.add_argument("--roles", required=True, type=Path)

    jobs = commands.add_parser("jobs-status", help="Show durable plugin job counts")
    jobs.add_argument("--state-db", required=True, type=Path)
    failures = commands.add_parser("jobs-failures", help="Show bounded durable plugin failures")
    failures.add_argument("--state-db", required=True, type=Path)
    failures.add_argument("--limit", type=int, default=25)
    review_admit = commands.add_parser("reviews-admit", help="Admit completed candidates to human review")
    review_admit.add_argument("--state-db", required=True, type=Path)
    review_admit.add_argument("--limit", type=int, default=100)
    review_list = commands.add_parser("reviews-list", help="List candidates and their latest decision")
    review_list.add_argument("--state-db", required=True, type=Path)
    review_list.add_argument("--limit", type=int, default=100)
    review_decide = commands.add_parser("reviews-decide", help="Append a non-executing human review decision")
    review_decide.add_argument("candidate_id")
    review_decide.add_argument("decision", choices=["approved", "rejected", "needs_research", "quarantined"])
    review_decide.add_argument("--reviewer", required=True)
    review_decide.add_argument("--reason", required=True)
    review_decide.add_argument("--state-db", required=True, type=Path)
    review_verify = commands.add_parser("reviews-verify", help="Verify the immutable review decision chains")
    review_verify.add_argument("--state-db", required=True, type=Path)
    models = commands.add_parser("models-run", help="Run bounded proposal-only local model tasks")
    models.add_argument("--config", required=True, type=Path)
    models.add_argument("--tasks", required=True, type=Path)
    models.add_argument("--state-db", type=Path, help="Persist tasks and results for restart recovery")
    models.add_argument("--limit", type=int, default=100)
    model_status = commands.add_parser("models-status", help="Show durable local model job counts")
    model_status.add_argument("--state-db", required=True, type=Path)
    stage_plan = commands.add_parser("stage-plan", help="Create a non-authoritative immutable staging plan")
    stage_plan.add_argument("source", type=Path); stage_plan.add_argument("--staging-root", required=True, type=Path)
    stage_plan.add_argument("--max-file-mb", type=int, default=100)
    retry_plan = commands.add_parser("stage-retry-plan", help="Record a linked retry proposal without execution authority")
    retry_plan.add_argument("parent_plan_id")
    retry_plan.add_argument("--state-db", required=True, type=Path)
    retry_plan.add_argument("--reason", required=True)
    stage_execute = commands.add_parser("stage-execute", help="Request authorization and copy into reversible staging")
    stage_execute.add_argument("--plan", required=True, type=Path); stage_execute.add_argument("--state-db", required=True, type=Path)
    stage_execute.add_argument("--max-file-mb", type=int, default=100)
    stage_rollback = commands.add_parser("stage-rollback", help="Request separate authorization and remove a verified staged copy")
    stage_rollback.add_argument("plan_id"); stage_rollback.add_argument("--state-db", required=True, type=Path)
    stage_recover = commands.add_parser("stage-recover", help="Fail interrupted staging operations closed")
    stage_recover.add_argument("--state-db", required=True, type=Path)
    stage_status = commands.add_parser("stage-status", help="Show reversible staging journal counts")
    stage_status.add_argument("--state-db", required=True, type=Path)
    intake_register = commands.add_parser("archive-intake-register", help="Register one immutable observation-only archive intake root")
    intake_register.add_argument("root", type=Path)
    intake_register.add_argument("--state-db", required=True, type=Path)
    intake_register.add_argument("--purpose", required=True)
    intake_register.add_argument("--include", nargs="+", required=True)
    intake_register.add_argument("--default", action="store_true")
    intake_list = commands.add_parser("archive-intake-list", help="List immutable archive intake-root admissions")
    intake_list.add_argument("--state-db", required=True, type=Path)
    batch_create = commands.add_parser("archive-batch-create", help="Admit archive files and create the next immutable review batch")
    batch_create.add_argument("root", type=Path); batch_create.add_argument("--state-db", required=True, type=Path)
    batch_create.add_argument("--include", nargs="+", required=True); batch_create.add_argument("--limit", type=int, default=25)
    batch_create.add_argument("--max-file-mb", type=int, default=20)
    batch_create.add_argument("--taxonomy", type=Path)
    batch_create.add_argument("--local-model", action="store_true")
    batch_create.add_argument("--selection-manifest", type=Path,
                              help="Admit only exact path-and-hash-bound items from a selection manifest")
    batch_create.add_argument("--deduplicate-hash", action="store_true",
                              help="Select only the next path-stable files with hashes not already admitted")
    batch_export = commands.add_parser("archive-batch-export", help="Export a non-overwriting review CSV")
    batch_export.add_argument("batch_id"); batch_export.add_argument("--state-db", required=True, type=Path)
    batch_export.add_argument("--output", required=True, type=Path)
    batch_export.add_argument("--xlsx", action="store_true", help="Export a formatted Excel review workbook")
    batch_import = commands.add_parser("archive-review-import", help="Import hash-bound human review decisions")
    batch_import.add_argument("review_csv", type=Path); batch_import.add_argument("--state-db", required=True, type=Path)
    batch_import.add_argument("--signature", type=Path,
                              help="the reviewer's signature file; required once a reviewer is enrolled")
    reviewer_key = commands.add_parser("archive-reviewer-key", help="Create a reviewer's signing key (run by the reviewer)")
    reviewer_key.add_argument("private_key", type=Path, help="new file to write; it is protected by a passphrase")
    reviewer_enrol = commands.add_parser("archive-reviewer-enrol", help="Trust a reviewer's key; this database "
                                         "then refuses unsigned imports for good")
    reviewer_enrol.add_argument("--reviewer", required=True); reviewer_enrol.add_argument("--public-key", required=True)
    reviewer_enrol.add_argument("--state-db", required=True, type=Path)
    reviewer_revoke = commands.add_parser("archive-reviewer-revoke", help="Stop trusting a reviewer's key and "
                                          "everything it signed")
    reviewer_revoke.add_argument("--public-key", required=True); reviewer_revoke.add_argument("--reason", required=True)
    reviewer_revoke.add_argument("--state-db", required=True, type=Path)
    import_sign = commands.add_parser("archive-import-sign", help="Sign a completed review CSV or an allocation "
                                      "file (run by the reviewer; no database needed)")
    import_sign.add_argument("review_csv", type=Path)
    import_sign.add_argument("--allocations", type=Path, help="sign this allocation file, which rests on the "
                             "decisions in the review CSV, instead of the review CSV")
    import_sign.add_argument("--reviewer", required=True); import_sign.add_argument("--private-key", required=True, type=Path)
    import_sign.add_argument("--output", required=True, type=Path)
    batch_status = commands.add_parser("archive-batch-status", help="Show durable archive review counts")
    batch_status.add_argument("--state-db", required=True, type=Path)
    batch_status.add_argument("--format", choices=("auto", "json", "text"), default="auto",
                              help="text for people, json for scripts; auto uses text at a terminal")
    archive_search = commands.add_parser("archive-search", help="Search admitted sources read-only, verifying each file against its intake hash")
    archive_search.add_argument("query"); archive_search.add_argument("--state-db", required=True, type=Path)
    archive_search.add_argument("--limit", type=int, default=50)
    archive_search.add_argument("--max-file-mb", type=int, default=20)
    archive_search.add_argument("--format", choices=("auto", "json", "text"), default="auto",
                                help="text for people, json for scripts; auto uses text at a terminal")
    research_export = commands.add_parser("archive-research-export", help="Export approved draft research tickets")
    research_export.add_argument("--state-db", required=True, type=Path); research_export.add_argument("--output", required=True, type=Path)
    research_import = commands.add_parser("archive-research-import", help="Import immutable hash-bound returned research evidence")
    research_import.add_argument("input", type=Path)
    research_import.add_argument("--state-db", required=True, type=Path)
    manifest_export = commands.add_parser("archive-staging-manifest", help="Export an inert hash-bound staging manifest")
    manifest_export.add_argument("--state-db", required=True, type=Path); manifest_export.add_argument("--output", required=True, type=Path)
    dataset_export = commands.add_parser("archive-dataset-export", help="Export deterministic reviewed train/evaluation splits")
    dataset_export.add_argument("--state-db", required=True, type=Path); dataset_export.add_argument("--train", required=True, type=Path)
    dataset_export.add_argument("--evaluation", required=True, type=Path)
    dataset_allocate = commands.add_parser("archive-dataset-allocate", help="Import immutable human dataset allocations")
    dataset_allocate.add_argument("input", type=Path)
    dataset_allocate.add_argument("--state-db", required=True, type=Path)
    dataset_allocate.add_argument("--signature", type=Path,
                                  help="the reviewer's signature file; required once a reviewer is enrolled")
    family_build = commands.add_parser("archive-family-build", help="Build inert candidate document families and claim matrices")
    family_build.add_argument("--state-db", required=True, type=Path)
    family_show = commands.add_parser("archive-family-show", help="Show one candidate family review report")
    family_show.add_argument("family_id"); family_show.add_argument("--state-db", required=True, type=Path)
    family_decide = commands.add_parser("archive-family-decide", help="Append a hash-bound human family or relationship decision")
    family_decide.add_argument("subject_id"); family_decide.add_argument("subject_sha256")
    family_decide.add_argument("decision", choices=["APPROVE", "REJECT", "NEEDS_RESEARCH"])
    family_decide.add_argument("--reviewer", required=True); family_decide.add_argument("--reason", required=True)
    family_decide.add_argument("--state-db", required=True, type=Path)
    family_research = commands.add_parser("archive-family-research", help="Generate bounded claim-level research tickets")
    family_research.add_argument("family_id"); family_research.add_argument("--state-db", required=True, type=Path)
    family_return = commands.add_parser("archive-family-evidence-import", help="Import one hash-bound family evidence return")
    family_return.add_argument("input", type=Path); family_return.add_argument("--state-db", required=True, type=Path)
    family_synthesis = commands.add_parser("archive-family-synthesis", help="Propose an inert canonical family synthesis after approval")
    family_synthesis.add_argument("family_id"); family_synthesis.add_argument("--state-db", required=True, type=Path)
    family_audit = commands.add_parser("archive-family-audit", help="Export a read-only revision-safe lineage and dataset-readiness audit")
    family_audit.add_argument("--state-db", required=True, type=Path)
    family_audit.add_argument("--output", required=True, type=Path)
    section_dataset = commands.add_parser("archive-section-dataset-audit", help="Export inert section candidates and a family-safe split proposal")
    section_dataset.add_argument("--state-db", required=True, type=Path)
    section_dataset.add_argument("--output", required=True, type=Path)
    section_summary_page = commands.add_parser("archive-section-dataset-summary", help="Create a compact non-authoritative dataset review page")
    section_summary_page.add_argument("audit", type=Path)
    section_summary_page.add_argument("--output", required=True, type=Path)
    section_materialize = commands.add_parser("archive-section-dataset-materialize", help="Materialize one explicitly approved hash-bound 300/100 split")
    section_materialize.add_argument("audit", type=Path)
    section_materialize.add_argument("--audit-sha256", required=True)
    section_materialize.add_argument("--reviewer", required=True)
    section_materialize.add_argument("--output-dir", required=True, type=Path)
    section_build = commands.add_parser("archive-section-build", help="Build inert section-level cross-family proposals")
    section_build.add_argument("--state-db", required=True, type=Path)
    section_list = commands.add_parser("archive-section-list", help="List unresolved section-family proposals")
    section_list.add_argument("--state-db", required=True, type=Path)
    section_decide = commands.add_parser("archive-section-decide", help="Append a hash-bound human section-family decision")
    section_decide.add_argument("proposal_id"); section_decide.add_argument("proposal_sha256")
    section_decide.add_argument("decision", choices=["APPROVE", "REJECT", "NEEDS_RESEARCH"])
    section_decide.add_argument("--reviewer", required=True); section_decide.add_argument("--reason", required=True)
    section_decide.add_argument("--state-db", required=True, type=Path)
    section_summary = commands.add_parser("archive-section-summary", help="Show compact document maps and exception-only queue")
    section_summary.add_argument("--state-db", required=True, type=Path)
    section_summary.add_argument("--all", action="store_true", help="Include documents with no material exception")
    corpus_exclude = commands.add_parser("archive-corpus-exclude", help="Append explicit section contamination exclusions")
    corpus_exclude.add_argument("--state-db", required=True, type=Path)
    corpus_exclude.add_argument("--reviewer", required=True)
    concept_directives = commands.add_parser(
        "archive-concept-directives", help="Append hash-bound non-authoritative concept dispositions")
    concept_directives.add_argument("--state-db", required=True, type=Path)
    concept_directives.add_argument("--reviewer", required=True)
    repository_route = commands.add_parser(
        "archive-repository-route", help="Append a hash-bound repository-artifact route")
    repository_route.add_argument("source_id"); repository_route.add_argument("source_sha256")
    repository_route.add_argument("--repository-root", type=Path, required=True)
    repository_route.add_argument("repository_name"); repository_route.add_argument("canonical_path", type=Path)
    repository_route.add_argument("relationship", choices=["SUPERSEDED_REPOSITORY_COPY",
                                                           "REPOSITORY_PROVENANCE_COPY",
                                                           "CANONICAL_MATCH"])
    repository_route.add_argument("--state-db", required=True, type=Path)
    repository_route.add_argument("--reviewer", required=True); repository_route.add_argument("--reason", required=True)
    section_tickets = commands.add_parser("archive-section-research-build", help="Build topic-separated draft research tickets")
    section_tickets.add_argument("--state-db", required=True, type=Path)
    section_tickets.add_argument("--max-sections", type=int, default=20)
    section_ticket_export = commands.add_parser("archive-section-research-export", help="Export topic-separated draft research tickets")
    section_ticket_export.add_argument("--state-db", required=True, type=Path)
    section_ticket_export.add_argument("--output", required=True, type=Path)
    return root


def _use_utf8_output() -> None:
    """Write UTF-8 whatever the console code page, so document text never breaks output.

    Redirected output on Windows otherwise uses the ANSI code page (often cp1252), which
    cannot encode many characters found in documents and mangles the rest.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="backslashreplace")
            except (OSError, ValueError):
                pass


@contextmanager
def _names_command(command: str):
    """Say which command refused. The shared readers and writers do not know."""
    try:
        yield
    except (OSError, ValueError) as error:
        raise ValueError(f"{command}: {error}") from error


def _import_family_evidence(state_db: Path, value: object) -> str:
    """Import one return, and after a failed commit say no more than is known. Never tries again."""
    database = None
    try:
        database = connect_review_batches(state_db)
        return import_evidence_return(database, value)
    except ValueError as error:
        raise ValueError(f"{error}; nothing was imported") from error
    except sqlite3.Error as error:
        outcome = "nothing was imported"
        if hasattr(error, "failed_commit"):
            row, repeat, still_open = error.failed_commit
            try:
                if evidence_return_is_stored(state_db, row, repeat):
                    return row[0]
            except (OSError, ValueError, sqlite3.Error):
                pass  # it could not be read, so it is not confirmed
            outcome = ("nothing was imported by this attempt" if still_open
                       else "import outcome could not be confirmed.")
        raise ValueError(f"database error: {error}; {outcome}") from error
    finally:
        if database is not None:
            database.close()


def _import_research_returns(state_db: Path, lines: list[tuple[int, bytes]]) -> int:
    """Import the file's returns, and after a failed commit say no more than is known. Never tries again."""
    database = None
    try:
        database = connect_review_batches(state_db)
        return import_research_lines(database, lines)
    except ValueError as error:  # the commit was never reached
        detail = "; ".join([str(error), *getattr(error, "__notes__", ())])
        raise ValueError(f"{detail}; nothing was imported") from error
    except sqlite3.Error as error:
        outcome = "nothing was imported"
        if hasattr(error, "failed_commit"):
            batch, imported, still_open = error.failed_commit
            # If the commit did not run, no new row is from this attempt, whoever has stored it since.
            possible = not still_open or all(repeat for _, repeat in batch)
            # After a failed rollback nothing is read back, even if no transaction seems to be open.
            ended = not database.in_transaction and not hasattr(error, "rollback_failed")
            try:
                if possible and ended and research_returns_are_stored(state_db, batch):
                    return imported
            except (OSError, ValueError, sqlite3.Error):
                pass  # it could not be read, so it is not confirmed
            outcome = ("nothing was imported by this attempt" if still_open
                       else "import outcome could not be confirmed.")
        detail = "; ".join([*getattr(error, "__notes__", ()), str(error)])
        raise ValueError(f"database error: {detail}; {outcome}") from error
    finally:
        if database is not None:
            database.close()


def main(argv: list[str] | None = None) -> int:
    _use_utf8_output()
    args = parser().parse_args(argv)
    try:
        if args.command == "plugin-list":
            print(json.dumps(list_plugins(), ensure_ascii=False, sort_keys=True))
            return 0
        if args.command == "jobs-status":
            with connect(args.state_db) as database:
                print(json.dumps(status_counts(database), sort_keys=True))
            return 0
        if args.command == "jobs-failures":
            with connect(args.state_db) as database:
                print(json.dumps(failed_jobs(database, limit=args.limit), sort_keys=True))
            return 0
        if args.command == "reviews-admit":
            with connect(args.state_db) as database:
                print(json.dumps({"admitted": admit_completed(database, limit=args.limit)}, sort_keys=True))
            return 0
        if args.command == "reviews-list":
            with connect(args.state_db) as database:
                print(json.dumps(list_candidates(database, limit=args.limit), sort_keys=True))
            return 0
        if args.command == "reviews-decide":
            with connect(args.state_db) as database:
                decision_id = decide(database, args.candidate_id, args.decision, args.reviewer, args.reason)
                print(json.dumps({"decision_id": decision_id, "authority": "none"}, sort_keys=True))
            return 0
        if args.command == "reviews-verify":
            with connect(args.state_db) as database:
                print(json.dumps(verify_decisions(database), sort_keys=True))
            return 0
        if args.command == "models-run":
            concurrency, workers = load_workers(args.config)
            tasks = json.loads(args.tasks.read_text(encoding="utf-8"))
            if not isinstance(tasks, list):
                raise ValueError("Model tasks must be a JSON array")
            if args.state_db:
                with connect_schedule(args.state_db) as database:
                    admitted = enqueue_schedule(database, tasks, workers)
                    outcome = run_pending_schedule(database, max_concurrency=concurrency, limit=args.limit)
                    print(json.dumps({"admitted": admitted, **outcome, "status": schedule_counts(database)}, sort_keys=True))
            else:
                print(json.dumps(run_schedule(tasks, workers, max_concurrency=concurrency), sort_keys=True))
            return 0
        if args.command == "models-status":
            with connect_schedule(args.state_db) as database:
                print(json.dumps(schedule_counts(database), sort_keys=True))
            return 0
        if args.command == "stage-plan":
            print(json.dumps(build_stage_plan(args.source, args.staging_root,
                max_bytes=args.max_file_mb * 1024 * 1024), sort_keys=True))
            return 0
        if args.command == "stage-retry-plan":
            with connect_staging(args.state_db) as database:
                print(json.dumps(prepare_retry(database, args.parent_plan_id, reason=args.reason), sort_keys=True))
            return 0
        if args.command == "stage-execute":
            plan = json.loads(args.plan.read_text(encoding="utf-8"))
            proposal = staging_proposal(plan)
            if args.state_db.exists():
                with connect_staging(args.state_db) as database:
                    validate_execution_preconditions(database, plan)
            elif plan["contract_version"] == "sovereign.workbench.stage-plan.v2":
                raise StagingError("Retry requires an existing staging journal")
            receipt = request_sovereign_authorization(proposal)
            with connect_staging(args.state_db) as database:
                print(json.dumps(execute_stage(database, plan, receipt,
                    max_bytes=args.max_file_mb * 1024 * 1024), sort_keys=True))
            return 0
        if args.command == "stage-rollback":
            if not args.state_db.exists():
                raise StagingError("Unknown staged rollback manifest")
            with connect_staging(args.state_db) as database:
                result = rollback_stage(database, args.plan_id, request_sovereign_authorization)
                print(json.dumps(result, sort_keys=True))
            return 0
        if args.command == "stage-recover":
            with connect_staging(args.state_db) as database:
                print(json.dumps({"recovered":recover_staging(database), "status":staging_status_counts(database)}, sort_keys=True))
            return 0
        if args.command == "stage-status":
            with connect_staging(args.state_db) as database:
                print(json.dumps(staging_status_counts(database), sort_keys=True))
            return 0
        if args.command == "archive-intake-register":
            with connect_review_batches(args.state_db) as database:
                print(json.dumps(register_intake_root(
                    database, args.root, purpose=args.purpose,
                    allowed_suffixes=set(args.include), default=args.default,
                ), sort_keys=True))
            return 0
        if args.command == "archive-intake-list":
            with connect_review_batches(args.state_db) as database:
                print(json.dumps({"roots": list_intake_roots(database), "authority": "observe_only"},
                                 sort_keys=True))
            return 0
        if args.command == "archive-batch-create":
            # Check everything that could fail the command before scanning the archive.
            check_batch_limit(args.limit)
            taxonomy = load_taxonomy(args.taxonomy) if args.taxonomy else None
            local_model_config = checked_config_from_environment() if args.local_model else None
            suffixes = {value.casefold() if value.startswith(".") else f".{value.casefold()}" for value in args.include}
            corpus_records = scan_files(args.root, max_file_bytes=args.max_file_mb * 1024 * 1024,
                                        include_suffixes=suffixes)
            records = corpus_records
            if args.selection_manifest:
                records = _select_manifest_records(args.root, records, args.selection_manifest)
            with connect_review_batches(args.state_db) as database:
                considered = records  # what this import looked at, before de-duplication
                # Batch only this root's pending sources whose file still holds the admitted
                # bytes. Others (left by an interrupted import, then changed or removed) stay
                # pending and are reported: they are never given another file's text.
                current_ids = pending_source_ids(args.root, corpus_records)
                if args.deduplicate_hash:
                    # Only content that is batched, or pending here and still intact, counts as
                    # already admitted. A pending source that may never be batched (stale, or
                    # in another root that cannot be checked from here) must not hide a file.
                    admitted_hashes = {sha for source_id, sha, state in database.execute(
                        "SELECT source_id,source_sha256,state FROM review_sources"
                    ).fetchall() if state != "pending" or source_id in current_ids}
                    records = _deduplicate_records(records, admitted_hashes, args.limit)
                admitted = admit_review_sources(database, args.root, records)
                prepared = prepare_review_batch(database, limit=args.limit, root=args.root,
                                                source_ids=current_ids)
                stale = stale_pending_sources(database, args.root, current_ids)
                batch = None
                candidate_count = 0
                relationship_count = 0
                model_failures = 0
                model_attempts = 0
                if prepared:
                    by_path = {(record.relative_path, record.sha256): record for record in corpus_records}
                    candidates = []
                    for item in prepared:
                        record = by_path[(item["relative_path"], item["source_sha256"])]
                        classification = classify(record, taxonomy)
                        provenance = classification.source
                        if local_model_config and record.extracted_text:
                            model_attempts += 1
                            try:
                                classification = classify_with_local_model(
                                    record, local_model_config,
                                    allowed_modules=[*taxonomy.modules, taxonomy.fallback_module] if taxonomy else None)
                                provenance = classification.source
                            except ModelError as exc:
                                # Same deterministic fallback as `scan`; the failure stays on the record.
                                model_failures += 1
                                provenance = (f"{classification.source}; local model failed closed, "
                                              f"deterministic fallback used: {exc}")
                        epistemic = assess(record)
                        if local_model_config:
                            provenance += (f"; model={local_model_config.model}; "
                                           f"max_content_chars={local_model_config.max_content_chars}")
                        candidates.append({"source_id": item["source_id"],
                            "model_summary": classification.summary,
                            "proposed_topic": classification.module,
                            "proposed_maturity": epistemic.maturity,
                            "proposed_authority": epistemic.authority_status,
                            "proposal_reason": f"{provenance}; {epistemic.reason}",
                            "classification_confidence": classification.confidence,
                            "classification_abstained": classification.module in {
                                taxonomy.fallback_module if taxonomy else "unclassified"
                            },
                            "risk_flags": [finding.kind for finding in privacy_findings(record)]})
                    selected_records = [(item["source_id"], by_path[(item["relative_path"], item["source_sha256"])])
                                        for item in prepared]
                    relationships = detect_relationships(selected_records, corpus_records)
                    batch, candidate_count, relationship_count = commit_prepared_review_batch(
                        database, prepared, candidates, relationships, limit=args.limit,
                        root=args.root, source_ids=current_ids)
                # Recorded only once the import has passed its checks and committed.
                excluded = record_import_exclusions(database, args.root, considered,
                                                    args.max_file_mb * 1024 * 1024)
                print(json.dumps({"admitted": admitted, "candidates": candidate_count,
                    "excluded": excluded, "stale_pending": stale,
                    "relationships": relationship_count, "model_failures": model_failures,
                    "batch": batch, "status": review_batch_counts(database),
                    "routing": routing_counts(database),
                    "relationship_counts": relationship_counts(database)}, sort_keys=True))
                if excluded:
                    shown = ", ".join(item["relative_path"] for item in excluded[:5])
                    more = f" and {len(excluded) - 5} more" if len(excluded) > 5 else ""
                    print(f"warning: {len(excluded)} file{'s were' if len(excluded) != 1 else ' was'} "
                          f"not imported because {'they are' if len(excluded) != 1 else 'it is'} larger "
                          f"than --max-file-mb {args.max_file_mb}: {shown}{more}. "
                          f"{'They are' if len(excluded) != 1 else 'It is'} listed under "
                          "'excluded' here and in archive-batch-status; re-run with a larger "
                          "--max-file-mb to import them.", file=sys.stderr)
                if stale:
                    shown = ", ".join(item["relative_path"] for item in stale[:5])
                    more = f" and {len(stale) - 5} more" if len(stale) > 5 else ""
                    print(f"warning: {len(stale)} admitted file{'s' if len(stale) != 1 else ''} changed "
                          f"or disappeared before batching and stay pending: {shown}{more}. Their "
                          "admitted versions are no longer at those paths, so they cannot be batched; "
                          "any current version is admitted as a new source. They are listed under "
                          "'stale_pending'.", file=sys.stderr)
                if model_failures:
                    print(f"warning: the local model was unavailable for {model_failures} of "
                          f"{model_attempts} documents; the deterministic classifier was used for "
                          "those and each is marked in its proposal_reason", file=sys.stderr)
            return 0
        if args.command == "archive-batch-export":
            with connect_review_batches(args.state_db) as database:
                exported = (export_review_xlsx if args.xlsx else export_review_csv)(database, args.batch_id, args.output)
                print(json.dumps({"output": str(exported.resolve()), "authority": "none"}, sort_keys=True))
            return 0
        if args.command == "archive-reviewer-key":
            passphrase = getpass.getpass("New passphrase: ")
            if getpass.getpass("Repeat it: ") != passphrase:
                raise ValueError("The passphrases do not match")
            print(json.dumps({"public_key": signed_imports.create_key(args.private_key, passphrase)}))
            return 0
        if args.command == "archive-import-sign":
            data = read_review_csv_bytes(args.review_csv)
            rows = parse_review_csv(data)
            purpose, subject = signed_imports.REVIEW, review_subject(rows)
            if args.allocations:
                data = read_dataset_allocations(args.allocations)
                decided = {row["source_id"]: review_decision_id(row) for row in rows if (row["decision"] or "").strip()}
                sources = allocated_sources(data)
                if not decided.keys() >= set(sources):
                    raise ValueError("The review CSV has no decision for an allocated source")
                purpose = signed_imports.ALLOCATION
                subject = signed_imports.decisions_subject({source: decided[source] for source in sources})
            key = signed_imports.load_key(args.private_key, getpass.getpass("Passphrase: "))
            envelope = signed_imports.sign(key, purpose=purpose, reviewer=args.reviewer, data=data, subject=subject)
            with args.output.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps(envelope, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
            print(json.dumps({"signed": purpose, "reviewer": envelope["reviewer"], "output": str(args.output)}))
            return 0
        if args.command in ("archive-reviewer-enrol", "archive-reviewer-revoke"):
            with connect_review_batches(args.state_db) as database:
                if args.command == "archive-reviewer-enrol":
                    signed_imports.enrol(database, args.reviewer, args.public_key)
                else:
                    signed_imports.revoke(database, args.public_key, args.reason)
            print(json.dumps({"public_key": args.public_key, "unsigned_imports_refused": True}, sort_keys=True))
            return 0
        if args.command == "archive-review-import":
            data = read_review_csv_bytes(args.review_csv)  # before the database is opened or created
            rows = parse_review_csv(data)
            signed = signed_imports.read_envelope(args.signature, data) if args.signature else None
            try:
                with connect_review_batches(args.state_db) as database:
                    imported = import_review_rows(database, rows, signed)
            except sqlite3.Error as error:
                where = "".join(f"{note}: " for note in getattr(error, "__notes__", ()))
                raise ValueError(f"Review CSV import stopped on a database error: {where}{error}; "
                                 "nothing was imported") from error
            print(json.dumps({"imported": imported, "authority": "none",
                              "reviewer_signature_verified": signed is not None}, sort_keys=True))
            return 0
        if args.command == "archive-batch-status":
            with connect_review_batches(args.state_db) as database:
                value = {"status": review_batch_counts(database),
                         "pending": pending_overview(database),
                         "excluded": open_import_exclusions(database),
                         "stored_document_text": stored_text_inventory(database),
                         "routing": routing_counts(database),
                         "relationship_counts": relationship_counts(database)}
            print(render_status(value) if _wants_text(args.format)
                  else json.dumps(value, sort_keys=True), end="" if _wants_text(args.format) else "\n")
            return 0
        if args.command == "archive-search":
            database = connect_readonly(args.state_db)
            try:
                result = search_archive(database, args.query, limit=args.limit,
                                        max_file_bytes=args.max_file_mb * 1024 * 1024)
            finally:
                database.close()
            print(render_search(result) if _wants_text(args.format)
                  else json.dumps(result, ensure_ascii=False, sort_keys=True),
                  end="" if _wants_text(args.format) else "\n")
            return 0
        if args.command == "archive-research-export":
            with connect_review_batches(args.state_db) as database:
                print(json.dumps({"tickets": export_research_tickets(database, args.output), "authority": "none"}, sort_keys=True))
            return 0
        if args.command == "archive-research-import":
            with _names_command(args.command):
                # The file is checked before the database is opened, or created.
                imported = _import_research_returns(args.state_db, read_research_returns(args.input))
            print(json.dumps({"imported": imported, "authority": "none"}, sort_keys=True))
            return 0
        if args.command == "archive-staging-manifest":
            with connect_review_batches(args.state_db) as database:
                print(json.dumps(export_staging_manifest(database, args.output), sort_keys=True))
            return 0
        if args.command == "archive-dataset-export":
            with connect_review_batches(args.state_db) as database:
                print(json.dumps(export_training_split(database, args.train, args.evaluation), sort_keys=True))
            return 0
        if args.command == "archive-dataset-allocate":
            try:
                data = read_dataset_allocations(args.input)
            except OSError as error:
                cause = error.__cause__
                # Only _absolute checks a folder before dropping it for "..".
                # A missing final file also raises FileNotFoundError, in read_regular.
                if not (isinstance(cause, FileNotFoundError) and cause.filename is not None
                        and any(frame.f_code is _absolute.__code__ for frame, _ in walk_tb(cause.__traceback__))):
                    raise
                limit = DATASET_ALLOCATION_FILE_BYTES
                raise ValueError(
                    f"{args.command} could not be read. It must be a regular file of at most "
                    f"{limit // MIB} MiB ({limit} bytes), not reached through a link. "
                    "A folder in the input path does not exist."
                ) from None
            signed = signed_imports.read_envelope(args.signature, data) if args.signature else None
            with connect_review_batches(args.state_db) as database:
                imported = import_dataset_allocation_bytes(database, data, signed)
                print(json.dumps({"imported": imported, "authority": "none",
                                  "reviewer_signature_verified": signed is not None,
                                  "training_authorized": False}, sort_keys=True))
            return 0
        if args.command == "archive-family-build":
            with connect_review_batches(args.state_db) as database:
                print(json.dumps({**build_family_proposals(database), "authority": "none"}, sort_keys=True))
            return 0
        if args.command == "archive-family-show":
            with connect_review_batches(args.state_db) as database:
                print(json.dumps(family_report(database, args.family_id), ensure_ascii=False, sort_keys=True))
            return 0
        if args.command == "archive-family-decide":
            with connect_review_batches(args.state_db) as database:
                decision_id = decide_boundary(database, args.subject_id, args.subject_sha256,
                                              args.decision, args.reviewer, args.reason)
                print(json.dumps({"decision_id": decision_id, "authority": "none"}, sort_keys=True))
            return 0
        if args.command == "archive-family-research":
            with connect_review_batches(args.state_db) as database:
                print(json.dumps({"tickets": generate_research_tickets(database, args.family_id),
                                  "authority": "none"}, ensure_ascii=False, sort_keys=True))
            return 0
        if args.command == "archive-family-evidence-import":
            with _names_command(args.command):
                value = read_evidence_return(args.input)  # before the database is opened or created
                return_id = _import_family_evidence(args.state_db, value)
            print(json.dumps({"return_id": return_id, "authority": "none"}, sort_keys=True))
            return 0
        if args.command == "archive-family-synthesis":
            with connect_review_batches(args.state_db) as database:
                print(json.dumps(propose_synthesis(database, args.family_id),
                                 ensure_ascii=False, sort_keys=True))
            return 0
        if args.command == "archive-family-audit":
            with connect_review_batches(args.state_db) as database:
                report = export_family_audit(database, args.state_db, args.output)
                print(json.dumps({"output": str(args.output.resolve()),
                                  "audit_sha256": report["audit_sha256"],
                                  "ready_for_fine_tuning": report["dataset_audit"]["ready_for_fine_tuning"],
                                  "authority": "none"}, sort_keys=True))
            return 0
        if args.command == "archive-section-dataset-audit":
            with connect_review_batches(args.state_db) as database:
                report = export_section_dataset_audit(database, args.output)
                print(json.dumps({"output": str(args.output.resolve()),
                                  "candidate_count": report["candidate_count"],
                                  "ready_for_human_allocation_review": report["split_proposal"]["ready_for_human_allocation_review"],
                                  "training_authorized": False, "authority": "none"}, sort_keys=True))
            return 0
        if args.command == "archive-section-dataset-summary":
            with _names_command(args.command):
                export_section_dataset_summary(args.audit, args.output)
            print(json.dumps({"output": str(args.output.resolve()), "authority": "none",
                              "training_authorized": False}, sort_keys=True))
            return 0
        if args.command == "archive-section-dataset-materialize":
            with _names_command(args.command):
                manifest = materialize_approved_section_split(
                    args.audit, args.output_dir, expected_audit_sha256=args.audit_sha256,
                    reviewer=args.reviewer)
            print(json.dumps({"output": str(args.output_dir.resolve()),
                              "manifest_sha256": manifest["manifest_sha256"],
                              "training_authorized": False, "authority": "none"}, sort_keys=True))
            return 0
        if args.command == "archive-section-build":
            with connect_review_batches(args.state_db) as database:
                print(json.dumps({**build_section_proposals(database), "authority": "none"},
                                 sort_keys=True))
            return 0
        if args.command == "archive-section-list":
            with connect_review_batches(args.state_db) as database:
                print(json.dumps({"proposals": section_review_queue(database), "authority": "none"},
                                 ensure_ascii=False, sort_keys=True))
            return 0
        if args.command == "archive-section-decide":
            with connect_review_batches(args.state_db) as database:
                decision_id = decide_section_boundary(
                    database, args.proposal_id, args.proposal_sha256,
                    args.decision, args.reviewer, args.reason)
                print(json.dumps({"decision_id": decision_id, "authority": "none"}, sort_keys=True))
            return 0
        if args.command == "archive-section-summary":
            with connect_review_batches(args.state_db) as database:
                values = document_exception_maps(database) if args.all else exception_queue(database)
                print(json.dumps({"documents": values, "document_count": len(values),
                                  "authority": "none"}, ensure_ascii=False, sort_keys=True))
            return 0
        if args.command == "archive-corpus-exclude":
            with connect_review_batches(args.state_db) as database:
                print(json.dumps({**apply_contamination_exclusions(database, reviewer=args.reviewer),
                                  "authority": "none"}, sort_keys=True))
            return 0
        if args.command == "archive-concept-directives":
            with connect_review_batches(args.state_db) as database:
                print(json.dumps({**apply_concept_directives(database, reviewer=args.reviewer),
                                  "authority": "none"}, sort_keys=True))
            return 0
        if args.command == "archive-repository-route":
            with connect_review_batches(args.state_db) as database:
                route_id = route_repository_artifact(
                    database, source_id=args.source_id, source_sha256=args.source_sha256,
                    repository_name=args.repository_name, canonical_path=args.canonical_path, repository_root=args.repository_root,
                    relationship=args.relationship, reviewer=args.reviewer, reason=args.reason)
                print(json.dumps({"route_id": route_id, "authority": "none",
                                  "movement_authority": "not_authorized"}, sort_keys=True))
            return 0
        if args.command == "archive-section-research-build":
            with connect_review_batches(args.state_db) as database:
                print(json.dumps({**generate_topic_research_tickets(database,
                                                                    max_sections=args.max_sections),
                                  "authority": "none"}, sort_keys=True))
            return 0
        if args.command == "archive-section-research-export":
            with connect_review_batches(args.state_db) as database:
                count = export_topic_research_tickets(database, args.output)
                print(json.dumps({"tickets": count, "output": str(args.output.resolve()),
                                  "authority": "none"}, sort_keys=True))
            return 0
        if args.command == "plugin-batch":
            from sovereign_plugins.contracts import hash_file
            eligibility = evaluate_tool_eligibility(load_role_policy(args.roles), args.role, args.plugin_id)
            if not eligibility["eligible"]:
                raise RolePolicyError(eligibility["reason"])
            suffixes = {value.casefold() if value.startswith(".") else f".{value.casefold()}" for value in args.include}
            maximum = args.max_file_mb * 1024 * 1024
            with connect(args.state_db) as database:
                admitted = 0
                skipped_oversize = 0
                for path in sorted(args.root.resolve(strict=True).rglob("*")):
                    if admitted >= args.limit or path.is_symlink() or not path.is_file() or path.suffix.casefold() not in suffixes:
                        continue
                    if path.stat().st_size > maximum:
                        skipped_oversize += 1
                        continue
                    enqueue(database, args.plugin_id, path, hash_file(path, maximum), max_bytes=maximum)
                    admitted += 1
                outcome = run_pending(database, limit=args.limit)
                print(json.dumps({"admitted": admitted, "skipped_oversize": skipped_oversize, **outcome, "status": status_counts(database)}, sort_keys=True))
            return 0
        if args.command == "plugin-run":
            print(json.dumps(
                run_plugin(args.plugin_id, args.path, max_bytes=args.max_file_mb * 1024 * 1024),
                ensure_ascii=False,
                sort_keys=True,
            ))
            return 0
        if args.command == "bki-validate":
            print(json.dumps(validate_with_bki(args.source, args.candidate, args.bki_root), ensure_ascii=False, sort_keys=True))
            return 0

        report = analyze_workspace(
            args.root,
            routes_path=args.routes,
            use_local_model=args.local_model,
            max_file_bytes=args.max_file_mb * 1024 * 1024,
            include_suffixes={value.casefold() if value.startswith(".") else f".{value.casefold()}" for value in args.include} if args.include else None,
            max_files=args.max_files,
            taxonomy_path=args.taxonomy,
        )
        package = build_review_package(report)
        if args.output:
            if not args.authorize_output:
                raise AdapterError("Writing a review package requires --authorize-output and a configured Sovereign authorizer")
            request_sovereign_authorization({
                "operation": "write_review_package",
                "target": str(args.output.absolute()),
                "report_sha256": package["report_sha256"],
            })
            write_review_package(package, args.output)
        else:
            sys.stdout.buffer.write(canonical_json(package))
        return 0
    except (AdapterError, PluginRuntimeError, RolePolicyError, StagingError, OSError, ValueError) as exc:
        print(f"workbench failed closed: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
