# AITBC Blockchain Node Environment Configuration Guide

**Last Updated:** 2026-12-22

> **Important:** For authoritative port configuration, see [Service Ports Reference](../reference/SERVICE_PORTS.md).

Complete reference for configuring `node.env`, `blockchain.env`, and `blockchain-secrets.env` files for AITBC blockchain nodes.

**On this page:** [Overview](#overview) · [When configuration changes take effect](#when-configuration-changes-take-effect-restart-required) · [node.env](#nodeenv-reference) · [blockchain.env](#blockchainenv-reference) · [blockchain-secrets.env](#blockchain-secretseenv-reference) · [Consensus knobs](#consensus-and-state-transition-knobs) · [Loading order](#environment-file-loading-order) · [Validation](#validation-checklist) · [Related](#related-documentation)

## Overview

AITBC uses three environment configuration files:

- **`/etc/aitbc/node.env`** - Node-specific settings (unique per node)
- **`/etc/aitbc/blockchain.env`** - Shared blockchain settings (can be identical across nodes)
- **`/etc/aitbc/blockchain-secrets.env`** - Shared cluster authentication secrets (must match across nodes)

> **Companion-island env naming:** a companion island co-hosted on a
> bc-2 machine uses the `aitbc-*-island.env` pattern — one `%N.env`
> file per island unit (e.g. `aitbc-blockchain-node-island.env` /
> `aitbc-blockchain-rpc-island.env` for `bc-2-island-1`). An island
> unit must **never** load bc-2's env files (`node.env`,
> `blockchain.env`, `blockchain-secrets.env`, `*-secrets.env`):
> they carry `CHAIN_ID=bc-2`, bc-2's `SUPPORTED_CHAINS`/
> `BLOCK_PRODUCTION_CHAINS`, `VALIDATOR_SET`, and live bc-2 proposer
> keys — loading any of them bleeds bc-2's identity and key material
> into the island process. See
> companion-island-deploy.md (`aitbc-ops:docs/ops/companion-island-deploy.md`).

## When configuration changes take effect (restart required)

Fleet services run under **systemd**. Values from `EnvironmentFile=` are applied **once** when the unit starts. Editing `/etc/aitbc/*.env` (or any service-specific env under `/etc/aitbc/`) does not change what a **running** process reads until that unit is **restarted** (process replaced).

In Python code, three patterns appear:

| Pattern | Typical use | Effective after env file edit |
|---|---|---|
| Module-level `os.getenv(...)` at import | JWT/API keys, RPC keys, signing keys, many feature gates | **Restart required** — value is frozen at import |
| Settings / config singleton at first import | Coordinators, gateways (`pydantic-settings`) | **Restart required** |
| Per-call `os.getenv(...)` in a function | Some helpers (e.g. energy-operator address on RPC escrow routes) | Still **restart required** under systemd: the process environment is fixed for the lifetime of the PID |

**Operator rule:** assume **every** env change needs a **unit restart** to take effect. There is no fleet-wide hot-reload of configuration today.

### What matters most in operations

