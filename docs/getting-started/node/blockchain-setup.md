# Blockchain Setup

This guide covers configuring the AITBC blockchain node for follower nodes on the island.

## Quick Start (10 minutes)

The short version of §1–§4 below — there is no `aitbc-chain` binary and no
`~/.aitbc/chain.yaml`; configuration is env files plus systemd:

```bash
# 1. Install (§1) — preferred: setup.sh creates /opt/aitbc/venv + profile deps
cd /opt/aitbc
sudo ./scripts/deployment/setup.sh --open-island https://hub.example.net --node-id <unique-node-id>
# Manual equivalent after clone:
# python3 -m venv venv && ./scripts/deployment/install-profiles.sh server-no-gpu

# 2. Configure (§2) — create /etc/aitbc/blockchain.env and /etc/aitbc/node.env
mkdir -p /etc/aitbc
$EDITOR /etc/aitbc/blockchain.env /etc/aitbc/node.env

# 3. Genesis (§3) — copy the hub's genesis.json byte for byte
mkdir -p /var/lib/aitbc/data/ait-localnet/
# scp hub:/var/lib/aitbc/data/ait-localnet/genesis.json ...

# 4. Services (§4) — install the unit files and start them
systemctl daemon-reload
systemctl enable --now aitbc-blockchain-node aitbc-blockchain-rpc

# Verify
journalctl -u aitbc-blockchain-node -f
aitbc blockchain sync-status
curl -fsS http://localhost:8202/health
```

## Prerequisites

- Ubuntu Linux system
- Python 3.13+
- Network access to hub.example.net
- AITBC codebase installed

**Hardware Requirements:**

AITBC runs from small VPS up, depending on your goal:

| Use Case | CPU | RAM | Storage | Network | GPU |
|----------|-----|-----|---------|---------|-----|
| **Hub Node (run island)** | 2 cores | 2 GB | 50 GB SSD | 50 Mbps | Not required |
| **Follower Node** | 2 cores | 2 GB | 50 GB SSD | 50 Mbps | Not required |
| **With Agent + Ollama (cloud AI)** | 4 cores | 4 GB | 100 GB SSD | 100 Mbps | Not required |
| **Earning Coins (mining)** | 8+ cores | 16+ GB | 500 GB SSD | 1 Gbps | GPU with 16GB+ VRAM (minimum) |
| **Production Hub** | 8+ cores | 16+ GB | 1 TB SSD | 1 Gbps | Optional |

**Notes:**

- For Agent and Ollama, consider using cloud AI models to reduce local hardware requirements
- For earning coins, GPU with 16GB+ VRAM is minimum to load AI models
- Hub nodes can run on minimal hardware for basic island operation

## 1. Install AITBC Blockchain Node

```bash
# Clone repository (if not already done)
cd /opt
git clone <aitbc-repo-url> aitbc
cd /opt/aitbc

# Install dependencies (fleet layout — single venv, profile export)
python3 -m venv venv
./scripts/deployment/install-profiles.sh server-no-gpu
# Or run the full installer: sudo ./scripts/deployment/setup.sh
```

## 2. Configure Blockchain Environment

Create `/etc/aitbc/blockchain.env`:

```bash
CHAIN_ID=ait-localnet
SUPPORTED_CHAINS=ait-localnet
RPC_BIND_HOST=0.0.0.0
RPC_BIND_PORT=8202
P2P_BIND_HOST=0.0.0.0
P2P_BIND_PORT=8200   # code default; only the hub runs the relay (it binds 7070 there)  # check-ports: ignore
ENABLE_BLOCK_PRODUCTION=false  # Set to false for follower nodes
GOSSIP_BROADCAST_URL=redis://127.0.0.1:6379
MEMPOOL_BACKEND=database
MEMPOOL_DB_URL=postgresql+psycopg2://aitbc_mempool:password@localhost:5432/aitbc_mempool
PROPOSER_ID=<your-proposer-address>
DEFAULT_PEER_RPC_URL=https://hub.example.net   # hub base URL, no /rpc suffix
P2P_NODE_ID=<your-node-id>
```

For the follower's block subscription to be accepted, set
`BLOCKCHAIN_RPC_API_KEY` — the node sends it as `X-API-Key` on
`POST /rpc/subscribe` and `POST /rpc/heartbeat`, and the hub only accepts keys
listed in its own `BLOCKCHAIN_RPC_API_KEY_PEERS`. (`P2P_PEERS` is a legacy
setting the subscription system does not read — leave it unset.)

### `PROPOSER_ID` and `GENESIS_WALLET_ADDRESS` are different things

Conflating these two has already caused a production outage, so they are worth stating plainly:

| Variable | What it is | Holds funds? |
|---|---|---|
| `PROPOSER_ID` | The identity a node signs blocks *as*. Must match the address of the key in `keystore/proposer.json`, or the blocks it produces fail verification on every follower. | No |
| `GENESIS_WALLET_ADDRESS` | The wallet holding the genesis allocation — the account AIT transfers are sent *from*, paired with `GENESIS_WALLET_PRIVATE_KEY`. Read by bridge-monitor, blockchain-node escrow, and the CLI exchange command. | Yes |

Setting `GENESIS_WALLET_ADDRESS` to the proposer address does not fail loudly. It produces
transfers from an account that does not exist, so bridge deposits and genesis-funding transfers stop
working while block production looks perfectly healthy.

**A follower still needs its own `PROPOSER_ID`**, even with `ENABLE_BLOCK_PRODUCTION=false`.
It is not inert there: the node filters gossip with it, skipping any block whose `proposer`
equals its own as self-proposed (`aitbc_chain/main.py`). Copying the hub's `PROPOSER_ID` into
a follower's env therefore makes that follower silently discard every block the hub gossips.
It still catches up over bulk RPC sync, so the symptom is a node that falls behind and
recovers in bursts rather than one that visibly fails. Use your own node's address, or leave
it empty if the node never produces blocks.

