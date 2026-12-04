# AITBC documentation

This is the documentation hub for AITBC. For the product overview and
welcome page, see the root [README](../README.md); for the full file
catalog, see the [master index](MASTER_INDEX.md). New to the network:
[getting started](getting-started/README.md), then
[quick start](getting-started/installation/quick-start.md).

## Pick your path

| I am... | Start here |
|---|---|
| New user or operator | [getting-started/](getting-started/) |
| Hub operator | [getting-started/setup-service-selection.md](getting-started/setup-service-selection.md) |
| Shop / GPU provider | [getting-started/mining/miner-quick-start.md](getting-started/mining/miner-quick-start.md) |
| Client / customer | [getting-started/node-quickstart.md](getting-started/node-quickstart.md) |
| Developer | [development/1_overview.md](development/1_overview.md) |
| Security / operations | [security/](security/) or [deployment/](deployment/) |

## Core documentation

- [getting-started/](getting-started/) — installation, configuration, role selection, node quick starts
- [apps/](apps/) — app catalog and per-app landing pages
- [cli/](cli/) — CLI documentation and the CLI command reference
- [cli-option-uncovered.md](cli-option-uncovered.md) — census of CLI options no scenario exercises yet
- [blockchain/](blockchain/) — blockchain node, consensus, networking, operations
- [agent-coordinator/](agent-coordinator/) — agent coordination service docs
- [market/](market/) — market and exchange documentation
- [mining/](mining/) — mining and GPU provider docs
- [reference/](reference/) — service ports, glossary, quick lookup
- [releases/](releases/) — release notes and current [STATUS.md](releases/STATUS.md)
- [scenarios/](scenarios/) — end-to-end usage scenarios (`aitbc` CLI plays)
- [DESIGN_CYCLE.md](DESIGN_CYCLE.md) — current software loop, gaps, and wish list
- [decisions/](decisions/) — dated decisions with their recorded reasons

## Operations runbooks

Operator procedures for the live fleet:

- [Backup & restore](ops/backup-restore.md) — what is backed up, consistent
  live-WAL copies, verification, and the replacement-node restore path.
- [v9 pre-pin checklist](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/v9-pre-pin-checklist.md) — the gate that must
  be green before pinning the v9 authorization height.
- [v14 activation runbook](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/v14-activation-runbook.md) — what activates
  at 46,100, healthy signs, the failure decision tree, and rollback limits.
- [v17 activation runbook](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/v17-activation-runbook.md) — DRAFT for the
  BNT-1 `STATE_TRANSITION_V17_HEIGHT` pin: identical env pin on all five
  hosts, serial restart wave, stamped-version and revived-RPC post-checks.
