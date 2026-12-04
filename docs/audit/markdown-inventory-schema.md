# Markdown inventory schema

**Status:** Active Phase 0 baseline for the repo-wide Markdown renewal.
**Artifact:** `docs/audit/markdown-inventory.jsonl`
**Generator:** `scripts/docs/gen_markdown_inventory.py`

This document defines the machine-readable census used before any mass Markdown
rewrite. The inventory is evidence for planning and review routing; it is not a
claim that the content of any file is correct.

## Scope and regeneration

The census covers tracked `*.md` files plus untracked non-ignored `*.md` files
being added in the working tree. `.log` coverage is limited to the
Markdown-formatted release corpus under `docs/releases/`.
The artifact is sorted by path and contains one JSON object per line.

```bash
python3 scripts/docs/gen_markdown_inventory.py          # rewrite artifact
python3 scripts/docs/gen_markdown_inventory.py --check  # fail if stale
python3 scripts/docs/gen_markdown_inventory.py --summary
```

Do not edit `markdown-inventory.jsonl` by hand. Change the generator when the
classification rules are wrong, then regenerate. Redundant zero/null/default
fields are omitted from JSON rows to keep the artifact compact; the field table
below defines those defaults. Renewal rows that use the inventory as evidence
must refresh it in the same commit when covered content changes. The generator
is deliberately not a permanent pre-commit ratchet: it is a point-in-time audit
census, and forcing a large generated diff for every routine documentation edit
would create noise without improving correctness.

## Lifecycle classes

| Lifecycle | Meaning | Treatment |
|---|---|---|
| `active-curated` | Hand-maintained product, developer, operator, or design documentation under `docs/`. | Full content read against current code and services. |
| `generated` | Machine-owned or generator-framed output, including generated output that intentionally preserves curated copy. | Review the generator, templates, and representative output; never casual hand-edits. |
| `release-history` | Topic-organized release notes/logs and their index/status files under `docs/releases/`. | Frozen history. Index/status files may be maintained as indexes, but old entries must not be rewritten as current docs. |
| `archive-historical` | Material already placed under `docs/archive/`. | Preserve useful history with explicit labels; delete only active misleading duplicates after confirming no unique content is lost. |
| `scenario-corpus` | Scenario evidence and walkthroughs under `docs/scenarios/`. | Read as evidence. Update only from reproducible live/sealed evidence or mark the blocker honestly. |
| `source-adjacent` | Markdown outside `docs/`, such as app, package, script, test, contract, website, and CI-adjacent READMEs. | Read beside the owning code. Keep short and authoritative or merge detail into the right `docs/` topic. |

## Machine roles

- `manual` — normal hand-maintained Markdown.
- `generated` — fully machine-owned output; edit the generator or its input data.
- `generated-curated` — generated structure that intentionally embeds curated
  copy. Examples are `docs/MASTER_INDEX.md`, `cli/README.md`, and
  `cli/CLI_USAGE_GUIDE.md`. Changes belong in the generator/templates/curated
  inputs, followed by regeneration.

The generator uses explicit path knowledge as well as generated-file markers.
Absence of a marker therefore does not make `docs/MASTER_INDEX.md` or the CLI
entry files hand-editable.

## Review groups

Review groups route later rows to a coherent phase rather than claiming that a
whole directory has one disposition.

| Review group | Intended phase coverage |
|---|---|
| `entry-navigation` | Root and `docs/` entry points, getting-started material, reference navigation, and non-generated CLI docs. |
| `source-adjacent` | Non-`docs/` READMEs/templates beside apps, packages, scripts, tests, contracts, website, and CI configuration. |
| `operator-current` | Ops, deployment, security, infrastructure, and troubleshooting material. |
| `service-domain` | Apps, API, blockchain, market, mining, contracts, governance, agent, and account-abstraction topics. |
| `feature-scenario` | Feature catalog plus scenario evidence. |
| `generated-surfaces` | Generated CLI/reference/testing/ci outputs and their generators. |
| `architecture-dev` | Architecture, design, development, decisions, testing, CI/CD, database, policy, UI, and web docs. |
| `history-release` | Release notes and release logs. |
| `history-archive` | Archived historical material. |
| `meta-standards` | Documentation standards, meta documentation, and audit schema material. |
| `misc` | Anything not yet fitting a phase; review before assigning work. |

## Placement decisions

Every file — and, when a file is mixed, every major snippet — needs an explicit
placement decision during its later full-read pass. The choices are not limited
to keeping or deleting content in this repository.

