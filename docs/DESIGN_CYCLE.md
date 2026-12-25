# AITBC closed design cycle — current state, gaps, wish list

**Date:** 2026-12-22 (snapshot refreshed; fleet behavior unchanged unless noted in `releases/STATUS.md`)
**Scope:** live five-node network (`<hub-node>` hub + `<node2>` shop/miner + `<customer-node>` customer + two additional followers incl. `<replica-node>`) on gitea `main`
**CLI:** `aitbc` 2026.0.0 (`python -m aitbc_cli.core.main`; package `cli/aitbc_cli`)
**Unit system:** 1 AIT = 36_000_000 compute-units

This is the product picture used to keep `docs/scenarios/` honest. Scenarios are operator plays of **what the software actually does today**, not a catalog of planned releases. The wish list is what is missing to close the economic loop.

---

## 1. What AITBC is supposed to be

AITBC is a **decentralized market for AI compute**. Tokens buy GPU time; GPU time produces verifiable results; results settle on-chain; reputation and governance feed the next job.

Three roles, two config axes (`BLOCKCHAIN_MODE` × `MARKET_ROLE`):

| Role | Typical node | Job |
|------|--------------|-----|
| **Hub** | `<hub-node>` | Produce blocks, run coordinator / exchange / discovery / explorer |
| **Shop** | `<node2>` | Advertise GPUs, run miner + edge, execute jobs, publish market offers |
| **Client** | hub CLI or a follower | Hold AIT, submit jobs, trade, inspect results |

A single machine can combine roles. Services are selected by `setup.sh` from those two axes (see `docs/getting-started/setup-service-selection.md`).

The intended **closed cycle**:

```
tokens → discover compute → submit paid job → escrow
     → shop executes on GPU → result + receipt
     → ESCROW_RELEASE on-chain → reputation
     → provider restakes / relists → next job
```

That is the cycle the software design should close. Everything else (bridge, exchange, islands, TEE, ZK, DAO grants) either **feeds** that loop or is **parked until the loop is boring**.

---

## 2. What works today (snapshot: Dec 2026, five-host fleet; see [STATUS.md](releases/STATUS.md) for live flags)

Proven on the fleet (see the IDE-local `LIVE_VALIDATION_SUMMARY.md` and scenario 34):

1. **Wallets.** `aitbc wallet create/list/balance/send`. File wallets and daemon wallets merge in `wallet list`. (`stake` writes return 410 since v9 — see item 10.)
2. **Chain.** Hub produces blocks (PoA). Shop follows over P2P (`aitbc-blockchain-p2p`). After a fork at height 6815, shop was reset and heads match.
3. **Unpaid jobs.** Hub `POST /v1/jobs` (or `aitbc ai submit`) → shop miner completes on Ollama (`llama3.2:3b`).
4. **Paid jobs + escrow.** `aitbc --api-key $JWT ai submit --payment 1.0 --wallet genesis --provider-address …` → `payment_status: escrowed` → miner runs → `released` → `ESCROW_RELEASE` on-chain (0.975 AIT after fee).
5. **GPU market offers.** `aitbc market offer --service-type ollama --model-or-variant llama3.2:3b --price 0.001 --unit per_1k_tokens --gpu-device 0` writes a `GPU_MARKET` tx and a hub listing. `aitbc market list --service-type ollama` sees it.
6. **Local GPU inventory.** `aitbc gpu list-gpus` / `aitbc gpu discover` against `aitbc-gpu` (8101).
7. **Explorer / monitoring.** `aitbc explorer chain-head`, `aitbc explorer network-stats`.
8. **Pool hub.** `aitbc pool-hub status` / `sla` work from hub and shop. Single authority (operator decision 2026-09-14): the shop miner registers and heartbeats the **hub** pool hub via `POOL_HUB_URL=https://hub.example.net/pool-hub`; `<node2>`’s local `aitbc-pool-hub` is stopped/disabled (unit symlink kept for re-enable). Hub’s collect pass shows `aitbc-miner-1` at `uptime_pct=100` and fleet status `healthy`; the pre-repoint stale registration and `test-miner-xyz` were deleted from the pool-hub DBs (no deregister API exists). SLA collection: `POOLHUB_ENABLE_SLA_COLLECTION=true` on hub, per-miner metrics/violations persist, and `sla --miner/--violations` plus `dashboard shop` render them.
9. **Bridge health + input validation.** `aitbc bridge health`; malformed `lock`/`confirm` return HTTP 422.
10. **Agent-stake / bounty economics (V23-42).** Operator-signed `/rpc/agent-staking/*` and `/rpc/bounty/*` routes live on hub (the escrow-moving write paths — `stake`/`add`/`unbond`/`complete` and bounty `deploy`/`submit`/`verify`/`dispute`/`expire` — are retired since v9 and return 410; see design/v9-unsigned-protocol-transfers.md). `POST /rpc/agent-staking/stake` debits a staker and creates an `agent_stake` row; `add`, `unbond`, `complete`, `performance`, `distribute`, and `claim-rewards` are wired. Bounty `deploy`/`submit`/`verify`/`dispute`/`expire` move real `Account.balance`. Live-validated 2026-08-24 with a funded test wallet.
11. **Most beginner CLI groups** (`wallet`, `transactions`, `ai`, `mining`, `reputation`, `agent`, `agent-comm`, `ipfs`, `security`, `analytics`, `governance status`, `exchange-island` orderbook/rates) return live or honest-simulated data.

