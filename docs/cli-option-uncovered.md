# Unexercised CLI options — canonical list

**Last Updated**: 2026-12-22

Dated **snapshot** from the OPTION-DOCS-1 census — kept as the row-citation
source for scenario coverage issues. This file is **not** auto-regenerated when
the CLI changes; counts below reflect the census that produced this copy unless
someone reruns the tooling and commits a refresh.

## On this page

- [What this list means](#what-this-list-means)
- [Regenerate or refresh](#regenerate-or-refresh)
- [Coverage by CLI group](#agent--0-unexercised-3-)

## What this list means

**Unexercised** means no scenario playbook step is recorded as exercising that
flag. Secret-value flags (🔒) are listed separately and are intentionally
left out of scenario drills.

Legend: 🔒 = secret-value flag, intentionally unexercised.
**1 non-secret unexercised, 120 secret-excluded.** *(census snapshot — verify before reuse.)*

Related: [scenario coverage README](scenarios/README.md), [required-flags play](scenarios/80_required_flags.md).

## Regenerate or refresh

On a dev checkout (`node2` or `hub.aitbc` under `/opt/aitbc`):

```bash
cd /opt/aitbc
export TMPDIR=/nvme-tmp/ptmp   # on node2; optional elsewhere
/opt/aitbc/venv/bin/python scripts/dev/option-coverage.py \
  --out /tmp/SCENARIO-COVERAGE-OPTIONS.md
```

Prerequisites: `tasks/progress/SCENARIO-PLAY-1/census.json` plus the newest
`cli-tree-*.json` in that directory (from the SCENARIO-PLAY-1 census pipeline).
The script writes a **staging** report; copy the relevant sections into this
committed snapshot when you refresh OPTION-DOCS-1 counts.

## `agent` — 0 unexercised (+3 🔒)

## `agent-comm` — 0 unexercised (+9 🔒)

## `agent-msg` — 0 unexercised (+8 🔒)

## `agent-task` — 0 unexercised (+3 🔒)

## `ai` — 0 unexercised (+6 🔒)

## `auth` — 0 unexercised (+3 🔒)

## `bridge` — 0 unexercised (+5 🔒)

## `crosschain` — 1 unexercised (+3 🔒)
- `aitbc crosschain bridge` --wait

## `energy` — 0 unexercised (+9 🔒)

## `exchange` — 0 unexercised (+7 🔒)

## `exchange-island` — 0 unexercised (+3 🔒)

## `genesis` — 0 unexercised (+4 🔒)

## `governance` — 0 unexercised (+3 🔒)

## `gpu-onchain` — 0 unexercised (+3 🔒)

## `ipfs` — 0 unexercised (+3 🔒)

## `market` — 0 unexercised (+4 🔒)

## `messaging` — 0 unexercised (+16 🔒)

## `operations` — 0 unexercised (+3 🔒)

## `system` — 0 unexercised (+1 🔒)

## `transactions` — 0 unexercised (+2 🔒)

## `wallet` — 0 unexercised (+22 🔒)