1. **Product repository** — the default for accurate user, developer, and
   generic operator documentation that is safe and useful for the public
   product tree.
2. **Private `aitbc-ops` repository** — concrete fleet operating practice,
   deployment/monitoring/alerting machinery, host-specific topology, and
   operational scripts or runbooks that depend on the private deployment.
3. **IDE project workspace** — operator-private evidence and working material
   that belongs in neither repository: topology snapshots, internal scenario
   evidence, credential/wallet/key-custody-adjacent notes, lane scratch, and
   internal archival material.
4. **No retention** — delete only when the content is misleading or worthless
   in every placement and no unique history would be lost.

A mixed document should be split before any move: keep the reusable product
explanation here, move the private operational procedure or evidence to the
correct private location, and leave only a non-sensitive pointer when a pointer
is appropriate. Phase 0 records candidates only; it performs no moves.

The inventory's `relocation` object is heuristic. `aitbc-ops-candidate`,
`ide-workspace-candidate`, and `manual-placement-review` mean "read with
placement in mind", not "move automatically". `none` means the mechanical scan
saw no placement signal; it is not a secrecy or correctness guarantee.

## Field definitions

| Field | Definition |
|---|---|
| `path` | Repo-relative path. |
| `extension` | File suffix (`.md` or `.log`). |
| `bytes` / `lines` | Raw byte size and logical line count. |
| `content_sha256` | SHA-256 of exact file bytes; makes drift obvious. |
| `first_heading` | First ATX heading in the first 120 lines. Absent means none was found in that window. |
| `last_updated` | Parsed `Last Updated` value near the document head. Absent means none was found; presence is not validated for freshness. |
| `lifecycle` | Lifecycle class from the table above. |
| `review_group` | Phase-oriented review bucket. |
| `topic` | Coarse topic owner derived from the path. |
| `machine_role` | `manual`, `generated`, or `generated-curated`. |
| `generated_by` | Generating script when known or declared. Absent means no generator applies. |
| `initial_action` | Mechanical first-pass route, before the file has been read for disposition. |
| `routing_confidence` | Confidence in the mechanical first-pass route (`high`, `medium`, or `low`); never confidence that the content is correct. |
| `review_mode` | `full-content-review`, `generator-and-output-review`, or `freeze-review`. |
| `inbound_markdown_files` | Count of distinct tracked Markdown-like files linking to this file, including generated indexes. Absent means zero. |
| `inbound_manual_markdown_files` | Count of distinct manual Markdown-like files linking to this file; generated and generated-curated referrers are excluded so organic reachability is still visible. Absent means zero. |
| `outbound_markdown_files` | Count of distinct tracked Markdown-like files this file links to. Absent means zero. |
| `basename_duplicate_count` | Number of inventory files sharing the same case-insensitive basename. Absent means one. |
| `is_readme` | Present and true when the basename is `README.md`; absent means false. |
| `markers` | Heuristic counts for legacy/deprecated/stub/draft/historical/superseded/TODO/planned/placeholder/old-port/placeholder-link markers. Absent means no hits. Counts are signals, not verdicts. |
| `relocation` | Placement-review object described above. Absent means `review=none` with no candidates. |

## Link-count limitations

Inbound and outbound counts cover only links between tracked Markdown-like
files. They intentionally ignore external URLs, anchors, links inside fenced
code or inline code, links to non-Markdown files, absolute links, and references
from source code or services. A zero inbound count is therefore an orphan
signal, not proof that a file is unused.

## Final dispositions for later phases

The read-backed disposition matrix may use:

- `keep` — already accurate and correctly placed.
- `update` — correct topic and placement, but stale or incomplete.
- `create` — fill a real canonical-topic gap.
- `split` — separate mixed audiences, topics, or public/private content.
- `merge` — combine duplicates into one canonical page.
- `archive` — preserve history outside the active documentation path.
- `delete` — remove an active misleading duplicate/stub after preserving any
  unique content elsewhere.
- `regenerate` — update generator inputs/templates and regenerate output.
- `freeze` — retain immutable history without semantic rewriting.
- `move-to-aitbc-ops` — move private fleet operations material to the private
  ops repository.
- `move-to-ide-workspace` — move operator-private evidence/working material to
  the IDE project workspace.

A row may combine a structural action with a placement action, for example
`split+move-to-aitbc-ops` or `merge+archive`. The evidence comment for every
later phase must list actual moves and deletions explicitly.
