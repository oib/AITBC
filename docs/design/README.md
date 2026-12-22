# Design documents

Technical design docs and option papers. For dated operator choices and
ADRs see [decisions/](../decisions/) instead — this directory holds the
designs themselves. Archived option papers and templates live under
[../archive/README.md](../archive/README.md) (historical design notes under `archive/design/`).

| Document | Status (from the doc itself) |
|---|---|
| [consensus-valve-justification-barrier.md](consensus-valve-justification-barrier.md) | Draft for AD review — Phase-2 #1268 QC-barrier spec (verifiable unlock justification); propose-only, no implementation |
| [consensus-valve-uc-implementation-plan.md](consensus-valve-uc-implementation-plan.md) | Draft for AD review — UC barrier implementation plan (components, tests, rollout); propose-only, no code |
| [bridge-state-root-grandfathering.md](bridge-state-root-grandfathering.md) | Design + audit tooling on main; no consensus code |
| [block-scoped-account-state.md](block-scoped-account-state.md) | Implemented as the v26 rung (#2186, dormant at `STATE_TRANSITION_V26_HEIGHT`); premise-check reference for arming |
| [gossip-ws-chain-demux.md](gossip-ws-chain-demux.md) | Phase 1 implemented (RPC-GOSSIP-CHAIN-DEMUX-1 / #1159); Phase B gated on megaplan sign-off |
| [eth7-escrowed-sell-flow.md](eth7-escrowed-sell-flow.md) | Phase 1 implemented (ETH-10) |
| [eth8-exchange-page.md](eth8-exchange-page.md) | Phase 1–2 shipped; phase 3 (funded settlement) unimplemented |
| [key-custody-proposal.md](key-custody-proposal.md) | Proposal, 2026-10-12 — not executed |
| [msg1-onchain-messaging.md](msg1-onchain-messaging.md) | Approved with amendments (director, 2026-10-15) |
| [msg2-votes-moderation.md](msg2-votes-moderation.md) | Accepted with amendments (director review) |
| [msg8-direct-messages.md](msg8-direct-messages.md) | Draft for director review |
| [multisig-accounts.md](multisig-accounts.md) | Design only (MULTISIG-ACCOUNTS-1); decisions owed — threshold, signers, activation timing |
| [node-held-wallet-access.md](node-held-wallet-access.md) | Implemented behind a flag (SEC-2, 2026-10-13) |
| [v14-aux-root-nondeterminism.md](v14-aux-root-nondeterminism.md) | Confirmed live defect (bc-2, 28 Oct) — remediation pending (candidate v18); LIQUIDITY_\*/BOND_\* + `/v1/staking/*` STAKE_\* unsealable meanwhile |
| [v18-deterministic-committed-apply.md](v18-deterministic-committed-apply.md) | Decided by operator (Card 6 = A — fix) — remediation spec for the implementation lane (Refs #649); activation not yet scheduled |
| [shared-transfer-ledger.md](shared-transfer-ledger.md) | Decided — ledger routes hosted inside the designated rpc (hub prod, hub1 dev); no new unit (Refs #696); implementation pending |
| [v3-side-table-root-shadow.md](v3-side-table-root-shadow.md) | Frozen v14 spec — live since shared activation; v15 arm removes `edge_node_registration` |
| [v9-unsigned-protocol-transfers.md](v9-unsigned-protocol-transfers.md) | Audit + options paper; BNT-2 took option 3, v17 resolution implemented (staking + bounty) |