- [v18 activation runbook](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/v18-activation-runbook.md) — DRAFT for
  the committed-set/apply fix: pre-checks, pin wave, aux-root canary,
  liq/bond test seals, rollback, literal-pin follow-up (Refs #649)
- [Chain reset runbook](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/chain-reset-runbook.md) — DRAFT template for
  the next chain cut: evidence preconditions, the authority-key custody
  gate, rehearsal machinery, freeze→cut→PONR sequence, abort table.
- [Service-unit symlinks](ops/service-unit-symlinks.md) — units are
  symlinks into `/opt/aitbc`; a dirty node checkout mutates live units
  (the node0 `ReadWritePaths` incident) — `git status` is the check.
- [Bridge deposit canary](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/bridge-canary-runbook.md) — staged
  ETH→AIT canary after the shadow window.
- [BRIDGE_RELEASE exercise](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/bridge-release-exercise.md) — DRAFT for
  the V-1-reserved live release: bc-2 lock → relayer confirm →
  authority-signed credit sealed on the target chain → replay
  determinism; ends at sign-off, not execution.
- [Companion island deploy](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/companion-island-deploy.md) — runbook
  skeleton for `bc-2-island-1`: dedicated `aitbc-i2-*` units on hub1 +
  node1 (2-of-2 PBFT), own genesis/env/ports, the `%N.env`-only safety
  rule, and the seal gate the lock exercise depends on.
- [Sell escrow runbook](ops/sell-escrow-runbook.md) — the keyed-escrow
  AIT→ETH sell flow: env keys, the ops-signer-style escrow key slot,
  enable/rollback, and runtime states.
- [Fleet wave runbook](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/fleet-wave-runbook.md) — rolling restarts:
  hold gate, serial one-validator-at-a-time order, readback, ledger.
- [Env orphan cleanup](ops/env-orphan-cleanup-runbook.md) — quarantine
  procedure for `/etc/aitbc` env files whose services have no deployed
  unit (#1549), plus the deploy-vs-retire list for repo-shipped units.
- [Fleet `IS_HUB` semantics](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/fleet-is-hub-semantics.md) — main vs
  island env surfaces, demoted hub1 `EXTRA_SERVICES` hygiene (#1987).
- [Faucet runbook](ops/faucet-runbook.md) — the 3 AIT welcome grant:
  request flow, FAUCET_*/GENESIS_* split, budgets, pause/open, testing.
- [Withdrawal release runbook](ops/withdraw-release-runbook.md) — the
  receipt-gated AIT→ETH release states, the gas policy
  (estimate/margin/cap), and the `withdraw_admin` recovery commands.
- [Node Sepolia wallets](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/node-sepolia-wallets.md) — per-host Sepolia
  key custody (address-only output, 0600 wallet files), faucet funding,
  and the read-only balance check.
- [Messaging-series rollout](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/messaging-series-rollout.md) — the
  combined rollout plan for the messaging series candidate: per-host
  restart order, checks, stop conditions, and rollback.
- [V-5 replay inventory](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/v5-replay-inventory.md) — checkpoint-replay
  plan, verified inputs, and the known height-11 divergence.
- [Escrow routing](ops/escrow-routing.md) — escrow operations must reach
  the node that created the row.
- [Escrow settlement ops](ops/escrow-settlement-ops.md) — the
  lock→settle pipeline and per-alert response for the escrow settlement,
  fork, and v9 alerts.
- [Counter-to-journal recipe](ops/counter-to-journal-recipe.md) — pairing
  a counter change (`prometheus metric`) with the unit's journal lines
  (`system logs --since/--grep`).
- [Manual escrow refund](ops/manual-refund-runbook.md) — the operator path
  for refunding a still-held escrow (no auto-refund sweeper): refundable
  states, the admin refund call, pre-checks, and the double-settlement stop.
- [Proposer failover runbook](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/proposer-failover-runbook.md) — promoting
  hub1 to hub/proposer: PBFT 3-of-4 rules, promote/revert steps, and the
  typed-line drill plan.
- [Failover runbook](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/failover-runbook.md) — the hub→hub1 public
  read-path flip rehearsed in drill R6: preconditions, staging, flip, hold,
  readback, revert, and what it deliberately does not move.
- [Legacy escrow residue payout](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/legacy-escrow-residue-payout.md) —
  the Option-A batch runbook: one authority-signed ESCROW_RELEASE per
  legacy custody account, paid to the provider in the sealed lock.
- [First-sweep observation](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/first-sweep-observation.md) — the
  read-only checker for the first sealed ESCROW_FEE_SWEEP: signer,
  recipient, remainder equality, custody zero, and cross-host agreement.
- [Native energy rate guard deploy](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/native-energy-rate-guard-deploy.md) —
  hub-ordered deploy/rollback for the SD-7 POST band, textfile metrics and
  alert rules.
- [Ops signer rollout](ops/ops-signer-runbook.md) — wallet creation, funding,
  credential, allow-list, unit install, canary and rollback for
  `aitbc-ops-signer` (all operator-owned steps);
  [install checklist](ops/ops-signer-install-checklist.md) — the same steps
  as a numbered command/expect/stop list.
- [Follower API key](ops/follower-api-key.md),
  [peer keys](ops/peer-keys.md),
  [island subscription check](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/island-subscription-check.md),
  [pricing / energy / exchange](ops/pricing-energy-exchange.md),
  [exchange public endpoints](ops/exchange-public-endpoints.md) — the two
  GET-only nginx aliases for the read-only order book page;
  [website version.json proposal](archive/ops/website-version-json.md) — a
  docs-only proposal for surfacing the hub checkout commit to the site
  footer via a gitignored file written by an operator-installed
  post-merge hook (not implemented).
- [Messaging operability](ops/messaging-operability.md) — the
  `aitbc_messaging_*` metrics, the checkpoint index digest, what each
  alert means and the first read-only commands for it (MSG-6).
- [MCP agent-economics tools](ops/mcp-agent-economics-tools.md) — SPEC
  (Refs #657): typed dry_run/confirm wrappers for the revived
  `/v1/agent-staking/*` and `/v1/bounty/*` operator-signed surfaces.

## Security

- [Security overview](security/SECURITY.md),
  [bridge custodian model](security/bridge-custodian.md),
  [key escrow threshold](security/KEY-ESCROW-THRESHOLD.md),
  [remediation plan](archive/security/remediation-plan.md) and its
  [testing procedures](archive/security/testing-procedures.md).
- [Website CSP proposal](ops/website-csp-proposal.md) — a docs-only
  Content-Security-Policy draft for the hub website: report-only first,
  with the inventory of inline scripts/handlers/styles that block a
  strict policy (not applied; needs an operator-gated nginx change).
- [Messaging RPC nginx limits](ops/messaging-nginx-limits.md) — the
  per-IP limiting layers on the messaging read endpoints (in-app
  `rate_limit` keying, trusted-proxy inputs, the direct-port spoofing
  caveat on `0.0.0.0` binds) and the `limit_req_zone` proposal —
  **applied on hub 16 Oct 2026** (zone `messaging_rpc` covering
  `/rpc/messaging/*` and `/explorer-api/api/messages*`); follower
  `0.0.0.0:8202` binds remain uncovered.
- [Explorer API nginx limits](ops/explorer-api-nginx-limits.md) — the
  `explorer_api` `limit_req` zone on the generic `/explorer-api/` read
  surface (PI-EX-001 nginx layer) — **applied on hub 6 Nov 2026**.
- [Messaging spam economics](features/messaging-spam-economics.md) —
  MSG-9 measured storage growth, the cost model for spam at the current
  fee, and ranked non-consensus mitigations (report only).
- Audits: [security audit summary](archive/security/security_audit_summary.md),
  [CLI audit findings](archive/security/aitbc-audit-4-cli-findings.md),
  [audit framework](security/4_security-audit-framework.md),
  [chaos testing](archive/security/3_chaos-testing.md),
  [fixes summary](archive/security/SECURITY_FIXES_SUMMARY.md).

## Reference

[Index](reference/README.md) —
[record types](reference/record-types.md),
[all routes](reference/all-routes.md),
[packages](reference/packages.md),
[repository structure](reference/REPOSITORY_STRUCTURE.md),
[plugin spec](reference/PLUGIN_SPEC.md),
[backend](reference/backend.md).
Also: [glossary](reference/GLOSSARY.md), [quick reference](reference/QUICK_REFERENCE.md),
[fleet roles](deployment/fleet-roles.md), [features](FEATURES.md),
docs [changelog](archive/CHANGELOG.md) (retired docs-only log — history lives in
[releases/](releases/)), [type checking](development/TYPE_CHECKING.md),
[support](support.md).

## Development

[Index](development/README.md) —
[project guidelines](archive/development/PROJECT_GUIDELINES.md),
[API reference](development/api_reference.md),
[validation patterns](development/validation-patterns.md),
[coordinator-api exports](archive/development/coordinator-api-exports.md),
[CLI packaging plan](archive/development/CLI_PACKAGING_PLAN.md),
[workspace strategy](archive/development/workspace/WORKSPACE_STRATEGY.md).
GPU work: [refactoring guide](archive/development/gpu/REFACTORING_GUIDE.md),
[benchmarks](archive/development/gpu/benchmarks.md),
[CUDA analysis](archive/development/gpu/cuda_performance_analysis.md),
[research findings](archive/development/gpu/research_findings.md).
Testing: [infrastructure](testing/test-infrastructure.md),
[coverage requirements](testing/TEST_COVERAGE_REQUIREMENTS.md),
[usage guide](testing/USAGE_GUIDE.md),
[staking test plan](archive/testing/staking_test_plan.md).
Docs standards live under [meta](meta/README.md) — start with
[writing-docs](meta/writing-docs.md); UI notes in
[theming](ui/theming.md).

## Services and components

- Agent layer: [agent-coordinator docs](agent-coordinator/README.md) —
  [coordinator operator guide](agent-coordinator/OPERATOR_GUIDE.md),
  [CLI](agent-coordinator/CLI.md),
  [API](agent-coordinator/API.md),
  [router architecture](agent-coordinator/ROUTER_ARCHITECTURE.md),
  [signed envelopes](agent-coordinator/agent-signed-envelopes.md),
  [SDK new methods](agent-sdk/NEW_METHODS.md).
- Per-app docs: [node observability](apps/blockchain-node/observability.md),
  [exchange integration](apps/exchange/exchange-integration.md),
  [explorer CLI tools](apps/explorer/CLI_TOOLS.md),
  [GPU monetization](apps/market/gpu_monetization_guide.md),
  [wallet daemon](apps/wallet/wallet.md).
- Architecture: [active apps](architecture/active_apps.md),
  [agent-service DI](archive/architecture/agent-service-di-architecture.md).
- Deployment/infra: [SLA monitoring](deployment/sla-monitoring.md),
  [monitoring setup](infrastructure/monitoring-setup.md),
  [app-shell classification](archive/infrastructure/app-shell-classification.md).
- Market: [advanced features](market/advanced-market/01-overview.md),
  [Nemotron cloud inference](market/nemotron-quick-start.md).
- Design: [design system](archive/design/DESIGN_SYSTEM.md).
- Governance: [governance service docs](governance/README.md),
  [DAO framework](blockchain/governance/openclaw-dao-governance.md),
  [GPU registration](contracts/GPU-REGISTRATION.md),
  [agent spend-policy design docs](account-abstraction/README.md)
  (design-only, not implemented).

## Component READMEs

Library and tooling READMEs that sit beside their code:

- Core package `aitbc/`:
  [agent_bridge](../aitbc/agent_bridge/README.md) /
  [src](../aitbc/agent_bridge/src/README.md),
  [async_helpers](../aitbc/async_helpers/README.md),
  [blockchain](../aitbc/blockchain/README.md),
  [config](../aitbc/config/README.md),
  [crypto](../aitbc/crypto/README.md),
  [data_layer](../aitbc/data_layer/README.md),
  [database](../aitbc/database/README.md),
  [fusion](../aitbc/fusion/README.md),
  [log_utils](../aitbc/log_utils/README.md),
  [middleware](../aitbc/middleware/README.md),
  [network](../aitbc/network/README.md),
  [oracles](../aitbc/oracles/README.md),
  [training_setup](../aitbc/training_setup/README.md),
  [utils](../aitbc/utils/README.md).
- Shared packages: [packages](../packages/README.md),
  [aitbc-shared](../packages/aitbc-shared/README.md),
  [agent-core](../packages/py/aitbc-agent-core/README.md),
  [crypto](../packages/py/aitbc-crypto/README.md),
  [errors](../packages/py/aitbc-errors/README.md).
- Tooling: [scripts](../scripts/README.md),
  workflow automation lives in the companion `aitbc-ops` repository;
  [mcp-server](../mcp-server/README.md),
  [tests](../tests/README.md) and
  [verification](../tests/verification/README.md).
- Other: [contracts/governance](../contracts/governance/README.md),
  [website](../website/README.md) and
  [vendor assets](../website/vendor/README.md),
  [examples/nginx](../examples/nginx/README.md).

## Status

AITBC is under active development. Core blockchain, coordinator, wallet,
market, and CLI services are implemented and run on the public island at
`hub.example.net`. For a component-by-component view, see
[releases/STATUS.md](releases/STATUS.md).

## Navigation

- [Master Index](MASTER_INDEX.md) — directory and key file catalog
- [Writing docs](meta/writing-docs.md) — placement rules (product repo vs
  `aitbc-ops` vs IDE workspace), lifecycle classes, and where new docs go
- [Markdown inventory](audit/markdown-inventory.jsonl) — census of every
  Markdown-like file with lifecycle class and placement-review flags
  (schema: [audit/markdown-inventory-schema.md](audit/markdown-inventory-schema.md))
- [Docs refresh audit](archive/audit/DOCS_REFRESH_AUDIT.md) — closed record of the August 2026 refresh (historical)
- [Service Ports](reference/SERVICE_PORTS.md) — authoritative port reference

---

Orphan check: `scripts/docs/check_orphan_docs.py` fails the commit when a
new `.md` file has no inbound link outside the expected groups.
