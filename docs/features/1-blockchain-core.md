# Blockchain Core

**Last Updated**: 2026-12-22

> **Doc note:** Feature-section index — documentation column links must resolve to live `docs/` pages; update row targets here when deep pages move.


## 1. Blockchain Core

### Node Operations

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Block Query | Query blocks by height, get chain head, genesis allocations — `/rpc/block` | [docs/blockchain/0_readme.md](../blockchain/0_readme.md) | ✅ | — |
| Transaction Submission | Submit transactions to the blockchain via RPC — `/rpc/transaction` | [docs/blockchain/10_api-blockchain.md](../blockchain/10_api-blockchain.md) | ✅ | — |
| Account Management | Create accounts, get balances, state snapshots — `/rpc/accounts` | [docs/blockchain/0_readme.md](../blockchain/0_readme.md) | ✅ | — |
| Auto Sync | Automatic bulk sync to detect and resolve block gaps — `auto_sync_enabled` | [docs/blockchain/operational-features.md](../blockchain/operational-features.md) | ✅ | — |
| Force Sync | Manual triggering of blockchain data synchronization — `/rpc/force-sync` | [docs/blockchain/operational-features.md](../blockchain/operational-features.md) | ✅ | — |
| Export/Import Blocks | Export/import blockchain data for backup or recovery — `/rpc/export-chain` | [docs/blockchain/operational-features.md](../blockchain/operational-features.md) | ✅ | — |

