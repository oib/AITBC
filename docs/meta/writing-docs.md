# Writing AITBC Documentation

**Last Updated**: December 4, 2026

This guide keeps AITBC documentation consistent, discoverable, and honest about
what is current, generated, historical, or private operational material.

## Decide the placement before writing

Every document — and every major section of a mixed document — has a placement:

1. **Product repository (`AITBC`)** — accurate user, developer, and generic
   operator documentation that is useful outside one private deployment.
2. **Private `aitbc-ops` repository** — concrete fleet topology, host-specific
   operations, monitoring/alerting machinery, and deployment procedures that
   depend on the private fleet.
3. **IDE project workspace** — operator-private evidence and working material
   that belongs in neither repository: topology snapshots, internal scenario
   evidence, credential/wallet/key-custody-adjacent notes, lane scratch, and
   internal archive material.
4. **No retention** — delete only content that is misleading or worthless in
   every placement after unique information has been preserved.

Do not publish private topology, credentials, wallet/key material, internal
incident evidence, or host-specific procedures in the product repository. If a
document mixes public explanation with private operating detail, split it: keep
the reusable explanation here and move the private procedure or evidence to the
correct private location.

The Markdown renewal inventory records mechanical relocation-review candidates
in `docs/audit/markdown-inventory.jsonl`; see the
[inventory schema](../audit/markdown-inventory-schema.md) before interpreting
those flags.

## Lifecycle classes

Use one lifecycle class when planning or reviewing a file:

| Class | Meaning | Editing rule |
|---|---|---|
| `active-curated` | Current hand-maintained documentation. | Keep accurate against code, CLI, services, and tests. |
| `generated` | Machine-owned output. | Edit the generator/templates/input data, then regenerate. |
| `generated-curated` | Generated structure with intentional curated copy. | Change curated inputs or generator logic; do not casually hand-edit output. |
| `release-history` | Release notes/logs under `docs/releases/`. | Frozen history. Add new entries through the release process; do not rewrite old entries as current documentation. |
| `archive-historical` | Retired historical docs (legacy `docs/archive/` removed 2026-12-22). | Frozen inventory class only; do not recreate an in-repo archive tree. |
| `scenario-corpus` | Scenario evidence under `docs/scenarios/`. | Update only from reproducible live/sealed evidence or state the blocker honestly. |
| `source-adjacent` | Markdown outside `docs/`, beside code or configuration. | Keep short, accurate, and close to the owning component; move detailed documentation to the canonical topic page. |

A design document can be current, partially implemented, parked, superseded, or
rejected. Say so near the top instead of letting aspirational text read as
shipped behavior.

## Where to put new product docs

- Feature docs: `docs/features/<slug>.md` or the existing numbered topic
  catalog page; use `docs/meta/feature-template.md` for standalone feature pages.
- Application/service docs: the canonical area under `docs/apps/` or the more
  specific domain directory when one exists.
- Developer how-tos: `docs/development/` or `docs/developer/` according to the
  existing topic layout.
- Operational runbooks: `docs/ops/`, `docs/deployment/`, or
  `docs/troubleshooting/`, depending on whether the reader is operating a
  service, installing it, or diagnosing a fault.
- Security guidance: `docs/security/`.
- Scenario evidence: `docs/scenarios/`.
- Documentation standards and audit schema: `docs/meta/` or `docs/audit/`.

Before creating a page, check the inventory and the existing topic indexes for
a canonical home. Prefer updating or splitting an existing canonical page over
adding an overlapping one.

## Release notes layout

Release notes are topic-organized running logs under `docs/releases/<year>/`,
for example `docs/releases/2026/consensus_release.log` and
`docs/releases/2026/docs_meta_release.log`. `docs/releases/2026/README.md` is
the per-version entry point, and `docs/releases/2026/MANIFEST.csv` maps the
reorganized historical entries. Older single-version files live under
`docs/releases/<year>/versions/` and are historical.

Use `scripts/release/append-changelog.sh <topic-release-log>` for new entries;
it rejects duplicate entry headers. Do not create a new
`docs/releases/<version>/` directory for current work — that was the pre-reorg
layout.

Release history is evidence, not a current-user guide. When release text
becomes operationally important, copy the current truth into the appropriate
active runbook/reference page instead of rewriting history.

## Generated documentation

Generated files must not be hand-edited. Common examples:

- `docs/cli/commands/*` — generated from the CLI command tree.
- `docs/MASTER_INDEX.md` — generator-framed with curated copy (lists active
  docs only; removed legacy `docs/archive/` paths are omitted from the catalog).
- `cli/README.md` and `cli/CLI_USAGE_GUIDE.md` — generated structure with
  curated copy.
- `docs/reference/record-types.md`, `docs/reference/cli-rpc-route-map.md`, and
  `docs/testing/record-type-test-map.md` — generated documentation mesh.
- `docs/reference/mcp-tool-inventory.md` — generated MCP inventory.
- `scripts/ci/c901-watch-list.md` — generated CI watch list.

Change the generator, template, source metadata, or curated input; then run the
relevant generator/check. The Markdown inventory marks these files as
`generated` or `generated-curated` even when the output lacks a visible marker.

## Feature doc structure

Use `docs/meta/feature-template.md` as the starting point for standalone
feature docs. The standard sections are:

1. Title and one-paragraph description
2. Status and release metadata
3. Implementation details, with code evidence
4. Examples (CLI, API, code) verified against the current tree
5. Operational notes and failure modes

Do not mark a feature complete with a bare checkmark. Status claims need code,
test, service, or scenario evidence.

## Source-adjacent READMEs

README files beside code are entry points, not dumping grounds. They should
usually answer:

- what this component is;
- whether it is active, experimental, reference-only, deprecated, or historical;
- how to run or test it locally;
- where the canonical detailed documentation lives.

If the README is the canonical developer surface, it may be longer, but it still
must be read against the code it describes. Delete or rewrite stale skeletons;
do not leave orientation text that no longer matches the component.

## Link and path rules

- Prefer relative `.md` links over absolute paths.
- Do not link to private workspace paths or private host aliases from product
  documentation.
- If a target file is removed, replace the link or convert it to plain text.
- Avoid duplicating volatile tables (ports, service names, env keys) when an
  authoritative reference already exists; link to the authority instead.
- Run the link checker before committing.

```bash
bash scripts/validate_docs.sh
```

The checker is also wired into the pre-commit hook
(`validate-documentation-links`).

## Renewal workflow

The repo-wide Markdown renewal uses `docs/audit/markdown-inventory.jsonl` as
its census. Regenerate or verify it with:

```bash
python3 scripts/docs/gen_markdown_inventory.py
python3 scripts/docs/gen_markdown_inventory.py --check
```

Final dispositions are assigned only after the relevant read pass:

- `keep`, `update`, `create`, `split`, `merge`
- `archive`, `delete`, `freeze`
- `regenerate`
- `move-to-aitbc-ops`, `move-to-ide-workspace`

A disposition may combine structure and placement, such as
`split+move-to-aitbc-ops`. Evidence for any mass documentation row must list
actual merges, moves, and deletions explicitly.
