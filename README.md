# Sovereign Knowledge Workbench

Sovereign Knowledge Workbench is a local-first orchestration layer for sorting,
extracting, reviewing, researching, and packaging personal knowledge files. It
coordinates probabilistic local models without giving them authority over the
filesystem or external recipients.

## Related repositories

- [Sovereign OS](https://github.com/domannand95-svg/sovereign-os) provides the
  deterministic identity, policy, capability, execution, and replay boundary.
- [Knowledge Infrastructure Bootstrap Kit](https://github.com/domannand95-svg/knowledge-infrastructure-bootstrap-kit)
  provides deterministic validation, normalization evidence, and provenance.

This repository is the orchestration and review layer between local files,
local models, BKI validation, and Sovereign authorization. It does not replace
either repository or acquire their authority.

The optional runtime plugin pack is pinned to the reviewed commit of
[Sovereign Workbench Plugins](https://github.com/domannand95-svg/sovereign-workbench-plugins).

## Responsibility boundary

| System | Responsibility |
| --- | --- |
| BKI | Deterministic document validation, normalization evidence, and provenance |
| Sovereign OS | Identity, policy, capability grants, effect authorization, and replay |
| Workbench | Read-only intake, extraction, classification candidates, review queues, routing candidates, and packages |
| Local model | Probabilistic classification candidates only; its summary is not kept |
| Human operator | Final review, recipient choice, disclosure decision, and approval |

The governing rule is: **probabilistic intelligence; deterministic authority**.
Observations are not instructions, proposals are not authorization, and routing
candidates are not permission to disclose or send anything.

## Current capabilities

- recursively inventories regular files without following symbolic links;
- records SHA-256, size, type, and modification metadata;
- extracts bounded UTF-8 text and optionally PDF text;
- groups exact duplicates without deleting them;
- classifies content into modular review queues;
- flags common sensitive-data candidates;
- identifies explicit research-gap language;
- proposes recipient routes from a local configuration;
- optionally requests inert JSON classifications from an OpenAI-compatible local model;
- invokes BKI through its read-only `bki.validation.v1` CLI; and
- emits a canonical review package with a content digest.

File moves, deletion, package writes, publication, email, uploads, and other
external effects are not implemented as ambient actions. Package writing fails
closed unless a Sovereign authorizer command returns a bounded grant receipt.
External dispatch is deliberately not implemented in this baseline.

## Set up

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev,pdf]"
.\.venv\Scripts\python.exe -m pytest
```

Install and use the governed plugin pack:

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[plugins]"
.\.venv\Scripts\skw.exe plugin-list
.\.venv\Scripts\skw.exe plugin-run privacy.detect C:\path\to\document.md
```

Plugin results must be candidate-only, declare `authority: none`, and bind to
the exact source SHA-256 or the Workbench rejects them.

Resumable role-bounded batch processing:

```powershell
.\.venv\Scripts\skw.exe plugin-batch research.claims C:\path\to\archive `
  --state-db workbench-output\jobs.db `
  --include .md .txt `
  --limit 25 `
  --role researcher `
  --roles config\roles.v1.json
```

Role eligibility permits a tool request; it is not an execution capability.
Effectful plugins will additionally require a one-time Sovereign grant.

Completed results enter an append-only human review ledger:

```powershell
.\.venv\Scripts\skw.exe reviews-admit --state-db workbench-output\jobs.db
.\.venv\Scripts\skw.exe reviews-list --state-db workbench-output\jobs.db
.\.venv\Scripts\skw.exe reviews-decide CANDIDATE_ID needs_research `
  --reviewer operator --reason "Primary citation required" `
  --state-db workbench-output\jobs.db
```

A review approval is not filesystem, disclosure, or dispatch authorization.

For a simpler one-file-at-a-time Windows review screen:

```powershell
.\scripts\start-local-review.ps1 `
  -StateDb .\workbench-output\archive-review.db `
  -Reviewer "Your name"
```

The screen shows the document text, read from the file only after its fingerprint
matches the import, and the deterministic review reason, then
offers large **APPROVE**, **NEEDS RESEARCH**, **QUARANTINE**, and **REJECT** choices
(NEEDS RESEARCH is stored and exported as `NEEDS_RESEARCH`, as in the CSV).
**Skip for now** moves past a file without recording anything; skipped files return
the next time the screen is opened. When the next file has changed, moved or gone
missing since import, the screen sets it aside for the session instead of stopping on
it: it is listed at the top with the reason, nothing is recorded for it, and **Check
skipped and set-aside files again** brings it back once it matches its import again. A
file that changes while it is on screen cannot be decided. A file that still matches its import but has no readable
text can be decided after checking the file itself. It re-hashes the exact source immediately before accepting a decision,
automatically records the named human reviewer, and proposes an editable
research question when needed. It has no file movement, deletion, staging,
publication, dispatch, canonical-promotion, or training capability.

Read-only deterministic analysis to standard output:

```powershell
.\.venv\Scripts\skw.exe scan C:\path\to\your\files `
  --routes config\routes.example.json
```

Bind classification to a private, versioned taxonomy:

```powershell
.\.venv\Scripts\skw.exe scan C:\path\to\your\files `
  --taxonomy C:\path\to\private-taxonomy.json
```

The contract format is illustrated by `config/taxonomy.example.json`. It is
size-bounded, rejects unknown fields and unsupported versions, records its SHA-256
in the review report, and sends unmatched or tied classifications to
`manual_review`. A taxonomy selects a review queue; it does not establish maturity,
truth, destination, or authority.

Every report also carries an independent epistemic assessment. The assessment uses
`PRODUCTION`, `NORMATIVE-SPEC`, `PROPOSED-SPEC`, `RESEARCH`, `ARCHIVE`, `EVIDENCE`,
`HANDOVER`, or `UNKNOWN / NEEDS REVIEW`. Conflicting or absent signals fail to
review, canonical status remains unresolved unless exact duplication is proven, and
no destination or move decision is generated automatically.

For a laptop-safe pilot over selected formats:

```powershell
.\.venv\Scripts\skw.exe scan C:\path\to\your\files `
  --include .md .txt .pdf `
  --max-files 25 `
  --max-file-mb 20
```

Review packages contain paths, hashes, classifications, findings, and proposals;
they deliberately exclude extracted source text.

Use an OpenAI-compatible local model such as Ollama:

```powershell
$env:SKW_MODEL_ENDPOINT = "http://127.0.0.1:11434/v1/chat/completions"
$env:SKW_MODEL_NAME = "qwen2.5-coder:7b"
.\.venv\Scripts\skw.exe scan C:\path\to\your\files --local-model
```

The model sees bounded extracted text and returns classification JSON. It does
not receive filesystem handles, policy keys, a capability registry, recipient
credentials, or dispatch tools.

Model endpoints must be a literal loopback address: `127.0.0.1` (or another
`127.x.x.x`) or `[::1]`. Host names such as `localhost`, IPv4-mapped or scoped
IPv6 forms, credentials in the URL and non-HTTP schemes are refused, both in
`SKW_MODEL_ENDPOINT` and in scheduler worker configs; proxies and redirects are
never used. `SKW_MODEL_TIMEOUT` must be a whole number of seconds from 1 to 600.
This restriction covers the Workbench's own model requests only: the URL path is
sent as given, so a loopback service that forwards requests elsewhere is
outside what this check can control.

With `--local-model`, the settings are checked before any document is processed:
a non-loopback endpoint, a missing `SKW_MODEL_NAME`, `SKW_MODEL_MAX_CHARS` outside
1000–20000 or an invalid timeout stops the command. A correctly configured model
that is unavailable or replies badly does not stop it: those documents use the
deterministic classifier, each is marked in its `proposal_reason`, and
`archive-batch-create` reports the count as `model_failures` and on stderr.
Without `--local-model`, the model settings are not read.

Several models can run through a deterministic, concurrency-bounded schedule:

```powershell
.\.venv\Scripts\skw.exe models-run `
  --config config\models.ollama.example.json `
  --tasks workbench-output\model-tasks.json `
  --state-db workbench-output\model-jobs.db
```

Workers are selected by role and round robin. Failures are isolated and every
accepted result remains a `candidate` with `authority: none`. Durable mode
recovers interrupted jobs, rejects reuse of a task identity with changed
content, and bounds task count, prompt bytes, response bytes, concurrency, and
execution time.

## What the review database stores

The archive review workflow (`archive-intake-register`, `archive-batch-create`, the review
screens, CSV review, `archive-search`, `archive-batch-status` and the staging manifest)
stores file paths, SHA-256 fingerprints, sizes, timestamps, proposed classifications,
routing reasons, relationships between files and your decisions and notes. It does **not**
store document text: the candidate `model_summary` field holds only the marker
"Not stored: read the verified document." (or nothing when the file has no readable text).
Document text is read from the original file, and only after its bytes match the
fingerprint recorded at import.

Databases created before this change may hold the first 280 characters of each document
in that field. The Workbench no longer shows, exports or searches that value, but the text
remains in the file and in any earlier CSV or Excel exports and backups. Treat such
databases as containing document text.

These later-stage features still store extracted text and must not be used with real
documents until they are redesigned: `archive-family-build` (claim sentences and
excerpts), `archive-section-build` (section headings and excerpts) and the
`archive-section-dataset-*` commands built on them, and the `research.claims` plugin
(matching lines, in the jobs database).

## Find admitted documents again

```powershell
.\.venv\Scripts\skw.exe archive-search "seedling survival" `
  --state-db workbench-output\archive-review.db
```

Search is read-only and case-insensitive. Each admitted file is re-read from its
original location and searched only if its bytes still match the SHA-256 recorded at
intake; no copy of document text is kept for searching. Each result shows the file,
matching lines, intake root, batch and the latest human review decision.

`archive-search` and `archive-batch-status` print plain text when run at a terminal and
JSON when their output is redirected or piped, so scripts are unaffected. Choose
explicitly with `--format text` or `--format json`.

Files that are missing, changed since intake, unreadable or too large are listed under
`unverified_sources`; verified files with no extractable text are listed under
`not_searchable_sources`. Both lists are always complete, even when `--limit` truncates
the results, and the current contents of an unverified file are never shown. Such files
can still appear through recorded metadata: `metadata_matches` names the fields (file
name, your review topic, note or research question) that contain the search text without
quoting them. When a missing file's exact content is now at another admitted path in the
same folder, it is listed under `same_content_at`: possibly the file renamed or moved, or
an identical copy. The two records are never merged. A hash match shows the text is what was admitted, not that it is true; a review
decision is not permission to move, export or disclose a document. The database is
opened read-only.

`archive-batch-status` derives `reviewed` and `quarantined` from the latest recorded
human decision for each source, using the same ordering as the export gates. Review CSV imports are all-or-nothing and report
problems together (the first 100, with the total), naming the row, field and accepted values; a file may carry only one
decision per source. The staging manifest lists a source only when its latest decision is
APPROVE.

`archive-batch-create` batches only pending files of the root being imported whose
current bytes still match what was admitted. If an import was interrupted and a pending
file was then edited, moved or deleted, that admitted version stays pending, is listed
under `stale_pending` with a warning, and is never given another file's text; an edited
file's current version is admitted as a new source. `archive-batch-status` lists every
pending file under `pending` with its state (`WAITING`, `CHANGED_SINCE_ADMISSION` or
`MISSING`), a plain explanation and any `same_content_at` paths.

## Authorization receipt verification

Effectful boundaries require `sovereign.authorization.receipt.v3`. The
Workbench independently verifies its Ed25519 signature against the pinned
`SKW_SOVEREIGN_VERIFYING_KEY`, checks the exact proposal, operation, target,
requester identity, capability request, nonce, issue time and expiry, and
consumes every grant and nonce once using `SKW_GRANT_LEDGER`. An authorizer's
self-reported verification flag is not trusted.

## Reversible staging pilot

The staging pilot copies a hash-bound source into a dedicated staging root. It
does not move or delete the source. Planning is inert; execution and rollback
require separate Sovereign receipts bound to their exact targets.

```powershell
.\.venv\Scripts\skw.exe stage-plan C:\pilot\copy\source.txt `
  --staging-root C:\pilot\staging > workbench-output\stage-plan.json
.\.venv\Scripts\skw.exe stage-execute `
  --plan workbench-output\stage-plan.json `
  --state-db workbench-output\staging.db
.\.venv\Scripts\skw.exe stage-status --state-db workbench-output\staging.db
```

Every copy is re-hashed immediately before and after staging, journaled, and
paired with a rollback manifest. Interrupted operations are inspected by
`stage-recover` and either reconstructed from verified bytes or failed closed
for explicit review and reauthorization. Use test fixtures and backed-up copies
only; this pilot does not authorize Digital Archive mutation.

## Local companion for the Base44 interface

The companion exposes review status and inert staging-plan previews to a local
browser. It binds only to `127.0.0.1`, requires a fresh bearer token, and permits
only explicitly listed browser origins. The token is printed when the process
starts and is never stored in the repository.

```powershell
.\scripts\start-companion.ps1 `
  -StateDb .\workbench-output\state.db `
  -StagingDb .\workbench-output\staging.db `
  -AllowOrigin http://localhost:5173
```

Planning has no authority. Execution and rollback endpoints accept an empty
request body only: they obtain and independently verify a separate Sovereign
receipt inside the local process. A browser-supplied receipt is rejected. Run
`.\scripts\install-companion-launcher.ps1` to add a desktop launcher using the
same localhost-only defaults; edit its arguments before use if your database or
Base44 development origin differs.

Use `.\scripts\companion-status.ps1` for an authenticated health check,
`.\scripts\stop-companion.ps1` for PID-verified shutdown, and
`.\scripts\uninstall-companion-launcher.ps1` to remove only the desktop
shortcut. See `docs/OPERATOR_GUIDE.md`, `docs/SECURITY.md`, and
`docs/RELEASE_CHECKLIST.md` before a release or any non-synthetic pilot.

## BKI validation

Install the `bki` extra in the Workbench environment. The adapter validates the
unchanged `bki.validation.v1` schema packaged with Workbench and independently
checks source and candidate hashes before accepting a result. Input changes
during validation fail closed.

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[bki]"
$env:SKW_PYTHON = "C:\path\to\knowledge-infrastructure-bootstrap-kit\.venv\Scripts\python.exe"
.\.venv\Scripts\skw.exe bki-validate `
  --source C:\path\to\source.md `
  --candidate C:\path\to\candidate.md `
  --bki-root C:\path\to\knowledge-infrastructure-bootstrap-kit
```

## Modules

| Module | Output |
| --- | --- |
| `intake` | Contained inventory and immutable byte identities |
| `extract` | Bounded local text extraction |
| `analysis` | Classification, privacy findings, and research gaps |
| `taxonomy` | Versioned, digest-bound private review taxonomies |
| `epistemic` | Conservative maturity and canonical-status candidates |
| `local_model` | Inert OpenAI-compatible classification candidates |
| `routing` | Configured recipient review queues |
| `adapters` | Fail-closed BKI and Sovereign process boundaries |
| `package` | Canonical review-only package and digest |

## Deliberate next gates

1. back the local authorizer with the full capability registry and lifecycle;
2. add OCR adapters running in isolated local processes;
3. add citation-resolution and source-quality modules;
4. add recipient-specific disclosure policies and redaction review; and
5. implement dispatch connectors only after separate capability consumption and
   explicit human confirmation for each destination.