1. **JWT and API-key secrets** — `JWT_SECRET`, `SECRET_KEY`, `COORDINATOR_API_KEY`, `API_KEY_HASH_SECRET`, `BLOCKCHAIN_RPC_API_KEY` / `_PEERS`, gateway `REQUIRE_AUTH` keys, and related hashes. These are the secrets operators rotate under pressure. If only some services restart, verifiers and issuers can disagree on the active secret → cross-service **401** failures during the window (`rotate_{jwt,api_key}_secret.sh` pain is documented on issue #1718). **Today:** edit env, then restart **all** units that load the secret **together** (see [Rotating these secrets](#rotating-these-secrets)). **Follow-up (separate row):** a narrow in-process reload for auth material (e.g. SIGHUP or admin endpoint) — not a generic config-reload framework.
2. **Ops-flip flags** — payment/ZK/TEE guards, `AGENT_MSG_SIGNATURE_MODE`, and similar toggles are usually read at import. Flipping the file without restart changes nothing visible.
3. **Consensus pins** — `STATE_TRANSITION_V*_HEIGHT`, gossip auth, and bridge gates are intentionally fleet-synchronized; activation uses coordinated validator restart waves ([Consensus and state-transition knobs](#consensus-and-state-transition-knobs)).

Audit index: CONFIG-AUDIT-1 (#1520).

## node.env Reference

**Location:** `/etc/aitbc/node.env`
**Purpose:** Contains variables unique to each node. Must be customized for every node in the network.

### Node Identity

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `NODE_ID` | Yes | - | Unique identifier for this node (e.g., `hub`, `node1`, `node2`) |
| `p2p_node_id` | Yes | - | Unique P2P network identity. Format: `node-<uuid>` |
| `proposer_id` | Yes* | - | PoA proposer address. Format: `0x<address>` |
| `enable_block_production` | No | `true` | Set `false` on follower nodes to prevent forks |
| `block_production_chains` | No | - | Comma-separated list of chains to produce blocks for |

*Required if `enable_block_production=true`

### P2P / Gossip Relay Configuration

> **Note:** The P2P gossip relay (`aitbc-blockchain-p2p`, port 7070) is a **hub-only** service for internal gossip broadcasting. Followers do not need to configure these settings or run the p2p service. Followers receive blocks via the [lease-based subscription system](#subscription-configuration) over the hub's RPC endpoint.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `p2p_bind_host` | Hub only | `127.0.0.1` | Interface to bind gossip relay service |
| `p2p_bind_port` | No | `8200` | Node P2P listener port. Note: the hub's gossip-relay unit (`aitbc-blockchain-p2p`) binds **7070** via its wrapper's hardcoded `--port 7070`, not this variable |
| `p2p_peers` | No | - | Comma-separated list of peer nodes (legacy, not used by subscription system) |
| `trusted_proposers` | No | - | For follower nodes - trusted proposer addresses |

### Node-Specific Overrides

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `NODE_HOST` | ~~No~~ — **not read anywhere** | `0.0.0.0` | fictional var; nothing reads it |
| `NODE_PORT` | ~~No~~ — **not read anywhere** | `7070` | fictional var; the hub gossip-relay port comes from the p2p wrapper's hardcoded `--port 7070`, not env |

### Example node.env (Hub Node)

```bash
# AITBC Node-Specific Environment Configuration
# This file contains variables unique to this node

# Node Identity
NODE_ID=hub

# P2P Configuration
p2p_node_id=node-ad4e9170aea04a349469d17758de7b27
p2p_bind_host=127.0.0.1
p2p_bind_port=8200   # default is 8200 — 7070 is the hub-only gossip relay (wrapper flag); setting it here collides with aitbc-blockchain-p2p on the same host
proposer_id=0x88A13a03119cfaefe99Bd4657b5F4DD4A2199AD7

# P2P Peers (empty for hub node)
p2p_peers=

# Trusted Propers (for follower nodes)
trusted_proposers=

# Block Production Configuration
block_production_chains=ait-mainnet
enable_block_production=true
```

### Example node.env (Follower Node)

```bash
# AITBC Node-Specific Environment Configuration
# This file contains variables unique to this node

# Node Identity
NODE_ID=node2

# P2P identity (kept for uniqueness, not used for follower gossip)
p2p_node_id=node-7af14c549bab473d9deb4ca8ab4bdcde

# Followers must not set proposer_id unless they also hold the matching proposer
# key. SyncManager only enables gossip when both proposer_id and proposer_key are
# present; a stale proposer_id here causes "PROPOSER_ID/PROPOSER_KEY not set"
# warnings and can make the node try to authenticate as a validator.
# proposer_id=0x...

# Do not set stale mesh peer URLs on followers. Block push comes from the hub
# websocket subscription, not a mesh.
# GOSSIP_MESH_PEER_URLS=

# Trusted Proposers (for follower nodes)
trusted_proposers=

# Block Production Configuration
block_production_chains=
enable_block_production=false

# Keep the gossip backend explicit. Followers receive blocks via the hub
# websocket subscription, not the validator gossip broker.
GOSSIP_BACKEND=websocket
```

---

## blockchain.env Reference

**Location:** `/etc/aitbc/blockchain.env`
**Purpose:** Contains shared blockchain settings. Can be identical across all nodes or customized per node.

### Environment & Logging

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `NODE_ENV` | No | `production` | Environment mode (`development`, `production`) |
| `DEBUG` | No | `false` | Enable debug logging |
| `LOG_LEVEL` | No | `INFO` | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |

### Security

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `API_KEY_HASH_SECRET` | Yes | - | Secret for API key hashing — written to the **coordinator-api** env (`aitbc-coordinator-api.env`), not `blockchain.env`; setup.sh strips it from blockchain.env |
| `SECRET_KEY` | Yes | - | Application secret key |
| `BLOCKCHAIN_API_KEY` | ~~Yes~~ — **not read anywhere** | - | fictional var (0 code hits); RPC auth uses `RPC_API_KEYS`/api-keys storage |
| `COORDINATOR_API_KEY` | Yes | - | API key for coordinator access |
| `JWT_SECRET` | Yes | - | JWT signing secret |

### Database Configuration

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `DATABASE_URL` | No | - | PostgreSQL URL (if using PostgreSQL) |
| `db_encryption_enabled` | No | `false` | Enable SQLCipher encryption (applies to the configured chain when the key file exists) |
| `MEMPOOL_DB_URL` | No | - | PostgreSQL URL for mempool backend |

### Redis & Gossip

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `REDIS_URL` | Yes | - | Redis connection URL (see [Redis fleet layout](redis-fleet.md) for default DB indexes and key prefixes) |
| `gossip_backend` | No | `memory` (code default in `config.py:346`) | Gossip backend type |
| `gossip_broadcast_url` | Yes | - | Redis URL for gossip broadcast |

#### Gossip Security, Mesh & Rate Limits

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `GOSSIP_AUTH_REQUIRE_SCOPE` | No | `false` | Require an auth scope on inbound gossip messages |
| `GOSSIP_AUTH_REQUIRE_CHAIN_SCOPE` | No | `false` | Require the chain-scoped auth variant |
| `GOSSIP_AUTH_REQUIRE_CHAIN_MEMBERSHIP` | No | `false` | Require the sender to be a member of the target chain |
| `GOSSIP_AUTH_SIGN_CHAIN_SCOPE` | No | `false` | Sign outbound gossip with the chain scope |
| `GOSSIP_SHARED_VALIDATOR_CHAINS` | No | unset | Comma-separated chain IDs that share validator gossip identity |
| `GOSSIP_PUBLIC_PUBLISH_REQUIRE_KEY` | No | `true` | Require a key to publish on public gossip topics |
| `GOSSIP_MESH_SUBSCRIBE_WAIT_PEERS` | No | `false` | Wait for configured mesh peers before subscribing |
| `GOSSIP_MESH_SUBSCRIBE_WAIT_PEERS_TIMEOUT` | No | `2.0` | Seconds to wait for mesh peers at subscribe time |
| `GOSSIP_MESH_SUBSCRIBE_WAIT_PEERS_TOPICS` | No | unset | Comma-separated topics the peer-wait applies to (empty = all) |
| `GOSSIP_RELAY_MAX_BODY_BYTES` | No | `4194304` | Maximum gossip message body size relayed |
| `GOSSIP_MAX_CONNECTIONS_PER_IP_TOTAL` | No | `0` | Per-IP gossip connection cap across topics (`0` = unlimited) |
| `GOSSIP_MAX_MESSAGES_PER_MINUTE_TOTAL` | No | `0` | Per-IP gossip message rate cap across topics (`0` = unlimited) |
| `SUBSCRIBE_WS_MAX_CONNECTIONS_PER_IP` | No | `8` | Per-IP cap on subscription WebSocket connections |

### Sync Configuration

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `sync_manager_enabled` | No | `true` | Master kill switch; when `false` no SyncManager is started |
| `auto_sync_enabled` | No | `true` | Enable automatic bulk sync when a gap is detected |
| `auto_sync_threshold` | No | `10` | Block-gap size that triggers a bulk sync |

> **Removed:** `SYNC_SOURCE_HOST`, `SYNC_SOURCE_PORT`, `SYNC_LEADER_HOST`,
> `SYNC_IMPORT_HOST`, `SYNC_IMPORT_PORT`, `SYNC_CHAIN_ID`, `SYNC_REDIS_URL`,
> and `SYNC_MANAGED_EXTERNALLY` are read by no service — the sync path takes
> `REDIS_URL` and selects sources via `default_peer_rpc_url` /
> `CHAIN_SYNC_SOURCES` (multi-chain hubs). These fictional leftovers were
> deleted from the fleet's `/etc/aitbc/*.env` files on 2026-10-17.

### Subscription Configuration

Followers receive blocks from the hub via a **lease-based subscription system** over the hub's RPC endpoint. This replaces the legacy P2P gossip approach.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `subscription_enabled` | No | `true` | Enable lease-based block subscription from hub (followers) |
| `subscription_transport` | No | `websocket` | Transport for block push: `websocket`, `http`, or `redis` |
| `default_peer_rpc_url` | Followers | - | Hub **base** URL (e.g., `https://hub.example.net`) |

**How it works:**

1. Follower registers via `POST <default_peer_rpc_url>/rpc/subscribe` (`X-API-Key` peer key) to obtain a lease
2. Follower opens WebSocket to `wss://<hub>/rpc/subscribe/ws` for real-time block push
3. Follower sends periodic `POST <default_peer_rpc_url>/rpc/heartbeat` to extend the lease
4. If the follower falls behind, catch-up is **automatic pull-sync** — the sync manager bulk-pulls from `default_peer_rpc_url` whenever no lease is held or a gap is detected; there is no `POST /rpc/sync` endpoint. A deliberate operator reorg onto a peer's chain uses `POST /rpc/force-sync`, which requires an **admin-signed** request body (`admin_address` + `admin_signature`), not an API key.

**Example (follower node.env):**

```bash
NODE_ID=your-node-id
BLOCKCHAIN_MODE=follower
default_peer_rpc_url=https://hub.example.net
subscription_enabled=true
subscription_transport=websocket
```

The `default_peer_rpc_url` must be a base URL with no `/rpc` suffix.

### Blockchain Configuration

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `CHAIN_ID` | Yes | - | Primary chain ID (e.g. `ait-localnet`) |
| `supported_chains` | No | `chain_id` | Comma-separated list of supported chains |
| `island_id` | No | `DEFAULT_ISLAND_ID` | Island identifier for this node |
| `ISLAND_DEFER_ENABLED` | No | unset (off) | Island-degradation deferral gate. When `1`/`true`/`yes` and the island monitor's liveness tier reaches `island-degraded`, `defer_if_island_degraded(action)` returns true so scheduled actions defer for that cycle. Unset/off it always returns false — detection only, behaviour unchanged. Only read on nodes with `island_hub_proposer_id` configured. |
| `block_time_seconds` | No | `10` | Target block time in seconds |

> **Removed:** `BLOCK_TIME` (use `block_time_seconds`), `NETWORK_ID`, and
> `CONSENSUS` are no longer read by the node.

### RPC Configuration

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `rpc_bind_host` | No | `127.0.0.1` | RPC service bind host |
| `rpc_bind_port` | No | `8202` | RPC service port |
| `AITBC_RPC_LOG_SERVICE_NAME` | No | `blockchain-rpc` | Per-process RPC service log name; must be lowercase alphanumerics/hyphens. The island RPC unit sets `blockchain-rpc-island` so the two RPC processes do not share one rotating file |
| `default_peer_rpc_url` | No | - | Default peer RPC URL for sync |
| `BLOCKCHAIN_RPC_SETTLEMENT_API_KEY` | Settlement endpoints | unset (refuse) | Dedicated `X-Settlement-Key` credential for escrow release/refund routes (#1917); unset means those endpoints refuse all requests (fail-closed) |
| `CHAIN_RESTORE_MAX_DECOMPRESSED_BYTES` | No | `8589934592` (8 GiB) | Cap on decompressed size accepted by chain-restore RPC |

### Service Ports

Per-service ports are configured by each service's own `*_BIND_HOST` / `*_BIND_PORT`
variables (e.g. `AGENT_COORDINATOR_BIND_PORT`) — see
[Service Ports Reference](../reference/SERVICE_PORTS.md). The legacy
`api_host`/`api_port`, `wallet_host`/`wallet_port`, and
`exchange_host`/`exchange_port` variables are no longer read.

### Feature Flags

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `SYNC_STATE_ROOT_VALIDATION_ENABLED` | No | `true` | Validate state roots on sync/bulk import (`enforce_state_root_validation` was removed — it was never read) |
| `WORKERS` | No | `1` | Number of worker processes |
| `SYNC_VALIDATE_SIGNATURES_ALLOW_SKIP` | Skip windows only | unset | Required `=1`/`true`/`yes`/`on` confirmation before `SYNC_VALIDATE_SIGNATURES_SKIP_UNTIL` may disable proposer signature validation (#4071) |
| `TX_FANOUT_MAX_INFLIGHT` | No | `256` | Maximum transactions fanned out to peers concurrently |
| `TX_FANOUT_WAIT_SECONDS` | No | `8` | Seconds a transaction submit waits for peer fan-out |

### Dispute Resolution & Validator Authority

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `AITBC_DISPUTE_OWNER` | Bootstrap only | unset | `0x` address bootstrapping the dispute-contract owner while none is persisted; the next state transaction writes it into `disputes.json` (#4078) |
| `AITBC_DISPUTE_ARBITRATORS` | No | placeholder set | `0xaddr:score[,0xaddr:score...]` — real arbitrator identities replacing the placeholder set |
| `AITBC_DISPUTE_STATE_FILE` | No | chain DB | State backend override: a filesystem path, or `memory`/`none`/`off` for in-memory state |
| `AITBC_ISLAND_STATE_FILE` | No | chain DB | Island-manager state backend override, same path/`memory` semantics as `AITBC_DISPUTE_STATE_FILE` |
| `VALIDATOR_DEACTIVATION_AUTHORITY_ADDRESS` | Bootstrap only | unset (fail closed) | `0x` address allowed to deactivate validators at `block_height=None` (mempool pre-checks); the on-chain `validator_deactivation_authority` parameter wins whenever set |

### Escrow Settlement Sweeper

Two opt-in repair passes inside the escrow settlement sweeper; each has an `*_ENABLED` arm flag and a `*_DRY_RUN` observe-only flag.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `ESCROW_ORPHAN_REFUND_PASS_ENABLED` | No | off | Arm the orphan-refund repair pass |
| `ESCROW_ORPHAN_REFUND_PASS_DRY_RUN` | No | off | Log and count orphan-refund candidates without submitting |
| `ESCROW_PHANTOM_VOID_PASS_ENABLED` | No | off | Arm the phantom-void repair pass |
| `ESCROW_PHANTOM_VOID_PASS_DRY_RUN` | No | off | Log and count phantom-void candidates without writing |

### Monitoring

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `AITBC_NODE_METRICS_PORT` | No | `9009` | Port where the blockchain node main process exposes `/metrics` |

### Example blockchain.env (Hub Node - ait-mainnet)

```bash
# AITBC Environment Configuration
# This file contains shared environment variables

# Environment
NODE_ENV=production
DEBUG=false
LOG_LEVEL=INFO

# API Key Security
API_KEY_HASH_SECRET=<64-hex-from-openssl-rand-hex-32>
SECRET_KEY=production-secret-key-change-me-in-production
COORDINATOR_API_KEY=admin_prod_key_use_real_value
JWT_SECRET=production-jwt-secret-32-chars-long-change-me

# Redis Configuration
REDIS_URL=redis://localhost:6379/0
gossip_backend=broadcast
gossip_broadcast_url=redis://redis.example.com:6379

# Sync Configuration (bulk-sync gap recovery)
sync_manager_enabled=true
auto_sync_enabled=true
auto_sync_threshold=10

# Blockchain Configuration
CHAIN_ID=ait-mainnet
block_time_seconds=10

# RPC Configuration
rpc_bind_host=127.0.0.1
rpc_bind_port=8202

# Services Configuration
island_id=ait-mainnet-island
supported_chains=ait-mainnet,ait-testnet
db_encryption_enabled=false
default_peer_rpc_url=https://node1.example.net
MEMPOOL_DB_URL=postgresql+psycopg://aitbc_mempool:password@localhost:5432/aitbc_mempool
SYNC_STATE_ROOT_VALIDATION_ENABLED=true
WORKERS=1

# Monitoring Configuration
AITBC_NODE_METRICS_PORT=9009
```

### Example blockchain.env (Hub Node - ait-testnet)

```bash
# AITBC Environment Configuration

# Environment
NODE_ENV=production
DEBUG=false
LOG_LEVEL=INFO

# API Key Security
API_KEY_HASH_SECRET=<64-hex-from-openssl-rand-hex-32>
SECRET_KEY=production-secret-key-change-me-in-production
COORDINATOR_API_KEY=admin_prod_key_use_real_value
JWT_SECRET=production-jwt-secret-32-chars-long-change-me

# Redis Configuration
REDIS_URL=redis://localhost:6379/0
gossip_backend=broadcast
gossip_broadcast_url=redis://redis.example.com:6379

# Sync Configuration (following ait-mainnet)
sync_manager_enabled=true
auto_sync_enabled=true
auto_sync_threshold=10
default_peer_rpc_url=https://hub.example.net
subscription_enabled=true
subscription_transport=websocket

# Blockchain Configuration
CHAIN_ID=ait-testnet
block_time_seconds=10

# RPC Configuration
rpc_bind_host=127.0.0.1
rpc_bind_port=8202

# Services Configuration
island_id=ait-testnet-island
supported_chains=ait-testnet
db_encryption_enabled=false
MEMPOOL_DB_URL=postgresql+psycopg://aitbc_mempool:password@localhost:5432/aitbc_mempool
SYNC_STATE_ROOT_VALIDATION_ENABLED=true
WORKERS=1

# Monitoring Configuration
AITBC_NODE_METRICS_PORT=9009
```

---

### Additional blockchain-node variables

Complete set read by `aitbc_chain` code beyond the sections above —
coverage is enforced by `tests/test_env_doc_coverage.py`.

| Variable | Effect |
|---|---|
| `AITBC_CHAIN_ENV_FILE` | Explicit env-file path loaded before other resolution. |
| `AITBC_DB_ALLOW_FOREIGN_CHAINS` | One-off-tools escape hatch for the foreign-chain-db guard (FOREIGN-CHAIN-DB-1, #673): `1`/`true`/`yes`/`on` lets a process open an existing `data/<chain_id>/chain.db` whose chain id it does not declare (`supported_chains` / `bridge_supported_chains` / `chain_id`, or materialized here) — `database.py::_foreign_open_allowed`. Never set on a service; for ad-hoc ops tools opening a foreign store only. |
| `AITBC_SYNC_IMPORT_URL` / `AITBC_SYNC_SOURCE` | Default RPC endpoints for `aitbc_chain.sync_cli` import/source sync. |
| `STRICT_IMPORTS` | `true` makes the node refuse to start on optional-import failures instead of warning. |
| `TRUST_X_WALLET_ADDRESS` | Dev-only header trust for RPC auth — never enable on a live node. |
| `PEER_KEYS_DB` | Peer-key store path (default `DATA_DIR/data/peer_keys.db`). |
| `AITBC_PROTOCOL` | Public URL scheme override for deployments behind a reverse proxy. |
| `COORDINATOR_API_URL` | Coordinator API base URL the node talks to. |
| `HUB_RPC_URL` | Hub RPC endpoint for followers/bootstrap. |
| `RPC_PORT` / `P2P_PORT` | Node RPC and P2P bind ports. |
| `RPC_PUBLIC_ENDPOINT` | Externally reachable RPC URL advertised to peers. |
| `CROSS_SITE_REMOTE_ENDPOINTS` | Comma-separated cross-site RPC endpoints. |
| `CORS_ORIGINS` | Allowed CORS origins for the RPC/API surface. |
| `GOSSIP_AUTH_ENABLED` / `GOSSIP_AUTH_TIMEOUT` / `GOSSIP_AUTH_CHALLENGE_TTL` | Gossip authentication switch, handshake timeout, challenge TTL. |
| `GOSSIP_BROADCAST_URL` | Gossip broadcast backend (e.g. `redis://…`). |
| `GOSSIP_MAX_MESSAGE_SIZE` / `GOSSIP_MAX_MESSAGES_PER_MINUTE` / `GOSSIP_MAX_CONCURRENT_CONNECTIONS_PER_IP` | Gossip message-size cap, per-peer rate limit, per-IP connection cap. |
| `ESCROW_RELEASE_ADDRESS` / `escrow_settlement_authority` | Fallback escrow-settlement authority when the chain parameter is unset. |
| `ESCROW_FEE_RECIPIENT` / `escrow_fee_recipient` | Env fallback for the v11 `ESCROW_FEE_SWEEP` destination when the chain parameter is unset — consensus fails closed without it. Designate the treasury address at deploy time. |
| `ESCROW_FEE_SWEEP_ENABLED` | Signer-side switch (default off): when set, the escrow release route submits the `ESCROW_FEE_SWEEP` leg after a job's final settlement leg. |
| `ESCROW_FEE_SWEEP_PASS_ENABLED` / `ESCROW_FEE_SWEEP_PASS_DRY_RUN` | Settlement-sweeper fee-sweep pass controls (default off): `_ENABLED` arms the pass — split from `ESCROW_FEE_SWEEP_ENABLED`, which also gates the release-route retry; `_DRY_RUN` logs and counts without submitting. |
| `ESCROW_FEE_SWEEP_PASS_MIN_HEIGHT` | Floor height for the fee-sweep pass — jobs whose newest sealed settlement leg sits below it are skipped (`config.py:208`, default `35400` = the v11 activation; consumed at `rpc/escrow_settlement_sweeper.py:617`). **Must live in an env file the `aitbc-blockchain-rpc` unit loads** — the pass runs inside the rpc service, not `aitbc-blockchain-node`, so a node-env-only pin never reaches it. bc-2's zero-sweep defect was exactly this (floor `35400` excluded every bc-2 leg → tick-only metrics); the fix moved the pin into the shared `blockchain.env` on all five hosts. |
| `ESCROW_CHANGE_PASS_ENABLED` / `ESCROW_CHANGE_PASS_DRY_RUN` | Settlement-sweeper change-return pass controls (default off): `_ENABLED` arms it, `_DRY_RUN` logs and counts without submitting. Both unset → the pass is inert. |
| `HUB_BLOCKCHAIN_RPC_URL` | The proposer's RPC URL for the settlement sweeper's pending-tx probe; conventionally carries the `/rpc` suffix (bare base URLs accepted). Set on every host — a host whose `HUB_RPC_URL`/`BLOCKCHAIN_RPC_URL` points at itself would probe its own mempool, not the proposer's. |
| `GPU_RETIRED_IDS` | Comma-separated `gpu_id`s that `GPU_REGISTER`/`GPU_ALLOCATE` must not name — consensus-level since v10, so the value must be identical on every node (`fleet-config-check.sh` flags drift). |
| `ESCROW_RELEASE_LOOKUP_LIMIT` | Max sealed rows scanned when resolving a release (default 10). |
| `BRIDGE_RELEASE_AUTHORITY` | Fallback authority for `BRIDGE_RELEASE`/`BRIDGE_REFUND` signature checks (chain param takes precedence). |
| `BOND_ESCROW_ADDRESS` / `BOND_BURN_ADDRESS` / `BOND_SLASH_AUTHORITY_ADDRESS` | Bond escrow, burn sink, and slash-authority addresses. |
| `AGENT_ECONOMICS_OPERATOR_ADDRESS` | Verifying side of the agent-economics (staking/bounty) operator pair (`rpc/agent_economics_auth.py:17`): the rpc routes check the incoming operator signature against this address (`require_operator_signature`) and stamp it as `payload.auth.signer` on the revived v17 protocol transfers (`STAKE_LOCK`/`STAKE_RELEASE`/`BOUNTY_LOCK`/`BOUNTY_PAYOUT`/`BOUNTY_REFUND`); unset → the routes 503. Apply re-verifies the auth's signature plus its binding to the transfer — the signer stays unbound by design (node-local env, not consensus state). Lives in `aitbc-blockchain-rpc.env` on all five hosts (added in the v17 activation wave; the matching `AGENT_ECONOMICS_OPERATOR_KEY` signing key stays on the coordinator). |
| `ENERGY_OPERATOR_ADDRESS` | Operator address for energy-settlement flows. |
| `ENERGY_MAX_RATE_AGE_SECONDS` | Freshness window for a stored native AIT/EUR rate in quote verification — default `86400` everywhere (shared `DEFAULT_MAX_RATE_AGE_SECONDS` in `aitbc/market/energy_pricing.py`, bound by the coordinator `Settings` field, the node RPC fallback, and the CLI). 24h because the `aitbc-native-energy-rate-refresh` timer re-attests the stored rate every 12h; the window must outlast missed runs. Kept fleet-identical by `tests/unit/test_energy_window_defaults.py`. |
| `ENERGY_RATE_MIN_AIT_PER_EUR` / `ENERGY_RATE_MAX_AIT_PER_EUR` | Plausibility band for `POST /v1/market/native-energy/rate` and the refresher's pre-post check — defaults `0.5` / `8`. The max must stay under ~9.22: `ait_per_eur_scaled` stores rate×1e18 in an int64 column. |
| `TRUST_X_WALLET_ADDRESS` | See above — header-trust dev flag. |
| `LOG_SHIPPER_ENDPOINT` | Remote log-shipping endpoint. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | OpenTelemetry exporter endpoints. |
| `AITBC_NODE_METRICS_HOST` / `AITBC_NODE_METRICS_PORT` | Node metrics bind address. |
| `AITBC_FORCE_ENABLE_BLOCK_PRODUCTION` / `AITBC_FORCE_BLOCK_PRODUCTION_CHAINS` | Force-enable block production (override) / per-chain force list. |
| `BLOCK_PRODUCTION_CHAINS` | Chains this node may produce blocks for. |
| `PROPOSER_ID` / `VALIDATOR_SET` / `CONSENSUS_PROPOSER_ROUND_SECONDS` | Proposer identity, validator roster, PBFT round timing — drift-checked by fleet-config-check. |
| `GOSSIP_BACKEND` / `GOSSIP_MESH_PEER_URLS` | Gossip backend selection and static mesh peers. |
| `SYNC_STATE_ROOT_VALIDATION_ENABLED` | State-root validation during sync import. |

## blockchain-secrets.env Reference

**Location:** `/etc/aitbc/blockchain-secrets.env`
**Purpose:** Shared cluster authentication secrets. Contains API keys that must match across all nodes in the same island for authentication.
**Security Level:** Private - Contains sensitive authentication secrets. File permissions should be `600`.

**Source:** Generated per island and distributed out of band. **Never published over HTTP.**

Until v0.23 this file was served unauthenticated from `https://hub.example.net/agent/blockchain-secrets.env`, and this page printed the hub's live values as an "example". Both are fixed (V23-58); if you deployed before that, rotate — see [Rotating these secrets](#rotating-these-secrets).

### Authentication Secrets

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `COORDINATOR_API_KEY` | Yes | - | API key for Agent Coordinator authentication. Also the fallback credential for `X-Api-Key` miner auth (`aitbc/auth/dependencies.py`) — presenting it authenticates as role `miner`. |
| `SECRET_KEY` | Yes | - | Message authentication secret. Accepted **interchangeably with** `COORDINATOR_API_KEY` by the agent-coordinator coin-request and websocket routers, so the two are not independent: either value alone opens both. |
| `API_KEY_HASH_SECRET` | Yes | - | HMAC secret for API-key hash derivation. |
| `JWT_SECRET` | Yes | - | Token signing secret for JWT-secured coordinator endpoints. |

### Redis / Gossip Secrets

Cluster-wide backend secrets also live in this file:

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `REDIS_URL` | If using Redis | - | Full `redis://` or `rediss://` URL including credentials. Per-service DB indexes: [Redis fleet layout](redis-fleet.md). |
| `GOSSIP_BROADCAST_URL` | If using Redis gossip | - | `redis://` URL used by the hub's gossip broker. |

### Example blockchain-secrets.env

Generate the values; do not copy them from anywhere, including this page.

```bash
# Shared cluster secrets for one island -- placeholders, not usable values
COORDINATOR_API_KEY=<64 hex chars from `openssl rand -hex 32`>
SECRET_KEY=<a different 64 hex chars from a second `openssl rand -hex 32`>
API_KEY_HASH_SECRET=<64 hex chars from a third `openssl rand -hex 32`>
JWT_SECRET=<64 hex chars from a fourth `openssl rand -hex 32`>
# Redis backend URL with password (only for hub/validator deployments)
# REDIS_URL=redis://:<password>@localhost:6379/0
```

Use two different values. Because the coordinator routers accept either one, reusing a single value for both means a leak of one is a leak of the other, with nothing left to fall back on during rotation.

### Services That Load This File

- `aitbc-wallet.service` - For wallet daemon authentication
- `aitbc-agent-coordinator.service` - For Agent Coordinator authentication
- `aitbc-blockchain-rpc.service` - For authenticated RPC endpoints (if needed)

### Security Notes

- **File permissions:** Should be `600` (owner read/write only)
- **Distribution:** Out of band only. These are credentials, not configuration — "open island" describes who may *join* the chain, not who may *authenticate* to its services.
- **Consistency:** All nodes in the same island must use the same keys
- **Not needed to follow the chain as a plain follower:** a follower only needs `blockchain.env` and `genesis.json`. The `aitbc-blockchain-node` service will load `blockchain-secrets.env` if it exists, but it is not required and must not be distributed to new followers. Install it only on hosts running `aitbc-wallet`, `aitbc-agent-coordinator`, `aitbc-blockchain-rpc` (hub/validator), or `aitbc-blockchain-event-bridge`.

### Setup Instructions

```bash
# Generate one island's secrets, on the hub, once
umask 077
{ echo "COORDINATOR_API_KEY=$(openssl rand -hex 32)"
  echo "SECRET_KEY=$(openssl rand -hex 32)"; } > /etc/aitbc/blockchain-secrets.env
```

Copy the file to joining nodes over an authenticated channel — `scp`, your configuration
manager, or a secrets store. Do not put it behind a URL.

### Rotating these secrets

Rotate if the file was ever fetched over HTTP, or if you deployed a hub whose values came
from a published example.

Because JWT and API-key material is frozen at process import (see [When configuration changes take effect](#when-configuration-changes-take-effect-restart-required)), rotation is always a **restart workflow**, not a live patch:

1. Generate and install new values in the env files on every host that must share them.
2. **Restart together** every unit that reads those variables — staggered restarts leave a window where some processes verify tokens with the old `JWT_SECRET` / `API_KEY_HASH_SECRET` while others issue with the new one (#1718).
3. Prefer the scripted ordering in `aitbc-ops:scripts/ops/rotate_jwt_secret.sh` / `rotate_api_key_secret.sh` when using them; if you edit by hand, mirror the same “all consumers at once” rule.

Signing keys (`ESCROW_RELEASE_PRIVATE_KEY`, bridge/wallet keys) follow the same rule: env change → restart the signing service before relying on the new key.

### Additional secrets

| Secret | Purpose |
|---|---|
| ~~`AITBC_DB_KEY`~~ | **Removed (#3078).** Was read once at import and never consumed — the real chain-DB encryption path is `DB_ENCRYPTION_ENABLED` + `DB_ENCRYPTION_KEY_PATH` (key file at `/etc/aitbc/secrets/db_encryption.key`). Do not set the old name; it does nothing. |
| `BLOCKCHAIN_RPC_API_KEY` / `BLOCKCHAIN_RPC_API_KEY_PEERS` | RPC API keys (client access / peer auth). |
| `BRIDGE_LEDGER_API_KEY` | Dedicated `X-API-Key` credential for the bridge-ledger service (`BRIDGE_LEDGER_URL`) — the ledger may be a different host whose expected rpc key differs from the local one; falls back to `BLOCKCHAIN_RPC_API_KEY` when unset (`cross_chain/bridge_ledger.py`). Secret — never print a value. |
| `ESCROW_RELEASE_PRIVATE_KEY` / `BRIDGE_RELEASE_PRIVATE_KEY` | Signing keys for escrow/bridge release authority. |
| `BRIDGE_RELEASE_KEYS_JSON` | Per-target-chain release signing keys as a JSON map, `{"<target_chain_id>": "<hex key>"}` — a named target's key wins over `BRIDGE_RELEASE_PRIVATE_KEY`, so a node serving several bridge directions signs each credit with the authority the target chain expects (Refs #692, `state/bridge_credit.py`). Secret — shape shown only, never a value. |
| `GENESIS_WALLET_ADDRESS` / `GENESIS_WALLET_PRIVATE_KEY` | Treasury (genesis) wallet identity + key. |
| `KEYSTORE_PASSWORD` | Keystore decryption password. |
| `NODE_WALLET_ADDRESS` | Node's own wallet identity. |

## website.env Reference

**Location:** `/etc/aitbc/website.env` (optional — see `examples/website.env.example`)
**Purpose:** White-label branding for the public website served by the hub — domain, chain id, and contact email shown on the site and in `/rpc/network-info`.

The site is served by nginx straight from the `website/` checkout. When this
file exists, `aitbc-ops:scripts/ops/render-website.sh` (invoked by `update.sh` after
every pull) rewrites the committed domain/chain-id tokens in the static files.
Without the file nothing is rendered and the committed values are served.

### Variables

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `WEBSITE_DOMAIN` | No | `AITBC_HOSTNAME`, then `HUB_DISCOVERY_URL` (node.env) | Public domain the site is served on — rewritten into `sitemap.xml`, `robots.txt`, `llms.txt`, `structured-data.jsonld`, `index.html`, `follower-api-key-announcement.html` |
| `WEBSITE_CHAIN_ID` | No | `CHAIN_ID` (node.env) | Chain id used by `config.js`, `dashboard.js`, `follower-api-key-announcement.html` |
| `CONTACT_EMAIL` | No | `operator@aitbc.invalid` | Contact shown in the site footer and in `/rpc/network-info` |

### Services That Load This File

- `aitbc-blockchain-rpc.service` — `CONTACT_EMAIL` for the network-info payload
- `aitbc-ops:scripts/ops/render-website.sh` — all variables (runs under `update.sh`, not a service)

### Example

```bash
WEBSITE_DOMAIN=hub.example.net
WEBSITE_CHAIN_ID=ait-hub.example.net
CONTACT_EMAIL=operator@example.net
```

### Notes

- On the canonical deployment the values equal the committed tokens, so the
  render is a no-op and the working tree stays clean.
- Last-rendered values are tracked in `/etc/aitbc/.website-rendered.env`; to
  revert, remove both env files and `git checkout -- website/`.
- Only meaningful on hosts that serve the site (the hub). Followers can skip it.

---

## coordinator.env / Stale Miner Reaper Reference

**Location:** `/etc/aitbc/aitbc-coordinator-api.env` (unit `EnvironmentFile`) or `apps/coordinator-api/.env.example`
**Purpose:** Control the background reaper that marks miners with stale heartbeats as `OFFLINE`.

### Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `COORDINATOR_STALE_MINER_REAPER_ENABLED` | `true` | Start the reaper at coordinator startup. Set to `false` to disable. |
| `COORDINATOR_STALE_MINER_REAPER_INTERVAL_SECONDS` | `60` | Seconds between sweeps. |
| `COORDINATOR_MINER_HEARTBEAT_CUTOFF_SECONDS` | `300` | A miner whose `last_heartbeat` is older than this is marked `OFFLINE` and its `inflight` count is reset. |

### Example

```bash
COORDINATOR_STALE_MINER_REAPER_ENABLED=true
COORDINATOR_STALE_MINER_REAPER_INTERVAL_SECONDS=60
COORDINATOR_MINER_HEARTBEAT_CUTOFF_SECONDS=300
```

### Agent economics operator signing (hub only)

| Variable | Default | Description |
|----------|---------|-------------|
| `AGENT_ECONOMICS_OPERATOR_KEY` | unset | Private key (hex) the coordinator signs agent-economics staking/bounty payloads with (`config.py:337`; used at `contexts/blockchain/services/blockchain.py:61`). The signature becomes `payload.auth` on the revived v17 protocol transfers; the node's rpc verifies it against `AGENT_ECONOMICS_OPERATOR_ADDRESS`. Signing side — hub only; unset raises `RuntimeError` on the first signed call. |

### Development-only flags — never set on a live node

| Variable | Default | Description |
|----------|---------|-------------|
| `AGENT_INTEGRATION_ZK_MOCK` | unset | **Dangerous if set.** Enables a mock ZK proof service that mints fake proof ids and always reports `verified: true` to `POST /v1/agents/integration/integrations/zk/{id}` — operator-facing "verification" becomes theatre. Development/testing only; `fleet-config-check.sh` flags it if found in any env file or the running coordinator process. |

```bash
# 1. On the hub: generate replacements (as above), keeping the old file for step 3
# 2. Distribute to every node running wallet / agent-coordinator / event-bridge
# 3. Restart those services together -- the old and new keys are not accepted
#    simultaneously, so nodes mid-rotation will 401 against each other
systemctl restart aitbc-agent-coordinator aitbc-wallet aitbc-blockchain-event-bridge
```

Rotation is the only remedy once a value has been served publicly. Removing the endpoint does not un-publish what was already fetched, cached, or indexed.

---

## Consensus and state-transition knobs

### Block production and validator quorum

| Variable | Effect |
|---|---|
| `ENABLE_BLOCK_PRODUCTION` | Master switch for block production on the node. Followers/customer nodes run `false`; the proposer/hub and PBFT validators run `true`. |
| `AITBC_FORCE_ENABLE_BLOCK_PRODUCTION` | Same override surface; used to force-enable on nodes whose role would otherwise keep production off. |
| `MULTI_VALIDATOR_CONSENSUS_ENABLED` | Enables the PBFT-style multi-validator path (attestation-collecting blocks instead of single-proposer). |
| `MULTI_VALIDATOR_MIN_ATTESTATIONS` | Minimum non-proposer attestations a block needs (default 2). If fewer validators are active, the effective minimum is reduced and logged rather than rejecting every block. |

### State-transition version heights (`STATE_TRANSITION_V<N>_HEIGHT`)

Consensus rules change by *height*, not by flag. Each `v<n>` adds rules to
transaction application/validation; blocks below the activation height replay
under the old, lenient rules so sealed history stays valid.

> **bc-2 note**: the heights quoted in this table (11000, 24000, 24650,
> 24800, 32100, 35400, 37500, and the shadow-mode v9 behavior) are the old
> chain's history. On the `bc-2` chain every `STATE_TRANSITION_V<N>_HEIGHT`
> through v16 is set to 1 — all rules apply from the first block after
> genesis. `STATE_TRANSITION_V17_HEIGHT` and `STATE_TRANSITION_V18_HEIGHT`
> are the exceptions: pinned at `8900` and `9600` on all five hosts in the
> 28 Oct activation wave (`docs/ops/v17-activation-runbook.md`,
> `docs/ops/v18-activation-runbook.md`).

> **Cumulative pins (#3994)**: the effective rule version at a height is the
> *highest* rung whose pin is set and ≤ that height
> (`get_block_version_for_height` scans v33→v3). Rung N already includes
> every lower rung's rules, so a lower pin is masked — it can never take
> effect — wherever a higher pin's height is at or below its own (the
> #3983 wave pinned V28=46125 while V29=34868 was already live). Startup
> logs a warning for explicitly masked pins; treat per-version pins as one
> cumulative ladder, not independent switches — pin only the rung you
> intend to activate and expect lower pins to be informational.

| Height knob | What activates |
|---|---|
| `STATE_TRANSITION_V2_HEIGHT` | Block-versioned apply rules (unversioned blocks below it replay as v1). |
| `STATE_TRANSITION_V3_HEIGHT` | Per-escrow custody; new blocks stamp `state_transition_version=3`. |
| `STATE_TRANSITION_V4_HEIGHT` | Consensus stake-lock windows — `STAKE_RELEASE` must name matured lock txs. Hardcoded 11000. |
| `STATE_TRANSITION_V5_HEIGHT` | Fail-closed authority gates: settlement authority, `governance_executors`, bridge pseudo-sender. Hardcoded 24000. |
| `STATE_TRANSITION_V6_HEIGHT` | `BRIDGE_REFUND` must name its sealed `BRIDGE_LOCK`. Env-gated — set identically on every node; `fleet-config-check.sh` flags drift. |
| `STATE_TRANSITION_V7_HEIGHT` | `GPU_REGISTER` for an existing gpu_id must come from the recorded registrant. Hardcoded 24650. |
| `STATE_TRANSITION_V8_HEIGHT` | Stamped-version integrity — the height-derived version governs, mismatched stamps log `block_version_stamp_mismatch_total`. Hardcoded 24800. |
| `STATE_TRANSITION_V9_HEIGHT` | Sender-signature enforcement at apply + attestation. **Unset = shadow mode**: would-rejects log and count `v9_would_reject_*_total` instead of rejecting. Pin only after shadow counters stay clean. |
| `STATE_TRANSITION_V10_HEIGHT` | `GPU_DEREGISTER` (the registrant sets its GPU to `deactivated`) and no new `GPU_ALLOCATE` on a deactivated GPU. **Baked default 32100** — hardcoded like v4 to v9 after the fleet-wide activation on 2026-10-02. An env value only overrides that default; keep it identical on every node (`fleet-config-check.sh` flags drift). Below the height a sealed `GPU_DEREGISTER` replays as a plain transfer, and every node must run a build that knows the type *before* the height. |
| `STATE_TRANSITION_V11_HEIGHT` | `ESCROW_FEE_SWEEP` — the settlement authority drains a settled job's custody residue (withheld platform fee plus dust) to the on-chain `escrow_fee_recipient`. **Baked default 35400** — hardcoded like v4 to v10 after the fleet-wide activation on 2026-10-05. An env value only overrides that default; keep it identical on every node (`fleet-config-check.sh` flags drift). Below the height a sealed `ESCROW_FEE_SWEEP` replays as a plain transfer, and every node must run a build that knows the type *before* the height. |
| `STATE_TRANSITION_V12_HEIGHT` | Authority-parameter value checks — a `GOVERNANCE_EXECUTE` `parameter_change` to one of the five authority parameters (`governance_executors`, `bond_slash_authority`, `bridge_release_authority`, `escrow_settlement_authority`, `escrow_fee_recipient`) must carry a well-formed value: non-empty canonical 0x+40-hex address elements, no zero address, no duplicates, one element for the single-address parameters, and — for `governance_executors` — at least one member holding the executor minimum (`DEFAULT_TX_FEE_UNITS`, 360000). **Default 37500** (baked — the height sealed fleet-wide at block 37500); an explicit env value still overrides the default, so a removed line behaves identically to `37500` on this build. `fleet-config-check.sh` flags text drift between hosts. Below the height a malformed value seals exactly as before. |
| `STATE_TRANSITION_V13_HEIGHT` | ACT-1 shared activation (v13 rules: execution payload commitment). **Baked default 46100** (`SHARED_ACTIVATION_HEIGHT`); env value overrides — keep identical fleet-wide (`fleet-config-check.sh` flags drift). `V13_HEIGHT_NOT_ARMED` parks the rules as dead code. |
| `STATE_TRANSITION_V14_HEIGHT` | V-3 + V-4 at the same shared ACT-1 height: block headers carry `aux_state_root` (fingerprint over the committed side tables, bound into the block hash and verified at import); a `BRIDGE_LOCK` without derivable leaf data is refused at apply. **Baked default 46100**; moves together with v13 — the STOP-rule "move H" path sets both on every host. |
| `STATE_TRANSITION_V15_HEIGHT` | EDGE-REG-CONSENSUS-1: `edge_node_registration` leaves the committed side-table set (12 tables instead of 13 at/after the height). **Default unset (unarmed)** — the activation pin is set on every host together with the validator restart wave; a mid-rollout mixed set would reject blocks as `aux_state_root` mismatches. `fleet-config-check.sh` flags drift. |
| `STATE_TRANSITION_V16_HEIGHT` | GPU-ADMISSION-1 (#384): a `GPU_ALLOCATE` must name `allocation_id` and an existing `gpu_id` — validate_transaction refuses at/after the height, mempool admission refuses at the door; below it apply keeps minting `alloc_<uuid4>`. **Default unset (unarmed)** — the activation pin is set on every host together with the validator restart wave. `fleet-config-check.sh` flags drift. |
| `STATE_TRANSITION_V17_HEIGHT` | BNT-1 revival: unsigned protocol transfers carrying a verified `payload.auth` seal again for `STAKE_LOCK`, `STAKE_RELEASE`, `BOUNTY_LOCK`, `BOUNTY_PAYOUT`, `BOUNTY_REFUND` (HTLC and AUTO_STAKE stay dead — they emit no auth). The auth must pass signature verification plus transaction-field binding at apply, in both the sequential and pure paths, and at remote attestation. **Default unset (unarmed)** — the pin is set on every host together with the validator restart wave; a mixed fleet rejects the revived types on unarmed nodes. On bc-2 the pin was `8900` on all five hosts (28 Oct activation wave); it must stay identical on every validator — each node resolves its own transition heights at apply time, so a mismatch is a replay/fork vector. `fleet-config-check.sh` flags drift. **Code-pinned since `13f72546f`:** the default in `config.py` is now the literal `8900` (`None` still means unarmed) and the bc-2 env pins were removed fleet-wide — the env var is now override-only (islands and new chains still pin; `bc-2-island-1` carries `=1`). |
| `STATE_TRANSITION_V18_HEIGHT` | v18 deterministic committed-apply (remediates `docs/design/v14-aux-root-nondeterminism.md`): at/after the height the apply output is a pure function of (transaction, prior state, block header) — `stake` leaves the committed side-table set (`COMMITTED_TABLES_V18`), liquidity stake ids derive `liq_<tx_hash[:16]>` instead of `secrets.token_hex`, and every `datetime.now(UTC)` on the apply path (locked_until, accrual elapsed, bond verdict) is replaced by the sealed header timestamp. On bc-2 the pin is `9600` on all five hosts (28 Oct activation wave, `docs/ops/v18-activation-runbook.md`); it must stay identical on every validator — each node resolves its own transition heights at apply time, so a mismatch is a replay/fork vector. **Code-pinned since `ec56c320d`:** the default in `config.py` is the literal `9600` (`None` still means unarmed) and the env var is override-only — a pin, where set, must carry the same literal (islands and new chains pin their own). `fleet-config-check.sh` flags drift. |
| `STATE_TRANSITION_V19_HEIGHT` | Consensus refusal of `BOND_LOCK` top-ups on non-active bonds (BOND-LOCK-TOPUP-SLASHED-1, #782): topping up a `slashed`/`released` bond used to raise `amount` while the row kept its terminal status, stranding the funds — at/after the height validate and admission refuse it. **Default unset (unarmed)** — the activation pin is set on every host together with the validator restart wave. `fleet-config-check.sh` flags drift. |
| `STATE_TRANSITION_V20_HEIGHT` | Unsigned `value` may not diverge from the signed `amount` (#1066), and `BOND_LOCK` binds the signer to the payload `provider` with `lock_days` in 1–3650 (#1067). **Default unset (unarmed)** — activation pin set fleet-wide with the restart wave. `fleet-config-check.sh` flags drift. |
| `STATE_TRANSITION_V21_HEIGHT` | On-chain agent spend sessions (AGENT-SPEND-B-1, #1142): `AGENT_SESSION_GRANT`/`AGENT_SESSION_REVOKE` manage `agent_spend_session`; a session-bound sender (≥1 unrevoked session for its address) must name a live `payload.session_id` on `TRANSFER`/`ESCROW_LOCK`; spends charge `agent_spend_ledger` per day bucket (`block_height // 1290`) against `daily_cap`, atomically with the balance debit. Both tables join the committed fingerprint set at v21. **Default unset (unarmed)** — the bc-2 activation pin `22000` is set on every host together with the validator restart wave. `fleet-config-check.sh` flags drift. |

**Effective-heights rule**: heights v4/v5/v7/v8 are consensus and hardcoded in
`aitbc_chain/config.py` — env files cannot move them (an env-drifted fleet
would fork), and `fleet-config-check.sh` flags an env-set value that shadows
a code pin. Only v2/v3/v6/v9/v10/v11 are operator-settable; set them identically on
every node.

Bridge payout/deposit knobs (`BRIDGE_*`, `PAYOUT_*`, `MIN_ETH_DEPOSIT`) live in
`apps/bridge-monitor/README.md` — the canonical reference, kept in sync with
the code by a docs-coverage test.

## Environment File Loading Order

Systemd services load environment files in the order specified in the `[Service]` section. Later files can override earlier ones.

**Example (aitbc-blockchain-rpc.service):**

```ini
EnvironmentFile=-/etc/aitbc/blockchain.env
EnvironmentFile=-/etc/aitbc/node.env
EnvironmentFile=-/etc/aitbc/%N.env
EnvironmentFile=-/etc/aitbc/%N-override.env
EnvironmentFile=-/etc/aitbc/website.env
EnvironmentFile=-/etc/aitbc/blockchain-secrets.env
EnvironmentFile=-/etc/aitbc/validator-secrets.env
```

**Loading order:**

1. `blockchain.env` - Public base blockchain configuration
2. `node.env` - Node-specific settings
3. `%N.env` - Service-specific settings
4. `%N-override.env` - Service-specific local overrides
5. `website.env` - Website branding (optional)
6. `blockchain-secrets.env` - Cluster-wide secrets (overrides public files)
7. `validator-secrets.env` - Consensus-signing keys, blockchain services only (highest priority)

---

## Service Dependencies

### Blockchain Node Services

- **aitbc-blockchain-node.service:** Loads `%N.env`, `blockchain.env`, `node.env`, `blockchain-secrets.env`
- **aitbc-blockchain-rpc.service:** Loads `blockchain.env`, `node.env`, `%N.env`, `blockchain-secrets.env`

### Agent Services

- **aitbc-agent-coordinator.service:** Loads `blockchain.env`, `node.env`, `blockchain-secrets.env`, `aitbc-agent-coordinator.env`
- **aitbc-hermes-agent.service:** Loads `hermes.env` (optional)

`POST /api/v1/auth/login` on the agent-coordinator requires three tier
passwords — `ADMIN_PASSWORD`, `OPERATOR_PASSWORD`, `USER_PASSWORD` — read
from `aitbc-agent-coordinator.env` (`routers/auth.py` 500s when any is
unset). `setup.sh` generates them into
`/etc/aitbc/credentials/agent_{admin,operator,user}_password` and writes
them into the env file on fresh installs (#3078); on existing installs add
them manually and restart `aitbc-agent-coordinator`.

### Shop gate services

The paid-job gate services (`aitbc-whisper`, `aitbc-ffmpeg`, `aitbc-ollama-gate`, `aitbc-hermes-agent`) verify `X-Access-Key`/`X-Access-Secret` tokens against the market service via `aitbc/shop_gate.py` (`MARKET_VERIFY_URL`, default `http://127.0.0.1:8102`). On shop nodes there is no local market service, so each unit loads an optional per-host env file that must carry the market endpoint:

| Service | Env file |
|---|---|
| `aitbc-whisper.service` | `-/etc/aitbc/whisper.env` (see `apps/whisper/whisper.env.example`) |
| `aitbc-ffmpeg.service` | `-/etc/aitbc/ffmpeg.env` (plus `blockchain.env`, `node.env`, `blockchain-secrets.env`; see `apps/ffmpeg/ffmpeg.env.example`) |
| `aitbc-ollama-gate.service` | `/etc/aitbc/ollama-gate.env` (required — the only file loaded; see `apps/ollama_gate/ollama-gate.env.example`, #4047) |
| `aitbc-hermes-agent.service` | `-/etc/aitbc/hermes.env` (optional; see `apps/hermes_agent/hermes.env.example`) |

| Variable | Purpose |
|---|---|
| `MARKET_VERIFY_URL` | Base URL of the market service used to verify paid-job access tokens (e.g. `https://<market-host>:8102`). Unset falls back to `http://127.0.0.1:8102`, which is only correct on hosts running `aitbc-market`; `shop_gate` logs a startup warning when the default is in effect, and each service's `/health` reports the effective value as `market_verify_url` (#2318). |
| `SHOP_GATE_SERVICE_TYPES` | Comma-separated `service_type` allowlist binding paid-job tokens to this unit (#4384): `whisper`, `ffmpeg`, `hermes`, or `ollama,cloud_ollama` on ollama-gate. **Required for paid work** — empty or unset makes every gated call refuse with 403; `shop_gate` logs a startup error and each unit's `/health` (and hermes `/ready`) reports not-ready (#4415). |

### Wallet Service

- **aitbc-wallet.service:** Loads only the dedicated `aitbc-wallet.env` (required — see `apps/wallet/aitbc-wallet.env.example` for the full variable list). The shared `blockchain.env`/`blockchain-secrets.env`/`node.env`/`exchange.env` are deliberately not loaded: `EnvironmentFile` cannot filter keys, and the wallet needs only a subset (#3306).

- **File-wallet auto-import exclusions (#4592):** at startup the service scans `/var/lib/aitbc/wallets/*.json` and imports everything into the daemon. That directory is a shared drop-point — key files consumed directly by other tooling (ops-signer's `ops.json`, bridge/stress wallets encrypted with their own passwords) live there too and used to log `Permission denied`/`failed to decrypt` warnings on every restart, masking real import failures. Set `WALLET_IMPORT_EXCLUDE=ops.json,sepolia` (comma-separated, matches filename or stem) so intentional non-imports leave the import set; a wallet file that still fails after that is a genuine failure worth investigating.

### CLI

- **aitbc CLI:** Loads `blockchain.env` and `node.env` via `get_config()`

### Governance service

- **aitbc-governance.service:** Loads `aitbc-governance.env` (optional keys below).

| Variable | Purpose |
|---|---|
| `GOVERNANCE_TIMELOCK_BLOCKS` | Execution timelock after voting ends, in blocks. **Repo default 1290** (`apps/governance/src/governance_service/config.py`) — ~24h at the live bc-2 cadence (~67s/block, #758). The pre-#758 default was 43200 (sized for a hypothetical 2s cadence). Every fleet host that runs `aitbc-governance` must expose the same effective value: check `GET /v1/governance/status` → `timelock_blocks`, or `fleet-config-check.sh` (section *governance execution timelock*). Omitting the env var is equivalent to **1290** when the unit matches the current repo build. |

---

## Node Role Patterns

### Hub Node (Block Producer)

**Characteristics:**

- `enable_block_production=true`
- `block_production_chains=<chain-id>`
- `p2p_peers=` (empty or minimal)
- `auto_sync_enabled=false` (for its own chain)
- Creates genesis block locally

**Example:** `hub` for the primary chain, a designated hub for each additional chain

### Follower Node

**Characteristics:**

- `enable_block_production=false`
- `block_production_chains=` (empty)
- `subscription_enabled=true`
- `default_peer_rpc_url=https://hub.example.net` (base URL, no `/rpc` suffix)
- `auto_sync_enabled=true`
- Does **not** run `aitbc-blockchain-p2p` (hub-only service)
- Receives blocks via lease-based subscription over RPC (WebSocket push)
- Syncs genesis from hub

**Example:** a follower node following both chains

---

## Common Issues and Solutions

### Issue: "Gap detected" errors

**Cause:** Node is receiving blocks but missing intermediate blocks

**Solution:**

```bash
# Enable auto-sync
auto_sync_enabled=true
default_peer_rpc_url=https://hub.example.net
```

### Issue: Fork detection errors

**Cause:** Multiple nodes with same `proposer_id` producing blocks simultaneously

**Solution:**

```bash
# On follower nodes
enable_block_production=false
```

### Issue: P2P service fails to start

**Cause:** Missing `p2p_bind_host` or `p2p_bind_port` (hub nodes only)

**Solution:**

```bash
# Add to node.env (hub nodes only — followers don't need the p2p service)
p2p_bind_host=127.0.0.1
p2p_bind_port=8200   # default is 8200 — 7070 is the hub-only gossip relay (wrapper flag); setting it here collides with aitbc-blockchain-p2p on the same host
```

### Issue: Chain ID mismatch

**Cause:** `supported_chains` not set explicitly

**Solution:**

```bash
# Always set explicitly in blockchain.env
supported_chains=ait-mainnet,ait-testnet
```

### Issue: "COORDINATOR_API_KEY not set" error

**Cause:** `blockchain-secrets.env` not loaded or missing

**Solution:**

```bash
# Add to service file
EnvironmentFile=/etc/aitbc/blockchain-secrets.env

# Ensure file exists -- copy it from the hub over an authenticated channel
scp hub:/etc/aitbc/blockchain-secrets.env /etc/aitbc/blockchain-secrets.env
chmod 600 /etc/aitbc/blockchain-secrets.env
```

If this node only follows the chain, the real fix is the opposite one: drop the
`EnvironmentFile=/etc/aitbc/blockchain-secrets.env` line, because `blockchain-node` never
reads either variable.

### Issue: Service fails to start with "Failed to load environment files"

**Cause:** One of the specified `EnvironmentFile` paths doesn't exist

**Solution:**

```bash
# Ensure all referenced files exist
ls -la /etc/aitbc/blockchain.env /etc/aitbc/node.env /etc/aitbc/blockchain-secrets.env
```

### Issue: Database location mismatch

**Cause:** `DATABASE_URL` doesn't match actual database path

**Solution:**

```bash
# Use correct path (default is /var/lib/aitbc/data/<chain-id>/chain.db)
# Don't override DATABASE_URL unless using PostgreSQL
```

---

## Validation Checklist

Before starting services, verify:

- [ ] `NODE_ID` is unique across all nodes
- [ ] `p2p_node_id` is unique across all nodes
- [ ] `proposer_id` is unique for each proposer node
- [ ] `p2p_bind_host` and `p2p_bind_port` are set (hub nodes only)
- [ ] `supported_chains` matches the network chain ID
- [ ] `island_id` is set correctly
- [ ] `auto_sync_enabled` is `true` for follower nodes
- [ ] `enable_block_production` is `false` for follower nodes
- [ ] `default_peer_rpc_url` points to hub base URL for followers (no `/rpc` suffix)
- [ ] `subscription_enabled` is `true` for follower nodes
- [ ] Redis URLs are correct and accessible
- [ ] `blockchain-secrets.env` exists and has correct permissions (600)
- [ ] `COORDINATOR_API_KEY` and `SECRET_KEY` match hub's shared secrets
- [ ] All three environment files exist at `/etc/aitbc/`

---

## Related Documentation

- Adding Third Node Guide - Real-world setup example
- Node Deployment Guide - Infrastructure setup
- [Blockchain Node Schema](../apps/blockchain-node/SCHEMA.md) - Database schema reference
- bc-2 Environment Set (`aitbc-ops:docs/deployment/bc2-environment-set.md`) - the `bc-2` chain environment-variable set
- bc-2 Consumers (`aitbc-ops:docs/deployment/bc2-consumers.md`) - the `bc-2` cut-day consumer table
- [bc-2 Reset Runbook](bc2-reset-runbook.md) - the `bc-2` reset-day plan (planning only; nothing authorized)
- bc-2 Drain Checklist (`aitbc-ops:docs/deployment/bc2-drain-checklist.md`) - old-chain items to settle or clear before the cut
- Multi-Node Setup Core - Workflow guide

---

**Version:** 1.0
**Last Updated:** 2026-05-19
**Status:** Complete