### Consensus

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Multi-Validator PoA | Multiple validators with PROPOSER, VALIDATOR, STANDBY roles — config-gated (`multi_validator_consensus_enabled`), enabled on this deployment | [docs/blockchain/4_consensus.md](../blockchain/4_consensus.md) | ⚠️ | v0.7.5 |
| PBFT Consensus | Byzantine fault tolerance via PBFT protocol — live on the fleet together with the view-change protections (`PBFT_VIEW_CHANGE_HEIGHT`); never arm voting without them (#5319) | [docs/blockchain/4_consensus.md](../blockchain/4_consensus.md) | ✅ | v0.7.5 |
| Validator Rotation | Removed (#848) — epoch set-rotation was never invoked and would have demoted validators; proposer selection is per-height/round round-robin | [docs/blockchain/4_consensus.md](../blockchain/4_consensus.md) | — | — |
| Proposer Selection | Round-robin, stake-weighted, reputation-based, hybrid — `select_proposer` | [docs/blockchain/4_consensus.md](../blockchain/4_consensus.md) | ✅ | — |
| Network Partition Handling | Partition detection with 5-second cooldown — `NetworkPartitionManager` | [docs/blockchain/4_consensus.md](../blockchain/4_consensus.md) | ✅ | — |
| Fork Selection | Longest chain rule with reorgs within last 10 blocks — implemented, not wired into live production (config-gated) | [docs/blockchain/4_consensus.md](../blockchain/4_consensus.md) | ⚠️ | — |
| Slashing Conditions | Validator slashing for Byzantine behavior — implemented (`consensus_slashing_enabled`, default on); triggers only on detected Byzantine faults, which the running 4-validator deployment has not produced | [docs/blockchain/4_consensus.md](../blockchain/4_consensus.md) | ⚠️ | — |

### Networking

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Federated Mesh | Independent mesh islands with UUID-based IDs — `HubDiscovery` | [docs/blockchain/6_networking.md](../blockchain/6_networking.md) | ✅ | — |
| Island Management | Create, join, leave islands with separate chain IDs — `IslandManager` | [docs/blockchain/6_networking.md](../blockchain/6_networking.md) | ✅ | v0.6.3 |
| Hub Registration | Any node can register as a hub to provide peer lists — `HubManager` | [docs/blockchain/6_networking.md](../blockchain/6_networking.md) | ✅ | — |
| Island Bridging | Optional connections between islands (mutual approval) — `BridgeManager` | [docs/blockchain/6_networking.md](../blockchain/6_networking.md) | ✅ | — |
| NAT Traversal | STUN, AutoNAT for public IP discovery behind NAT — `NATTraversalService` | [docs/blockchain/6_networking.md](../blockchain/6_networking.md) | ✅ | — |
| Bootstrap Nodes | Configurable bootstrap nodes for P2P discovery — `P2PDiscovery` | [docs/blockchain/6_networking.md](../blockchain/6_networking.md) | ✅ | — |
| Peer Management | Connection limits, peer scoring by latency/availability — `DynamicPeerManager` | [docs/blockchain/6_networking.md](../blockchain/6_networking.md) | ✅ | — |

### Multi-Chain

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| MultiChainManager | Manage multiple chains simultaneously with shared ports — `MultiChainManager` | [docs/blockchain/7_multichain.md](../blockchain/7_multichain.md) | ✅ | v0.6.4 |
| Chain Lifecycle | Start/stop DEFAULT, BILATERAL, MICRO chain types — `start_chain` | [docs/blockchain/7_multichain.md](../blockchain/7_multichain.md) | ✅ | v0.6.4 |
| Chain Status Tracking | Track chain states: STOPPED, STARTING, RUNNING, ERROR — `ChainStatus` | [docs/blockchain/7_multichain.md](../blockchain/7_multichain.md) | ✅ | v0.6.4 |
| Chain Health Monitoring | Background health checks for chain instances — `multi_chain_health_interval` | [docs/blockchain/7_multichain.md](../blockchain/7_multichain.md) | ✅ | v0.6.4 |
| Cross-Chain Sync | `CrossChainSync` is a **test stub** (`cross_chain/__init__.py` — `test_synchronization()` returns canned data); no live cross-chain sync | [docs/blockchain/7_multichain.md](../blockchain/7_multichain.md) | ⚠️ stub | — |
| Multi-Chain Consensus | `MultiChainConsensus` is a **test stub** (`test_consensus_mechanism()` returns canned data); no live cross-chain consensus | [docs/blockchain/7_multichain.md](../blockchain/7_multichain.md) | ⚠️ stub | — |

### Sync & Gossip

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Gossip Protocol | P2P gossip for block/tx propagation with versioning — `GossipBroker` | [docs/releases/v0.6/v0.6.2_change.log](../releases/2026/README.md#v062) | ✅ | v0.6.2 |
| Delta Sync | Sync only changed blocks instead of full chain — `delta_sync_from` | [docs/releases/v0.6/v0.6.2_change.log](../releases/2026/README.md#v062) | ✅ | v0.6.2 |
| Parallel Sync | Sync from multiple peers concurrently — `sync_parallel_enabled` | [docs/releases/v0.6/v0.6.2_change.log](../releases/2026/README.md#v062) | ✅ | v0.6.2 |
| Compact Blocks | Compressed block propagation — planned in v0.6.2 but never implemented — deferred to v1.0.0 (see docs/releases notes) | [docs/releases/v0.6/v0.6.2_change.log](../releases/2026/README.md#v062) | ⚠️ | v0.6.2 |
| HTTP RPC Compression | GZip middleware for RPC responses — `GZipMiddleware` | [docs/features/http-rpc-compression.md](./http-rpc-compression.md) | ✅ | v0.10.1 |

### Disputes & Arbitration

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| File Dispute | File a new dispute for resolution — `file_dispute_route` | [docs/features/file-dispute.md](./file-dispute.md) | ✅ | — |
| Submit Evidence | Submit evidence for a dispute — `submit_evidence_route` | [docs/features/submit-evidence.md](./submit-evidence.md) | ✅ | — |
| Verify Evidence | Verify evidence (arbitrator only) — `verify_evidence_route` | [docs/features/verify-evidence.md](./verify-evidence.md) | ✅ | — |
| Arbitration Voting | Submit arbitration vote (arbitrator only) — `submit_arbitration_vote_route` | [docs/features/arbitration-voting.md](./arbitration-voting.md) | ✅ | — |
| Authorize Arbitrator | Authorize an arbitrator (admin only) — `authorize_arbitrator_route` | [docs/features/authorize-arbitrator.md](./authorize-arbitrator.md) | ✅ | — |
| Query Disputes | Get active, arbitrator, or user disputes — `get_active_disputes_route` | [docs/features/query-disputes.md](./query-disputes.md) | ✅ | — |

### Smart Contracts

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Deploy Contract | Deploy a smart contract to the blockchain — `deploy_contract_route` | [docs/features/deploy-contract.md](./deploy-contract.md) | ✅ | — |
| Call Contract | Call a contract method — `call_contract_route` | [docs/features/call-contract.md](./call-contract.md) | ✅ | — |
| Verify ZK Proof | Verify a zero-knowledge proof — `ZKProofService` | [apps/zk-circuits/README.md](../../apps/zk-circuits/README.md) | ✅ | — |
| List Contracts | List deployed contracts — `list_contracts_route` | [docs/features/list-contracts.md](./list-contracts.md) | ✅ | — |
| Messaging Contracts | Deploy messaging contracts for forum topics — `deploy_messaging_contract_route` | [docs/features/messaging-contracts.md](./messaging-contracts.md) | ✅ | — |
| Forum Topics | Create topics, post messages, vote on messages — `get_forum_topics_route` | [docs/features/forum-topics.md](./forum-topics.md) | ✅ | — |
| Agent Reputation | Get agent reputation from messaging contracts — `get_agent_reputation_route` | [docs/features/agent-reputation.md](./agent-reputation.md) | ✅ | — |
| Message Moderation | Moderate messages in forums — `moderate_message_route` | [docs/features/message-moderation.md](./message-moderation.md) | ✅ | — |

### Staking & Identity

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Stake Tokens | Stake tokens; voting power derives from the sum of active stake / on-chain balance (no 2x multiplier in the live path) — `stake_tokens` | [docs/governance/04-API_ENDPOINTS.md](../governance/04-API_ENDPOINTS.md) | ✅ | v0.4.12 |
| Unstake Tokens | Unstake tokens to release locked funds — `unstake_tokens` | [docs/governance/04-API_ENDPOINTS.md](../governance/04-API_ENDPOINTS.md) | ✅ | — |
| Get Staking Info | Get staking information for an address — `get_staking_info` | [docs/governance/04-API_ENDPOINTS.md](../governance/04-API_ENDPOINTS.md) | ✅ | — |
| Register Agent Identity | Register agent identity on-chain — `register_agent_identity_route` | [docs/features/register-agent-identity.md](./register-agent-identity.md) | ✅ | — |
| Get Agent Identity | Get agent identity information — `get_agent_identity_route` | [docs/features/get-agent-identity.md](./get-agent-identity.md) | ✅ | — |
| Verify Agent Identity | Verify agent identity — `verify_agent_identity_route` | [docs/features/verify-agent-identity.md](./verify-agent-identity.md) | ✅ | — |

### GPU Resources (On-Chain)

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| GPU Registration | Register GPU with immutable specs on blockchain — `register_gpu` | [docs/features/gpu-registration.md](./gpu-registration.md) | ✅ | — |
| GPU Allocation | Record GPU allocation/booking on-chain — `allocate_gpu` | [docs/features/gpu-allocation.md](./gpu-allocation.md) | ✅ | — |
| GPU Query | Query GPU registrations and allocations — `get_gpu_allocations` | [docs/features/gpu-query.md](./gpu-query.md) | ✅ | — |
| Edge Node Registration | Register edge node on blockchain — `register_edge_node` | [docs/features/edge-node-registration.md](./edge-node-registration.md) | ✅ | v0.10.1 |
| Edge Node Query | Query edge node registration from blockchain — `get_edge_node` | [docs/features/edge-node-query.md](./edge-node-query.md) | ✅ | v0.10.1 |

### Subscription / Lease

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Register Subscription | Register for block subscription with lease — `register_subscription_route` | [docs/features/register-subscription.md](./register-subscription.md) | ✅ | — |
| Heartbeat | Extend subscription lease via heartbeat — `heartbeat_route` | [docs/features/heartbeat.md](./heartbeat.md) | ✅ | — |
| Get Lease Status | Get lease status for a subscriber — `lease_status_route` | [docs/features/get-lease-status.md](./get-lease-status.md) | ✅ | — |
| Get Subscribers | Get all valid subscribers — `subscribers_route` | [docs/features/get-subscribers.md](./get-subscribers.md) | ✅ | — |

---
