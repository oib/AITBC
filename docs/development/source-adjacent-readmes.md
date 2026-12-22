# Source-adjacent README index (fleet)

**Level**: Intermediate
**Prerequisites**: Know where services live in the monorepo (`apps/`, root `aitbc/`, `packages/`)
**Last Updated**: 2026-12-22

Curated map of **fleet-relevant** READMEs that sit beside runnable code — not a catalog of every source-adjacent stub (skills, `.github/`, and ~70 exempt orphans stay out of scope).

## Navigation

**[Documentation Home](../README.md)** → **[Development](README.md)** → *You are here*

**breadcrumb**: Home → Development → Source-adjacent READMEs

## Conventions

| Topic | Where to read |
|-------|----------------|
| App-level docs hub (systemd, ports, catalog table) | [Apps documentation](../apps/README.md) |
| Full component README list (libraries + tooling) | [Documentation Home — Component READMEs](../README.md#component-readmes) |
| Python / TypeScript package layout | [packages/README.md](../../packages/README.md) |
| Orphan policy for `docs/` | [Documentation Home — orphan check](../README.md) (`scripts/docs/check_orphan_docs.py`; `apps/` READMEs are prefix-exempt) |

When a row lists a **docs page**, prefer that page for operators; use the source README for layout, env keys, and on-disk structure.

---

## Shop, island, and customer-facing node

Typical **shop** stack (e.g. node2): gateway, edge, media/GPU workers, trading/exchange followers.

| Source README | What it is | Related docs |
|---------------|------------|----------------|
| [api-gateway](../../apps/api-gateway/README.md) | Loopback gateway (`:8201`): auth, rate limits, and proxying to backend services | [Service ports](../reference/SERVICE_PORTS.md) |
| [edge](../../apps/edge/README.md) | Edge compute offload: task distribution, results, local cache | [Edge / GPU features](../features/8-edge-gpu.md) |
| [ffmpeg](../../apps/ffmpeg/README.md) | FFmpeg wrapper for transcoding and format normalization (shop media leg) | [Market apps](../apps/market/README.md) |
| [whisper](../../apps/whisper/README.md) | Speech-to-text worker for market transcribe offers | [How-to: Whisper offer](../apps/market/HOWTO_WHISPER_OFFER.md) |
| [gpu](../../apps/gpu/README.md) | GPU listing, allocation, and profile management | [GPU monetization](../apps/market/gpu_monetization_guide.md) |
| [miner](../../apps/miner/README.md) | Production inference miner (Ollama-backed) on shop nodes | [Getting started — miner](../getting-started/mining/miner-quick-start.md) |
| [trading](../../apps/trading/README.md) | Inter-chain trading, offer sync/subscriptions, exchange-compat API | [Trading features](../features/7-trading.md) |
| [exchange](../../apps/exchange/README.md) | Order matching and price discovery (`aitbc-exchange.service`) | [Exchange service](../apps/exchange/exchange.md) |
| [pool-hub](../../apps/pool-hub/README.md) | Mining pool hub: workers, rewards, pool config (hub + island) | [Pool / mining features](../features/5-mining-pool-hub.md) |

**Customer / follower nodes** (e.g. node0) run the same chain and API followers as other hosts; start from [blockchain-node](#blockchain-consensus-and-exploration) and [coordinator-api](#blockchain-consensus-and-exploration), then [wallet](#wallet) and [market](#market) integration via the hub.

---

## Blockchain, consensus, and exploration

| Source README | What it is | Related docs |
|---------------|------------|----------------|
| [blockchain-node](../../apps/blockchain-node/README.md) | PBFT/P2P node, RPC, sync (`aitbc-blockchain-node` / `-rpc`) | [Blockchain-node docs](../apps/blockchain-node/README.md) |
| [blockchain-explorer](../../apps/blockchain-explorer/README.md) | JSON explorer API (nginx serves the public site separately) | [Explorer CLI tools](../apps/explorer/CLI_TOOLS.md) |
| [blockchain-event-bridge](../../apps/blockchain-event-bridge/README.md) | Subscribes to chain gossip; fans confirmed txs into coordinator/agent/market handlers | [Event bridge](../apps/blockchain-event-bridge/blockchain-event-bridge.md) |
| [bridge-monitor](../../apps/bridge-monitor/README.md) | ETH deposit watcher and AIT payout monitor (hub) | [Bridge features](../features/2-bridge-cross-chain.md) |
| [coordinator-api](../../apps/coordinator-api/README.md) | Primary FastAPI integration hub (agents, market, governance, chain) | [Development overview](1_overview.md) |
| [Repository root](../../README.md) | Product orientation, scenarios, and quickstarts | [Getting started](../getting-started/) |

### Root `aitbc/` modules (chain clients and shared infra)

| Source README | What it is | Related docs |
|---------------|------------|----------------|
| [aitbc/async_helpers](../../aitbc/async_helpers/README.md) | Asyncio bridges: bounded gather, timeouts, sync↔async adapters | — |
| [aitbc/blockchain](../../aitbc/blockchain/README.md) | Typed chain models and async RPC client for the node HTTP API | [Blockchain docs](../blockchain/0_readme.md), [Core features](../features/1-blockchain-core.md) |
| [aitbc/crypto](../../aitbc/crypto/README.md) | Signing, addresses, escrow, and agent envelope crypto | [Security architecture](../security/2_security-architecture.md) |
| [aitbc/network](../../aitbc/network/README.md) | HTTP and Web3 client helpers | — |
| [aitbc/database](../../aitbc/database/README.md) | Connection pooling, replicas, and DB monitoring utilities | — |

---

## Market

| Source README | What it is | Related docs |
|---------------|------------|----------------|
| [market](../../apps/market/README.md) | Compute marketplace: listings, matching, pricing, settlement (hub; shop legs via workers) | [Market service](../apps/market/market.md), [Market features](../features/3-market.md) |

---

## Wallet

| Source README | What it is | Related docs |
|---------------|------------|----------------|
| [wallet](../../apps/wallet/README.md) | Wallet daemon: keys, signing, bridge lanes, receipts (`aitbc-wallet.service`) | [Wallet service](../apps/wallet/wallet.md), [Wallet features](../features/9-wallet.md) |

---

## Governance

| Source README | What it is | Related docs |
|---------------|------------|----------------|
| [governance](../../apps/governance/README.md) | On-chain proposals, voting, and parameter changes | [Governance service docs](../governance/README.md), [Governance features](../features/4-governance.md) |

---

## Agent coordinator

| Source README | What it is | Related docs |
|---------------|------------|----------------|
| [agent-coordinator](../../apps/agent-coordinator/README.md) | Hub-only agent fleet: discovery, messaging, paid tasks, capped coin requests | [Agent-coordinator docs](../agent-coordinator/README.md), [Agent coordination features](../features/6-agent-coordination.md) |

---

## Shared libraries (`apps/` and `packages/`)

| Source README | What it is | Related docs |
|---------------|------------|----------------|
| [shared-core](../../apps/shared-core/README.md) | `ServiceSettings`, `DatabaseConfig`, security helpers for Poetry apps | [Apps catalog](../apps/README.md) |
| [shared-domain](../../apps/shared-domain/README.md) | Re-exports agent economics types from root `aitbc` for microservices | [Apps catalog](../apps/README.md) |
| [packages/](../../packages/README.md) | Monorepo package index (Python editable installs + pnpm workspace) | — |
| [aitbc-shared](../../packages/aitbc-shared/README.md) | Shared SQLModel definitions (market, payments, jobs) | — |
| [aitbc-agent-core](../../packages/py/aitbc-agent-core/README.md) | Protocol-based agent orchestration shared across apps | [Agent coordination features](../features/6-agent-coordination.md) |
| [aitbc-crypto](../../packages/py/aitbc-crypto/README.md) | Standalone crypto helper package (smaller than root `aitbc.crypto`) | — |
| [aitbc-errors](../../packages/py/aitbc-errors/README.md) | Shared error types for Python services | — |

---

## Experimental / non-fleet-default

Listed for orientation only; see [Release status](../releases/STATUS.md) before deploying.

| Source README | What it is |
|---------------|------------|
| [ai-engine](../../apps/ai-engine/README.md) | Example AI job service skeleton |
| [zk-circuits](../../apps/zk-circuits/README.md) | Circom circuits and dev-only trusted setup |

---

## See also

- [Development documentation hub](README.md) — setup, APIs, and runbooks
- [Apps documentation](../apps/README.md) — live service mapping table
- [Master Index](../MASTER_INDEX.md) — full `docs/` catalog
