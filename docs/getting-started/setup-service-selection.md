# AITBC Setup - Service Selection

**Last Updated**: 2026-10-04
**Version**: 1.2

## Role-Based Service Selection

`setup.sh` automatically determines which services to enable and start based on the node's configuration. The service list is built by combining two independent axes:

- **Axis 1** (`BLOCKCHAIN_MODE`): hub services or follower services
- **Axis 2** (`MARKET_ROLE`): shop services (if `shop`) or nothing extra (if `customer`)

Both axes are evaluated independently and their service lists are merged. This means a `hub+shop` node gets both hub services AND shop services, not just one or the other.

### Service Combinations

| BLOCKCHAIN_MODE | MARKET_ROLE | Services | Count |
|----------------|-------------|----------|-------|
| hub | customer | base + hub | 17 |
| hub | shop | base + hub + shop | 23 |
| follower | customer | base + follower | 9 |
| follower | shop | base + follower + shop | 15 |

### Base Services (All Nodes)

Every node gets these services enabled and started:

| Service | Port | Description |
|---------|------|-------------|
| `aitbc-blockchain-node` | 9009 | Core blockchain node (chain listener on 127.0.0.1:9009) |
| `aitbc-blockchain-rpc` | 8202 | Blockchain RPC API |
| `aitbc-wallet` | 8108 | Wallet daemon |
| `aitbc-recovery` | — | Boot recovery (relinks systemd + loads secrets) |
| `aitbc-monitoring` | 8002 | System monitoring (uvicorn health/metrics HTTP on 127.0.0.1:8002) |
| `aitbc-backup` | — | Daily backup service |
| `aitbc-trading` | 8104 | Trading service (inter-chain offer sync, gossip integration) |
| `aitbc-governance` | 8105 | Governance service (proposals, voting — all nodes participate) |

### Hub Services (BLOCKCHAIN_MODE=hub)

In addition to base services, hub nodes get:

| Service | Port | Description |
|---------|------|-------------|
| `aitbc-blockchain-p2p` | 7070 | P2P network service |
| `aitbc-coordinator-api` | 8203 | Coordinator API (agent management, jobs) |
| `aitbc-api-gateway` | 8201 | Public API gateway (reverse proxy) |
| `aitbc-exchange` | 8106 | Exchange API |
| `aitbc-market` | — | Market service |
| `aitbc-bridge-monitor` | — | ETH↔AIT bridge monitor |
| `aitbc-blockchain-event-bridge` | 8205 | Blockchain event → service trigger bridge |
| `aitbc-agent-coordinator` | 8107 | Agent coordination backend (WebSocket PING/PONG, REQUEST_COINS) |
| `aitbc-blockchain-explorer` | 8100 | Blockchain explorer API |

### Follower Services (BLOCKCHAIN_MODE=follower)

In addition to base services, follower nodes get:

| Service | Port | Description |
|---------|------|-------------|
| `aitbc-blockchain-explorer` | 8100 | Blockchain explorer API |

Block sync from the hub (lease-based subscription) is handled by `aitbc-blockchain-node` itself; the separate `aitbc-blockchain-sync` unit was removed in `5f98fad8b2`.

### Shop Services (MARKET_ROLE=shop)

In addition to the blockchain mode services, shop nodes get:

| Service | Port | Description |
|---------|------|-------------|
| `aitbc-gpu` | 8101 | GPU service API (advertises hardware to coordinator) |
| `aitbc-miner` | — | GPU compute provider client (registers with coordinator, sends heartbeats) |
| `aitbc-coordinator-api` | 8203 | Coordinator API (for local job coordination) † |
| `aitbc-edge` | 8111 | Edge compute API (GPU job dispatch, health reporting) |
| `aitbc-pool-hub` | 8210 | Mining pool hub (pool join/leave, miner registration) † |

