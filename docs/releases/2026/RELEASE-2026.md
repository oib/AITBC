# AITBC 2026 — consolidated annual release notes

**Status**: in preparation; not yet tagged or published
**Version**: `2026.0.0`
**Target tag**: `v2026.0.0`
**Freeze window**: Week of December 21, 2026
**Target public export**: December 30, 2026

AITBC 2026 is the single annual release for the 2026 development cycle. It
consolidates the year's security, money-plane, consensus, marketplace,
deployment, documentation, and operability work into one supported release
line. Earlier `v0.x` and `v1.0.0` headings are historical development
windows, not separate supported releases.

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
  Failed proposal gates preserve rejection records, and proposal
  exceptions requeue unsealed transactions. Nonce-gap expiry requires
  state-transition v34 to be active.
- **Marketplace and paid compute**: market offers, GPU inventory, shop
  executors, miner accounting, paid inference containment, escrow binding,
  and buyer protection received correctness repairs.
- **Deployment and fleet operability**: dependency pinning, setup/update
  safety, monitoring truthfulness, backup restore, systemd containment, and
  cross-node operational evidence improved.
- **Public repository hygiene**: the public export pipeline, supply-chain
  vulnerability remediation, documentation indexing, and release accounting
  were consolidated. The project README and setup guides now offer
  clearer paths for customers, GPU providers, island operators, and
  developers.

## Release-shape decision

The annual release is intentionally a curated thematic release note, not an
exhaustive per-commit changelog. The detailed engineering record remains in
the topic logs under this directory and in the issue ledger.

## Cutover checklist

See the [cutover checklist](../RELEASE_PREP.md) for freeze-time verification,
canonical publication, and public export. Legacy tags and release objects
were retired ahead of the freeze; the historical notes remain available.
