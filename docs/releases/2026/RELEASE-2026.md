# AITBC 2026 — consolidated annual release notes

**Status**: in preparation
**Version**: `2026.0.0`
**Target tag**: `v2026.0.0`
**Target public export**: December 30, 2026

AITBC 2026 is the single annual release for the 2026 development cycle. It
consolidates the year's security, money-plane, consensus, marketplace,
deployment, documentation, and operability work into one supported release
line. Earlier `v0.x` headings in this repository are historical development
windows, not separate currently supported releases.

## Major themes

- **Money-plane correctness**: escrow release/refund/settlement evidence is
  chain-led; payment recovery is idempotent; market cancellation/refund
  recovery paths are explicit; paid execution does not begin before escrow
  lock finality.
- **Security perimeter hardening**: service authorization matrices, API-key
  handling, trusted-proxy behavior, memory-service tenant isolation,
  credential handling, and fail-closed input validation were tightened.
- **Consensus and chain operations**: validator rotation, mempool nonce
  handling, chain import/export, backup/restore, fork/finality evidence, and
  settlement sweeps were hardened.
- **Marketplace and paid compute**: market offers, GPU inventory, shop
  executors, miner accounting, paid inference containment, escrow binding,
  and buyer protection received correctness repairs.
- **Deployment and fleet operability**: dependency pinning, setup/update
  safety, monitoring truthfulness, backup restore, systemd containment, and
  cross-node operational evidence improved.
- **Public repository hygiene**: the public export pipeline, supply-chain
  vulnerability remediation, documentation indexing, and release accounting
  were consolidated.

## Release-shape decision

The annual release is intentionally a curated thematic release note, not an
exhaustive per-commit changelog. The detailed engineering record remains in
the topic logs under this directory and in the issue ledger.

## Cutover checklist

The binding operational checklist is
[`../RELEASE_PREP.md`](../RELEASE_PREP.md). Legacy tag deletion is an
operator-approved destructive step and is not part of normal development.