`aitbc-market` is **not** a shop service (#4563): market is hub-side, never a
shop-local copy — a local market would run a divergent database (island
listings live on the hub) and edge reaches the island market through
`MARKET_URL` like every other cross-service endpoint. It was removed from
`setup.sh`'s shop enable list after the 2026-12-09 drift incident, where the
shop redeploy enabled `aitbc-market` on node2 and it ran a divergent empty
market for two days. A `hub+shop` node still gets market through the hub
service list. (The stale "needed by edge" justification came from the
fallback default in edge's config, which pointed at a localhost market port.)

† **Fleet divergence (verified 2026-10-04, placement rechecked B4 2026-12-10):** both †-marked units are still in
`setup.sh`'s shop enable list — a fresh `setup.sh` shop install still enables
them — but neither runs on the fleet shop node2: `aitbc-coordinator-api` was
removed in the Oct-1 teardown (the miner coordinates against the hub), and
`aitbc-pool-hub` is excluded from `link-systemd.sh`'s shop link set
(`EXTRA_SERVICES` opt-in) and runs on **hub and hub1** only (not node2).
`aitbc-coordinator-api` and `aitbc-api-gateway` are **hub-only** for coordinator; api-gateway also runs on node2 (:8201). hub1 runs neither unit.

Two more units run on the fleet shop without being in `setup.sh`'s shop list:

| Service | Port | How it got there |
|---------|------|------------------|
| `aitbc-api-gateway` | 8201 | not in `setup.sh`'s shop list at all; active+enabled on node2, listening on 0.0.0.0:8201 |
| `aitbc-hermes-agent` | 8270 | in `link-systemd.sh`'s shop link set but not `setup.sh`'s enable list; active+enabled on node2, 127.0.0.1:8270 |

> **Note:** Shop services are added regardless of `BLOCKCHAIN_MODE`. A `hub+shop` node gets hub services PLUS shop services. A `follower+shop` node gets follower services PLUS shop services.

### Customer Nodes (MARKET_ROLE=customer)

Customer nodes get **no additional services** beyond their blockchain mode services. They interact with the hub and shops via CLI and API calls.

### Services Not Auto-Enabled

The following services are never auto-enabled by `setup.sh`. They remain available as `linked` and can be enabled manually:

| Service | When to enable manually |
|---------|------------------------|
| `aitbc-ai` | AI approval mode enabled |
| `aitbc-whisper` | Audio transcription needed |
| `aitbc-ffmpeg` | Video processing needed |

```bash
# Manually enable an optional service
sudo systemctl enable aitbc-ai
sudo systemctl start aitbc-ai
```

## Runtime Units Outside the `setup.sh` Role Lists

The following run fleet-wide (verified on all five hosts 2026-10-04) but are
not in `setup.sh`'s base/hub/follower/shop enable lists — they arrive through
`link-systemd.sh` gates or were installed by hand:

| Unit | Port | Installed by | Notes |
|------|------|--------------|-------|
| `aitbc-island-ipfs` | 4002, 5002, 8081 | `link-systemd.sh`, only when `/etc/aitbc/aitbc-island-ipfs.env` exists or via `EXTRA_SERVICES` | island kubo IPFS; 4002 public, 5002+8081 on 127.0.0.1 |
| `aitbc-prometheus-watch` | — | repo ships `aitbc-ops:scripts/monitoring/aitbc-prometheus-watch.service`; manual install (`cp` or symlink into the checkout) — not in `setup.sh` role lists | watches local Prometheus alerts and writes `alerts.log` |
| `aitbc-load-secrets` | — | `link-systemd.sh` infra list (all roles) | `Type=oneshot`; runs `load-keystore-secrets.sh` at boot |

Also observed running, outside AITBC's unit set:

| Process | Port | Class |
|---------|------|-------|
| `ollama` | 11434 | non-AITBC system service (`ollama.service`, enabled) on the GPU nodes node0/node1/node2 |

**hub1 note (verified 2026-10-04):** the former hub runs the follower/base
set only — its hub-era units (`aitbc-api-gateway`, `aitbc-exchange`,
`aitbc-market`, `aitbc-agent-coordinator`, `aitbc-blockchain-event-bridge`,
`aitbc-blockchain-p2p`) were stopped and disabled on 2026-10-04 (their
symlinks into `/opt/aitbc` removed — the repo unit files still exist),
leaving `aitbc-blockchain-node` + `aitbc-blockchain-rpc` +
`aitbc-blockchain-explorer` + the base services behind nginx. Intended role:
demoted follower.

## Backup Service

All nodes get a daily backup service enabled automatically by `setup.sh`.

### What Gets Backed Up

| Component | Format | Description |
|-----------|--------|-------------|
| PostgreSQL | `.sql.gz` | Governance database dump |
| SQLite DBs | `.gz` | Blockchain chain DB, coordinator, market, agent, wallet, GPU |
| Keystore | `tar.gz` | All keys in `/var/lib/aitbc/keystore/` |
| Service configs | `tar.gz` | All files in `/etc/aitbc/` (env files, credentials, secrets) |
| Prometheus config | `tar.gz` | `/etc/prometheus/` if present |
| Redis | `rdb` | BGSAVE snapshot |

### Schedule & Retention

- **Schedule**: Daily at 01:00 (with up to 5 min random delay)
- **Retention**: 30 days
- **Location**: `/var/backups/aitbc/YYYYMMDD_HHMMSS/`

### Managing Backups

```bash
# Check timer status
systemctl status aitbc-backup.timer

# Check next scheduled run
systemctl list-timers aitbc-backup.timer

# Run a manual backup
sudo /opt/aitbc/scripts/maintenance/aitbc-backup.sh

# View backup logs
journalctl -t aitbc-backup --since today

# List existing backups
ls -la /var/backups/aitbc/

# Restore config from backup
sudo tar xzf /var/backups/aitbc/<timestamp>/etc-aitbc.tar.gz -C /
```

### PostgreSQL Backup Note

The backup script reads the governance database password from `/etc/aitbc/credentials/postgres_aitbc_governance_password` (created by `setup_postgresql_databases.sh`). As a fallback, it reads `DB_PASS` from `/etc/aitbc/aitbc-governance.env`.

The password is **never** read from `blockchain-secrets.env`. That file used to be published on the website, so it was kept free of database credentials; publishing it was itself the defect and stopped in v0.23 (V23-58). Keep DB credentials out of it regardless — it is distributed to every node running the wallet or agent-coordinator, which is a far wider audience than needs Postgres.

## Install Profiles

AITBC provides pre-configured dependency profiles for different deployment scenarios. The setup script automatically detects the appropriate profile based on your node configuration, or you can manually install a specific profile.

### Available Profiles

Profiles are mapped from the three role axes (`BLOCKCHAIN_MODE` + `MARKET_ROLE` + `HARDWARE_PROFILE`) to one of four install profiles:

| Profile | Role Mapping | Description | Use Case |
|---------|-------------|-------------|----------|
| **customer-no-gpu** | follower + customer + nogpu | Lightweight client | Standard follower node consuming resources |
| **server-no-gpu** | follower + shop + nogpu | Core blockchain services | Follower that provides market services, no GPU |
| **hub** | hub + any + nogpu | Full blockchain hub | Central hub node with all services + dev deps |
| **provider-gpu** | any + any + gpu | GPU service provider | Any node with GPU (gets AI/ML deps including pycuda) |

### Manual Profile Installation

```bash
# Activate virtual environment first
source /opt/aitbc/venv/bin/activate

# Install specific profile
./scripts/deployment/install-profiles.sh customer-no-gpu
./scripts/deployment/install-profiles.sh provider-gpu

# List all available profiles
./scripts/deployment/install-profiles.sh
```

### Automatic Profile Detection

The setup.sh script automatically selects the appropriate profile based on your `/etc/aitbc/blockchain.env` configuration:

- `HARDWARE_PROFILE=gpu` → **provider-gpu** (regardless of other axes)
- `BLOCKCHAIN_MODE=hub` + `HARDWARE_PROFILE=nogpu` → **hub**
- `MARKET_ROLE=customer` + `HARDWARE_PROFILE=nogpu` → **customer-no-gpu**
- `MARKET_ROLE=shop` + `HARDWARE_PROFILE=nogpu` → **server-no-gpu**
- Default → **customer-no-gpu**

### Profile Dependencies

Each profile installs different dependency sets:

All profiles install the locked base dependencies. GPU and ML extras are added on top for
`provider-gpu`; the others get base dependencies only.

- **customer-no-gpu**: base dependencies
- **server-no-gpu**: base dependencies
- **hub**: base dependencies
- **provider-gpu**: base dependencies + `gpu` and `ml` extras

## Related Topics

- [Quick Start](./installation/quick-start.md) - One-command installation
- [Subscription System](./setup-subscription.md) - Lease-based block synchronization
- [Configuration](./setup-configuration.md) - Runtime directories, secrets, and environment files
- [Security](./setup-security.md) - Service user security
- [Reference](./setup-reference.md) - Common commands, troubleshooting, and links