12. **Paid agent-to-agent delegation.** `aitbc agent-task hire` (buyer) → registry discovery → `agent-msg` TaskRequest/Quote/Accept → buyer-signed escrow lock on-chain via the coordinator → provider executes (whisper/ffmpeg/ollama/ipfs) → TaskResult CID → ESCROW_RELEASE + TaskPaid. Partial billing: buyer locks `max_price`, provider bills its quote, chain refunds the remainder. Timeout path auto-refunds. Live-validated 2026-09-13 (`<replica-node>` → `<node2>` whisper; see scenario 54).

This is a **working inner loop**: a funded customer can buy a GPU inference job from a shop and the shop gets paid on-chain.

---

## 3. The cycle, step by step — implemented vs gap

| Step | Intended | Today | Gap |
|------|----------|-------|-----|
| 0. Acquire AIT | ETH on-ramp | Treasury (genesis) wallet / manual `wallet send`; Exchange `buy` still keystore-gated. | Customer onboarding |
| 1. Discover compute | Market UI + CLI, reputation-ranked | `aitbc market list` reputation-sort live; `aitbc ai submit --min-reputation` live. Web UI still defaults to mock (P1.2 in progress). | Partial — P1.2 |
| 2. Submit paid job | One CLI command, JWT or wallet-native auth | CLI wallet-signed JWT via `aitbc auth login`; `aitbc ai submit` falls back to it. `--api-key` still accepted. Web UI may require API key setup. | Done for CLI |
| 3. Escrow | On by default, payment escrow live | Live paid jobs **do** escrow and release. `escrow_enabled` defaults to `True` and `STATUS.md` no longer lists `False` | Done |
| 4. Match to miner | Stake + reputation + capacity | Shop miner registers and heartbeats to the **hub** pool hub (`miners_online > 0`); `<node2>`’s local pool-hub instance is disabled — hub is the single SLA authority | Done |
| 5. Execute | Ollama / Whisper / FFmpeg on edge | Ollama, Whisper and FFmpeg services are live; `aitbc market offer/run/transcribe/process` validated; default miner offers include all three. | Done |
| 6. Verify result | ZK + TEE attestation | TEE: registered enclave allowlist, owner-locked registration, `auto_attested` removed; unregistered/self-consistent quotes are `self_consistent` and do **not** release. ZK: new `receipt_model` circuit proves a committed deterministic model (`linear-1`) executed on committed input and produced committed output; `computation_correct` is only `True` when public signals match coordinator-derived values. `receipt_public` remains a receipt-binding artifact and does not imply computation correctness. | Partial -- trust model improved; independent roots still future work |
| 7. Settle | Signed `ESCROW_RELEASE` | Live, signed by the dedicated non-genesis settlement key `0x477737bd028eeb38350c58e62f7a766ac061ce2e`. Fee ~2.5%. Release is refused up front when the settlement key and `ESCROW_RELEASE_ADDRESS` disagree, and a release that does not settle on-chain now reports `success: false` / `settlement_status: unsettled` instead of a silent no-op. | Done (multi-party key ceremony still future work) |
| 8. Reputation | Auto-update + ratings in matching | `aitbc reputation *` works against coordinator. `acquire_next_job` enforces `min_reputation` and prefers higher-reputation online miners. | Done |
| 9. Reinvest | Auto-stake / capacity | `aitbc reinvest policy/simulate` and `--auto-reinvest-pct` live; not yet fully automatic. (`aitbc wallet stake` writes return 410 since v9 — see row 11.) | Done |
| 10. Govern | Token-weighted votes change params | `aitbc governance propose/vote/execute` live-validated end-to-end on hub; parameter changes are on-chain after timelock. | Done |
| 11. Agent stake / bounty | Stake on agent wallets; bounty contracts with on-chain reward locks | V23-42 routes live on hub; operator-signed; `Account.balance` debits/credits on create/add/complete and deploy/verify/expire; memos for performance/distribute/claim. Live-validated 2026-08-24. | Done |
| Sync | Followers never fork | Shop forked at 6815; `import_block` now treats unknown parent as divergence; P2P is up; `aitbc sync status --hub-url` alerts on gap/hash mismatch | Operational health |
| Cross-chain | ETH ↔ AIT | Bridge RPC + `aitbc bridge *`. Merkle proof and multi-sig default **off**. Exchange is `simple_exchange` on 8106. [Native HTLC settlement](contracts/htlc.md) is retired. | Production bridge defaults |