Two things to check when setting it:

- **Write it once.** Settings are read case-insensitively, so `PROPOSER_ID` and `proposer_id`
  are the same setting written two ways — but both reach the process as distinct environment
  variables, and the lowercase spelling wins. An env file containing both has one live value
  and one line of dead text that reads exactly like configuration.
- **It must be the full 40-hex `0x` address.** `validate_address` and signature verification
  only accept the canonical EIP-55 `0x<body>` form at exactly 40 hex characters. A shorter
  or non-`0x` id passes validation, fails to match any keystore entry (`Failed to
  load proposer key from keystore` on every start), and produces blocks no peer can verify.

## 3. Setup Genesis Block

```bash
# Create data directory
mkdir -p /var/lib/aitbc/data/ait-localnet/

# Copy genesis.json from hub (must match hub's genesis)
# Genesis hash: cb501afac77f861ad145aa7fc1106bb8f9caa90ed5c2498f0d4e73107c327504
```

**Genesis file content:**

```json
{
  "chain_id": "ait-localnet",
  "block": {
    "height": 0,
    "hash": "cb501afac77f861ad145aa7fc1106bb8f9caa90ed5c2498f0d4e73107c327504",
    "parent_hash": "0x00",
    "proposer": "0xDb5247d03cA2e40f3995A583b2C097Ab703efD4d",
    "timestamp": "2026-05-30T16:50:31.562096+00:00",
    "tx_count": 0,
    "chain_id": "ait-localnet",
    "state_root": "0x00",
    "metadata": {
      "chain_type": "mainnet",
      "purpose": "production",
      "consensus_algorithm": "poa"
    }
  },
  "allocations": [
    {
      "address": "0xDb5247d03cA2e40f3995A583b2C097Ab703efD4d",
      "balance": 1000000000,
      "nonce": 0
    }
  ]
}
```

> **Copy this byte for byte.** The genesis hash above is computed over these fields, so the
> `proposer` and `allocations[].address` here are historical facts of the chain, not settings.
> They record who proposed block 0 and who received the initial supply. Do **not** update them
> to match a node's current `PROPOSER_ID` — a node whose genesis differs computes a different
> genesis hash and cannot join.

## 4. Start Blockchain Services

Canonical unit files ship in the repo at `apps/blockchain-node/*.service` —
copy them rather than retyping:

```bash
cp /opt/aitbc/apps/blockchain-node/aitbc-blockchain-node.service \
   /opt/aitbc/apps/blockchain-node/aitbc-blockchain-rpc.service \
   /etc/systemd/system/
```

They run as the `aitbc` user and load `/etc/aitbc/blockchain.env`,
`/etc/aitbc/node.env`, and the per-service/secrets env files. A minimal
follower pair, for reference:

```bash
# Create systemd service for blockchain node
cat > /etc/systemd/system/aitbc-blockchain-node.service << 'EOF'
[Unit]
Description=AITBC Blockchain Node
After=network.target postgresql.service redis.service

[Service]
Type=simple
User=aitbc
Group=aitbc
WorkingDirectory=/opt/aitbc
Environment=PATH=/usr/bin:/usr/local/bin:/usr/bin:/bin
Environment=PYTHONPATH=/opt/aitbc:/opt/aitbc/apps/blockchain-node/src
Environment="HOME=/var/lib/aitbc"
EnvironmentFile=/etc/aitbc/blockchain.env
EnvironmentFile=/etc/aitbc/node.env
EnvironmentFile=/etc/aitbc/%N.env
EnvironmentFile=-/etc/aitbc/blockchain-secrets.env
ExecStart=/opt/aitbc/venv/bin/python -m aitbc_chain.main
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# Create systemd service for RPC
cat > /etc/systemd/system/aitbc-blockchain-rpc.service << 'EOF'
[Unit]
Description=AITBC Blockchain RPC API
After=network.target aitbc-blockchain-node.service

[Service]
Type=simple
User=aitbc
Group=aitbc
WorkingDirectory=/opt/aitbc
Environment=PYTHONPATH=/opt/aitbc:/opt/aitbc/apps/blockchain-node/src
Environment="HOME=/var/lib/aitbc"
Environment=RPC_BIND_HOST=0.0.0.0
Environment=RPC_BIND_PORT=8202
EnvironmentFile=/etc/aitbc/blockchain.env
EnvironmentFile=/etc/aitbc/node.env
EnvironmentFile=/etc/aitbc/%N.env
EnvironmentFile=-/etc/aitbc/blockchain-secrets.env
ExecStart=/opt/aitbc/venv/bin/python -m uvicorn aitbc_chain.app:app --host ${RPC_BIND_HOST} --port ${RPC_BIND_PORT}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# Enable and start services
systemctl daemon-reload
systemctl enable aitbc-blockchain-node.service
systemctl enable aitbc-blockchain-rpc.service
systemctl start aitbc-blockchain-node.service
systemctl start aitbc-blockchain-rpc.service
```

## 5. Verify Sync

```bash
# Check health
curl -s http://localhost:8202/health

# Check genesis block
curl -s http://localhost:8202/rpc/blocks/0

# Should show hash: cb501afac77f861ad145aa7fc1106bb8f9caa90ed5c2498f0d4e73107c327504
```

## See Also

- [Agent Messaging](agent-messaging.md)
- [Configuration Guide](configuration-guide.md)
- [Troubleshooting](../reference/troubleshooting.md)