---

## 4. Current software map (maturity)

Legend: **live** = running on hub and/or shop · **partial** = code complete, flags/defaults off or not in the job loop · **sim** = CLI falls back to deterministic simulation · **parked** = roadmap / archived

### Live inner loop

| Piece | Port / unit | CLI | Notes |
|-------|-------------|-----|-------|
| Blockchain node + RPC | 8202 | `aitbc blockchain`, `aitbc explorer`, `aitbc transactions` | Hub binds 8202 to localhost; public path is nginx |
| P2P / sync | 8200 | `aitbc network`, `aitbc sync` | Shop P2P now active |
| Coordinator API | 8203 | `aitbc ai` | JWT Bearer required for jobs |
| Wallet daemon | 8108 | `aitbc wallet`, `aitbc account` | |
| Miner | systemd `aitbc-miner` | `aitbc mining` | Heartbeats to shop coordinator |
| GPU service | 8101 | `aitbc gpu` | |
| Edge | 8111 | `aitbc edge` | |
| Market | 8102 / hub `/v1/market` | `aitbc market` | GPU/software bundles (live). The `aitbc market` chain-listings group has been removed from the CLI |
| Explorer | 8100 | `aitbc explorer` | |
| Pool hub | 8210 / `/pool-hub/` | `aitbc pool-hub` | Runs on **hub only** (single authority since 2026-09-14; `<node2>`'s local instance disabled). SLA collector runs every 300s when `POOLHUB_ENABLE_SLA_COLLECTION=true`; writes `sla_metrics`/`sla_violations`, opens+resolves violations on heartbeat uptime/response/completion thresholds |

### Live but beside the inner loop

| Piece | Port | CLI | Notes |
|-------|------|-----|-------|
| Exchange | 8106 | `aitbc exchange-island`, `aitbc exchange` | `simple_exchange` + API key. Signed-order writes are versioned at `/v1/exchange/*`; the `/api/*` spellings are deprecated legacy aliases |
| Governance | 8105 | `aitbc governance`, `aitbc operations governance` | `operations` is deprecated and hidden from `aitbc --help` |
| Agent coordinator | 8107 | `aitbc agent-comm`, `aitbc agent-msg`, `aitbc agent-task` | Hub-only. Paid A2A delegation live (2026-09-13): typed TaskRequest/Quote/Accept/Result/Paid payloads ride `agent-msg`; `POST /v1/tasks/submit` locks a buyer-signed escrow via `/rpc/escrow/create`, provider executor (`AGENT_EXECUTOR_ENABLED` on the miner) quotes/executes and calls `/v1/tasks/{id}/complete` for the on-chain release; `escrow_expiry_sweeper` refunds unanswered tasks on timeout. `GET /v1/tasks/{id}/escrow` + `/v1/tasks/escrow-config` expose escrow state and the settlement wallet to remote buyers. |
| Trading | 8104 | `aitbc trade` | Inter-chain offers |
| Event bridge | 8205 | `aitbc bridge start/stop` | Not the lock/confirm RPC |
| IPFS surface | local files | `aitbc ipfs` | Filesystem CID store fallback; production runs the **island** Kubo daemon (`aitbc-island-ipfs`, private swarm :4002, API :5002), not the old public `aitbc-ipfs` |
| IPFS hosting (market) | island :4002/:5002 | `aitbc market host`, `aitbc market hosting-status`, `aitbc market download` | First-class offer (`ipfs/ipfs-host`, per-day): buyer escrow → provider miner pins the CID on its island daemon → `provider_confirmed` on the job → unpin on terminal state. Per-customer disk quota enforced provider-side. |
| Oracle | local files | `aitbc oracle` | Announces local CIDs |

### Partial / simulated / parked

| Piece | State |
|-------|--------|
| Multi-validator PoA / PBFT | MultiValidatorPoA is the live consensus with a 4-validator set; PBFT voting enabled together with the view-change protections (`PBFT_VIEW_CHANGE_HEIGHT` — never one without the other, #5319). Soak test added (1000 rounds + partition/PBFT). |
| Bridge merkle proofs / multi-sig | Implemented, production defaults false |
| ZK circuits (`apps/zk-circuits`) | ~~Ceremony keys exist; not in job verification~~ Fixed — `receipt_public` receipt binding and new `receipt_model` deterministic model-execution proof are required for high-value jobs, live-validated 2026-08-25. `receipt_public` proves the miner's self-reported result fields hash consistently; `receipt_model` proves the committed model executed on the committed input produced the committed output. Open-ended LLM semantic correctness is not proven. |
| TEE / confidential | ~~CLI `aitbc tee`, `aitbc confidential` — not in job pipeline~~ Fixed — TEE attestation is required and verified for confidential jobs (§3 step 6, §7 P2.2). Identity-pinning landed 2026-08-24 (`QuoteGenerator` no longer derives a key from `enclave_id`; the coordinator pins verification to a registered `EnclaveIdentity`) plus stable signing-key plumbing (`aitbc tee attest --key-file` / `keygen`). Still partial in practice: no live miner has registered a stable enclave key yet, so registry-pinning has no live caller and no production traffic has exercised a real (non-coordinator-self-attested) quote. The `aitbc tee` group is registered again in `main.py` (scenarios 39/44/46); hardware-backed attestation remains deferred — current validation uses the simulated/self-consistency paths. **Removed #2375 (21 Nov 2026):** no enclave hardware will exist; the whole TEE surface is deleted. |
| Agent SDK IPFS/oracle | Wraps `aitbc ipfs` / `aitbc oracle` |
| Messaging | `aitbc messaging` often simulated on shop |
| Bond / reinvest / economics / grants / plugin / platform / compliance | CLI groups exist; roadmap v0.11–v0.16 |
| Market web | Mock-first (`VITE_MARKET_DATA_MODE`) |
| `ai-engine`, whisper, ffmpeg | Optional, not auto-enabled |
| STATUS.md rows v0.11–v1.0 | Planned; many already have CLI shells |

Architecture docs (`docs/architecture/1_system-flow.md`, `active_apps.md`) still mention `aitbc-cli.sh`, Tendermint `26657`, and v0.5.0 dates. Treat `README.md` + this file + `docs/getting-started/setup-service-selection.md` as the current picture.

---

## 5. Scenario vs CLI inventory

There are **36** scenario files under `docs/scenarios/` plus this design note.

**Rule:** every scenario play is driven by `aitbc`. Curl, `journalctl`, and `pytest` are allowed only as **validation** after the CLI step, never as the primary play.

| Band | Role | CLI-first? |
|------|------|------------|
| 01–20 | Beginner feature plays | Yes (11 was SDK-only; now CLI `ipfs`/`oracle` first) |
| 21–27 | Operator / live shop verification | Rewritten onto `aitbc start/system/bridge/ai/gpu/market/mining` |
| 28–33 | Hardening that lives in tests | CLI probe first; `pytest` as named verification |
| 34, 36 | Two-node product path | Yes (`ai`, `market`, `wallet`, `bridge`, `exchange-island`, `pool-hub`) |
| 35 | Background-task logging | `aitbc system` / `aitbc agent-comm` + journal validation |

CLI groups **without** a dedicated scenario (do not invent plays for them until they are in the live loop): `bond`, `bootstrap`, `cluster`, `coin-requests`, `confidential`, `contract`, `deploy`, `developer`, `economics`, `grant`, `performance`, `platform`, `plugin`, `reinvest`, `resource`, `script`, `trade`, `workflow`. (`tee` is registered and covered by scenarios 39/44/46; `bond` by 37/48.)

Duplicate CLI surfaces to be honest about:

- `aitbc market` — the only market surface; `aitbc market` (chain listings) was removed from the CLI and `aitbc operations` has no market subgroup
- `aitbc governance` vs `aitbc operations governance` (`operations` deprecated/hidden)
- `aitbc ai` vs `aitbc operations ai` (`operations` deprecated/hidden)
- `aitbc gpu` (local service) vs `aitbc gpu-onchain` (on-chain records) vs `aitbc edge` (edge service proxy)
- `aitbc blockchain` is the single registered chain group; `aitbc chain` is not registered (`cli/aitbc_cli/core/main.py`)

Scenarios use the **live** group: `market` for shop GPU offers, `ai` for jobs, `governance` for service status, `operations governance` only where the RPC vote path is required.

### Deprecated/removed CLI surfaces — resolved

The `--show-deprecated` gate is gone: `cli/aitbc_cli/core/surface_policy.py` (and `validated_group.py`) no longer exist, there is no `VALIDATED_COMMANDS` allowlist, and every registered group runs without a flag — `aitbc pool-hub status` works as-is. What remains: the legacy `aitbc operations` group (`ai`, `agent`, `governance` subgroups) is `hidden=True, deprecated=True` in `cli/aitbc_cli/commands/operations.py` — still invocable, but hidden from `aitbc --help`; use the canonical `ai`/`agent`/`governance` groups instead. The `aitbc market` group was removed from `cli/aitbc_cli/core/main.py` entirely — `aitbc market` is the only market surface. `cli/tests/test_cli_surface.py` covers the current surface.

---

## 6. Gaps that keep the cycle from closing

### Product / economics

1. No real customer on-ramp (ETH→AIT `buy` still keystore-gated).
2. Reputation is queryable but does not rank miners or offers.
3. No automatic provider reinvestment or performance bonds (CLI shells only).
4. Fee market is fixed; dynamic pricing was deprecated in v0.5.0.
5. ~~Hub pool does not see shop miners (`miners_online: 0`).~~ Fixed — shop miner heartbeats to hub pool hub.
6. Result verification is improved but still not fully independent: `receipt_model` proves a committed deterministic model executed on a committed input and produced a committed output, and `computation_correct` is only `True` when the proof's public signals match coordinator-derived values. `receipt_public` does not imply computation correctness. TEE requires a registered enclave from an owner-locked allowlist and rejects `auto_attested` / unregistered / self-consistent quotes for release. No independent manufacturer attestation root or open-ended model-semantic proof yet. Was: ~~Result verification is “coordinator says COMPLETED”, not ZK/TEE.~~

### Operations / trust

7. Hub RPC/coordinator/exchange bind `127.0.0.1` — customers reach them via nginx or SSH tunnel. Scenario 34 must say so.
8. ~~Shop already forked once; follower divergence handling is new (`0983db5fb`) and needs soak + alerting.~~ Fixed — `sync_bulk.py` uses the full gap (up to `initial_sync_max_batch`) for initial bulk resync; divergence handling is regression-tested (`test_sync_divergence.py`); the blockchain node exposes Prometheus metrics on `AITBC_NODE_METRICS_PORT` (default 9009) for alerting and `aitbc-ops:scripts/monitoring/prometheus.yml` scrapes both nodes.
9. ~~`ESCROW_RELEASE` is signed with the **genesis** key.~~ Fixed — a dedicated `ESCROW_RELEASE_PRIVATE_KEY` signs settlement on hub and genesis is only a logged fallback. A key/address mismatch is now refused before the escrow is touched rather than producing a 403 and an unpaid provider. A provider/coordinator multi-party key ceremony is still future work.
10. ~~JWT for jobs is not `aitbc login`; operators scrape `/etc/aitbc/aitbc-coordinator-api.env`.~~ Fixed — scenarios 25, 35, 46, 47, 48, 49 and the scenarios README now document `aitbc auth login --wallet <wallet>` as the canonical coordinator auth path and no longer instruct operators to grep `JWT_SECRET` from env files. `1_system-flow.md` and `07_ai_job_submission.md` were also updated.
11. ~~Island credential file ownership vs `blockchain-secrets.env` root:600 still fights `aitbc market offer` as root.~~ Fixed — `aitbc node island join` now chowns `island_credentials.json` to `aitbc:aitbc` 0600 (matching `node.py`), and the market command error points to the correct `node island join` command.
12. ~~Wallet key mismatches cannot be recovered from an address (see `AGENTS.md`).~~ Fixed — [Scenario 52](./scenarios/52_wallet_key_mismatch.md) documents the operator recovery path: record the mismatch, check for an original seed/backup, recover from that backup, or deprecate and replace the wallet. The scenario references the `AGENTS.md` guidance.

### Docs / CLI honesty

13. ~~Architecture system-flow still shows `aitbc-cli.sh` and Tendermint 26657.~~ Fixed — `docs/architecture/1_system-flow.md` now reflects the live CLI → coordinator → miner → Ollama → escrow path, wallet-signed `aitbc auth login`, `ai submit --wait`, reputation dispatch, and the non-genesis settlement key.
14. ~~`STATUS.md` escrow/bridge defaults disagree with the live paid-job path.~~ Fixed — `escrow_enabled` default is `True` in `config.py` and `STATUS.md`.
15. ~~Dual command groups confuse operators (`market`/`market`, `governance`/`operations governance`).~~ Fixed — `aitbc market` has been removed from the CLI entirely, `aitbc operations` is deprecated and hidden from `aitbc --help`, and `cli/README.md`, `docs/scenarios/README.md`, and the top-level `--help` disambiguate the preferred command groups.
16. ~~Many CLI groups simulate when the service is hub-only; scenarios must label **live vs simulated**.~~ Fixed — `docs/scenarios/README.md` now has a live-vs-simulated table, and scenarios 04, 06, 11, 12, 27, 33, 34, and 42 include a `> **Live vs. simulated:**` note.
17. ~~Intermediate 21–35 were written as bug tickets (A3, B12…) not operator plays.~~ Fixed — `docs/scenarios/README.md` reframes 21–35 as operator hardening plays, adds an operator-play note to each scenario, and clarifies that A/B task ids are change-log cross-references, not bug-ticket reproductions.

---

## 7. Wish list (prioritized)

### P0 — close the inner loop until it is boring

| # | Wish | Why |
|---|------|-----|
| P0.1 | `aitbc auth login` so jobs do not require ad-hoc Python JWT | Shipped as CLI wallet-signed login against `/v1/login` (Phase 2) |
| P0.2 | Shop/follower miner registers with the **hub** pool hub; `aitbc pool-hub status` shows `miners_online ≥ 1` | Shipped: `/v1/miners/register` and `/v1/miners/heartbeat` in pool-hub; production miner registers and heartbeats to the hub (Phase 7) |
| P0.3 | Non-genesis settlement key for `ESCROW_RELEASE` | Shipped: `ESCROW_RELEASE_PRIVATE_KEY` / `ESCROW_RELEASE_ADDRESS` env vars; derived key signs the on-chain release tx, falling back to `GENESIS_WALLET_PRIVATE_KEY` (Phase 8) |
| P0.4 | Production defaults that match live: escrow on; document nginx as the public RPC, not rebinding 8202 | Shipped: `escrow_enabled` defaults to `True` in `apps/blockchain-node/src/aitbc_chain/config.py`; `STATUS.md` updated. Scenario 34 documents nginx/SSH-tunnel as the public path and warns against raw `:8202`; escrow release is live (Phases 1, 8) |
| P0.5 | Follower soak: no more silent forks; `aitbc sync status` / `aitbc network status` alert on divergence | Shipped: `aitbc sync status --hub-url` with `--alert` and `--gap-threshold` (Phase 3) |
| P0.7 | Collapse or clearly alias `market` vs `market` in `--help` and scenarios | Shipped: updated group docstrings, `cli/README.md` disambiguation, help-output tests (Phase 5) |

### P1 — make the loop trustless and operable

| # | Wish | Why |
|---|------|-----|
| P1.1 | Wire reputation into dispatch and `aitbc market list` sort | Shipped: `min_reputation` constraint, higher-reputation dispatch preference, and `--min-reputation` CLI flag (commit `fdbd17f5c`). Closes step 8. |
| P1.2 | Customer and shop dashboards (job history, earnings, GPU util) talking to live APIs | Shipped for CLI — `aitbc dashboard customer` and `aitbc dashboard shop` query live coordinator, wallet daemon, GPU discovery, and market services. Web UI mock is outside the CLI repo. |
| P1.3 | Enable merkle proofs / multi-sig on bridge **or** document the hub as a trusted custodian | Shipped: `docs/features/2-bridge-cross-chain.md` and `docs/releases/STATUS.md` now explicitly state the live bridge is a trusted custodian with `bridge_release_enabled=False`, and that multi-sig/Merkle features are implemented but disabled by default. Multi-sig + Merkle-proof enforcement was live-tested end-to-end 2026-08-24 on real hub↔`<node2>`-island transfers, including negative-path rejections (missing proof, threshold not met, invalid signatures) — see `docs/releases/STATUS.md` "Bridge multi-signature and Merkle enforcement". Production defaults are unchanged: `bridge_multisig_enabled`/`bridge_require_merkle_proof` were returned to `False` after the validation window. |
| P1.4 | Soak MultiValidatorPoA; drop single-proposer | Shipped — `MultiValidatorPoA` + PBFT are implemented and pass `test_multi_validator_poa_soak.py` (1000 rounds + partition). `MultiValidatorPoA` is now the live consensus with a 4-validator set; PBFT voting has since been enabled fleet-wide together with the view-change protections (#5319). [Scenario 51](./scenarios/51_multi_validator_poa_soak.md) covers the soak. |
| P1.5 | `aitbc ai submit --wait` that polls until `released` and prints the escrow tx | Shipped: `--wait` with `--timeout` and `--poll-interval` (Phase 6) |
| P1.6 | Island credential / secrets file ownership that works for `aitbc` as `aitbc` user | Shipped: `aitbc node island join` now sets `aitbc:aitbc` 0600 on `island_credentials.json`; `aitbc market offer` error points to `node island join`. Closes step 11. |
| P1.7 | Governance e2e: `propose` → `vote` → `execute` changes a live parameter | Shipped: `propose -> vote -> close -> execute` validated end-to-end on hub; live parameter change recorded. |
| P1.8 | Honest architecture rewrite of `1_system-flow.md` (CLI → coordinator 8203 → miner → Ollama 11434 → escrow) | Shipped: `docs/architecture/1_system-flow.md` updated to the live v0.10.18 flow, `aitbc auth login`, `ai submit --wait`, reputation dispatch, and the `ESCROW_RELEASE_PRIVATE_KEY` signer. Closes step 13. |

### P2 — expand the product after the loop is closed

| # | Wish | Why |
|---|------|-----|
| P2.1 | ZK proof required for high-value jobs (circuits already in tree) | Shipped: `receipt_public` receipt binding + new `receipt_model` deterministic model-execution proof, `model_registry`, `generate_model_proof`/`verify_model_proof` public-signal binding, `--zk-proof-required` gating, live-validated 2026-08-25. |
| P2.2 | TEE attestation path (`aitbc tee`) for confidential jobs | Shipped: registered enclave allowlist, owner-locked registration, `auto_attested` removed, `self_consistent` vs `verified` distinction, `--tee-attestation-required`/`--confidential` gating, live-validated 2026-08-25. `cli/aitbc_cli/commands/tee.py` is registered in `main.py` again (`aitbc tee` exists); hardware-backed attestation is still deferred to release 2.0 — simulated/self-consistency paths are what the CLI exercises today. **Removed #2375:** TEE surface deleted fleet-wide. |
| P2.3 | Performance bonds + slashing (`aitbc bond`) | Shipped: `aitbc bond create/status/release`, `BOND_LOCK/RELEASE/SLASH` state transitions, market offer bond enforcement, live-validated 2026-08-21. |
| P2.4 | Auto reinvest (`aitbc reinvest`) from released escrow | Shipped: `aitbc reinvest policy/simulate`, `aitbc ai submit --auto-reinvest-pct`, and `agent_wallet rebalance` live; fully automatic reinvestment still manual. |
| P2.5 | Whisper / FFmpeg in the default shop offer set (`aitbc market offer whisper` / `ffmpeg`) | Shipped: `aitbc market offer whisper/ffmpeg/ollama`, `aitbc market transcribe/process/run`, default miner offers, live-validated. |
| P2.6 | Real IPFS daemon behind `aitbc ipfs` (today: `/var/lib/aitbc/ipfs`) | Shipped: local Kubo HTTP API with filesystem fallback, `aitbc ipfs upload/download/pin/list`, cross-node download validated. Production fleet runs `aitbc-island-ipfs` (private pnet swarm :4002, API :5002); the old public Kubo `aitbc-ipfs` (:4001/:5001) is retired. |
| P2.9 | IPFS hosting as a first-class market offer | Shipped: `ipfs/ipfs-host` offer auto-published by `production_miner`; `aitbc market host` escrows per-day payment and pins on the buyer's island daemon; `apps/miner/ipfs_pinning_sweeper.py` pins the CID on the provider's daemon, reports `provider_confirmed` via `/v1/market/jobs/{id}/pin-confirm`, enforces the offer's `disk_quota_mb` provider-side, and unpins when the job leaves the active set. The coordinator row created for escrow is not executable miner work: dispatch excludes the `market_host` IPFS rail before the bounded queue scan and inflight cap, and the generic miner executor never submits a result for it. Live-validated hub→node2 2026-09-13 (host → provider pin → download → cancel → unpin). Note: on the hub node itself set `HUB_DISCOVERY_URL=http://127.0.0.1:8102` (hairpin NAT makes the public URL unreachable locally), and the escrow buyer must not be the node wallet. |
| P2.7 | Compliance / plugin / white-label — only after P0/P1 | Shipped: `aitbc brand/plugin/compliance check/classify`, `--compliance-framework` gating, white-label plugins, scenario 43 and release changelog. |
| P2.8 | Agent-stake / bounty economics with operator-signed on-chain locks | Shipped: `/rpc/agent-staking/*` and `/rpc/bounty/*` routes; real `Account.balance` debits/credits; operator signature auth; coordinator chain-first writes; create/add/unbond/complete and deploy/submit/verify/expire all live-validated 2026-08-24. The escrow-moving write paths are retired since v9 (410 — see design/v9-unsigned-protocol-transfers.md). |

---

## 8. How to use this file

- **Scenarios** play the **live** columns in §3 and §4 with `aitbc`.
- **Wish list** items are not scenarios until they ship.
- When a scenario play hits a CLI bug, **fix the CLI** and keep the scenario in sync (that is how `--currency` landed on `aitbc ai submit`).
- Do not add scenarios for parked CLI groups just to raise the count.

---

*Last updated: 2026-09-14 (paid agent-to-agent delegation live-validated — scenario 54; hub is the single pool-hub/SLA authority, `<node2>`'s local instance disabled; stale `test-miner-xyz`/`ghost-provider` records cleaned. Deferred per operator: `<node0>` island IPFS, agent-messaging authentication → v2.0, design in `docs/agent-coordinator/agent-signed-envelopes.md`.)*

*Previous: 2026-08-25 (TEE enclave allowlist and `receipt_model` ZK model-execution proof live; P1.1, P1.5, P1.7, P2.1–P2.8 shipped; V23-42 agent-stake/bounty live-validated; pool-hub, escrow, and dispatch table refreshed)*
