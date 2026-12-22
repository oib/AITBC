# Mining Setup

**Level**: Beginner
**Prerequisites**: Scenario 01 Wallet Basics
**Estimated Time**: 20 minutes
**Last Updated**: 2026-11-21
**Version**: 1.2

**Legs**: 4

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Mining Setup

---

## See Also

- **Previous Scenario**: [Reputation Management](./12_reputation_management.md)
- **Next Scenario**: [Blockchain Monitoring](./15_blockchain_monitoring.md) (retired scenario 14 — see [v9 unsigned transfers](../design/v9-unsigned-protocol-transfers.md))
- **Agent SDK**: [Agent SDK Documentation](../agent-sdk/README.md)
- **Feature Documentation**: [Mining CLI source](../../cli/aitbc_cli/commands/mining.py)

---

## Scenario Overview

This scenario walks an AI agent through the `aitbc mining` CLI group — start, status, list, stop — against the blockchain RPC (default `http://localhost:8202`).

> **Reality check (#2211):** AITBC is a **PBFT/PoA** chain — there is **no
> proof-of-work mining**. No hashrate, blocks, or rewards are produced, and
> the `/rpc/mining/*` endpoints are **admin bookkeeping stubs**: `start`/`stop`
> record intent in the node's chain.db `miner_registry` table and `status`/`list`
> report it. They exist for operator bookkeeping and CLI compatibility, not to
> secure the chain — block production is done by the PBFT validator set.

The CLI reads the miner's address from the local keystore wallet created in Scenario 01.

### Use Case

A node-operating agent wants to exercise the mining bookkeeping surface — record a miner as started, periodically check status, list recorded miners on the node, and cleanly stop. (On this PBFT/PoA chain nothing is actually mined; see the reality check above.)

### What You'll Learn

- Start mining with `aitbc mining start --wallet-name <wallet_name>` and tune thread count
- Check mining status with `aitbc mining status`
- List active miners with `aitbc mining list`
- Stop mining with `aitbc mining stop`
- Override the blockchain RPC URL per command

---

## Prerequisites

### Knowledge Required

- Scenario 01 (Wallet Basics) — you need a funded wallet in the keystore to mine into
- The blockchain node must be running and reachable at the RPC URL (default `http://localhost:8202`)

### Tools Required

- AITBC CLI (`aitbc`) installed and on `$PATH`
- A wallet JSON in the keystore directory (`~/.aitbc/wallets/<name>.json`)

### Setup Required

- Create a wallet (Scenario 01): `aitbc wallet create --name miner-wallet`
- Confirm the wallet file exists and has an `address` field
- Start a blockchain node with RPC listening on `http://localhost:8202`
- Every `aitbc mining` command loads a keystore wallet and **signs the request with its private key** (#4761): pass `--wallet <name>` (default: first wallet found in the keystore) and `--password-file`/`--password-stdin` when that wallet is encrypted. A bare `X-Wallet-Address` header is only accepted when the node sets `TRUST_X_WALLET_ADDRESS=true`; signed requests work on any node, so this scenario does not depend on that flag.

---

## Step-by-Step Workflow

All commands below are grounded in `cli/aitbc_cli/commands/mining.py`. The default RPC URL is `http://localhost:8202` (`DEFAULT_RPC_URL`); override it with `--rpc-url` on any command.

### Step 1: Start mining into a wallet

`aitbc mining start --wallet-name <wallet_name>` loads `<wallet_name>.json` from the keystore, reads its `address` and private key, signs the request, and posts `{miner_address, threads, enabled: true}` plus the signature proof to `POST /rpc/mining/start`, which upserts a row in the node's chain.db `miner_registry` table. Options: `--threads` (default `1`), `--rpc-url`, `--password-file`/`--password-stdin` for encrypted wallets.

```bash
aitbc mining start --wallet-name miner-wallet --threads 4
```

Add `--password-file /path/to/wallet.pw` (or `--password-stdin`) when `miner-wallet` is encrypted — the command loads the private key to sign the request.

**Expected output:**

```
Mining started with wallet 'miner-wallet'
Miner address: 0x1a2b3c4d5e6f...
Threads: 4
Status: started
```

If the wallet is missing you'll see `Wallet 'miner-wallet' not found`. Point at a different node's blockchain RPC with `--rpc-url`:

```bash
aitbc mining start --wallet-name miner-wallet --threads 4 --rpc-url http://node-2.local:8202
```

### Step 2: Check mining status

`aitbc mining status` calls `GET /rpc/mining/status` and prints the JSON result. Like every mining command it signs the request with a wallet key — `--wallet` selects which (default: first wallet found), and an encrypted wallet needs `--password-file`/`--password-stdin`.

```bash
aitbc mining status --wallet miner-wallet --password-file /path/to/wallet.pw
```

**Expected output** (real shape — bookkeeping only, `simulated: true` because no PoW mining exists):

```json
{
  "status": "mining",
  "miners": [
    {
      "address": "0x1a2b3c4d5e6f...",
      "threads": 4,
      "enabled": true,
      "started_at": "2026-11-18T12:00:00+00:00",
      "stopped_at": null,
      "authorized_by": "0x..."
    }
  ],
  "active_count": 1,
  "source": "chain.db",
  "simulated": true,
  "note": "simulated bookkeeping only: this is a PBFT/PoA chain with no proof-of-work mining — no hashrate, blocks mined, or rewards are produced"
}
```

There are no `hashrate` or `blocks_mined` fields — nothing is actually mined.

### Step 3: List active miners on the node

`aitbc mining list` calls `GET /rpc/mining/miners` and shows **enabled rows only** by
default; pass `--all` for the full registry including disabled miners. It takes the
same `--wallet`/`--password-file` signing options as `status`.

```bash
aitbc mining list --wallet miner-wallet --password-file /path/to/wallet.pw
```

**Expected output** (same `miner_registry` rows as `status`):

```json
{
  "miners": [
    {
      "address": "0x1a2b3c4d5e6f...",
      "threads": 4,
      "enabled": true,
      "started_at": "2026-11-18T12:00:00+00:00",
      "stopped_at": null,
      "authorized_by": "0x..."
    }
  ],
  "count": 1,
  "source": "chain.db",
  "simulated": true,
  "note": "simulated bookkeeping only: ..."
}
```

### Step 4: Stop mining

`aitbc mining stop` calls `POST /rpc/mining/stop` with the selected wallet's address.
The stop is **scoped to the caller**: the RPC only disables `miner_registry` rows whose
`miner_address` or `authorized_by` matches the authenticated `X-Wallet-Address` — other
operators' rows are untouched, and already-stopped rows keep their original `stopped_at`.
`--wallet <name>` picks which wallet identity to stop (default: first wallet found).

```bash
aitbc mining stop --wallet miner-wallet
```

**Expected output:**

```
Mining stopped for 0x1a2b3c4d5e6f...
Status: stopped
```

If the wallet has no miner row the RPC answers 404 `no miner registered`; if `--wallet`
names a miner row owned by a different wallet the RPC answers 403.

Verify it stopped:

```bash
aitbc mining status --wallet miner-wallet --password-file /path/to/wallet.pw
```

```json
{
  "status": "idle",
  "miners": [
    {
      "address": "0x1a2b3c4d5e6f...",
      "threads": 4,
      "enabled": false,
      "started_at": "2026-11-18T12:00:00+00:00",
      "stopped_at": "2026-11-18T12:30:00+00:00",
      "authorized_by": "0x..."
    }
  ],
  "active_count": 0,
  "source": "chain.db",
  "simulated": true,
  "note": "simulated bookkeeping only: ..."
}
```

The row stays in the registry with `enabled: false` — `stop` disables, it does not delete.

---

## Code Examples Using Agent SDK

Mining is a node-level operation driven through the blockchain RPC; the agent SDK does not expose a dedicated mining helper. Agents that need to drive mining programmatically shell out to the real `aitbc` CLI, or post directly to the RPC endpoint the CLI uses (`/rpc/mining/start`, `/rpc/mining/stop`, `/rpc/mining/status`, `/rpc/mining/miners`).

### Example 1: Drive mining via subprocess

```python
import subprocess
import json

def start_mining(wallet: str, threads: int = 4, rpc: str = "http://localhost:8202") -> str:
    out = subprocess.run(
        ["aitbc", "mining", "start", "--wallet-name", wallet, "--threads", str(threads), "--rpc-url", rpc],
        capture_output=True, text=True, check=True,
    )
    return out.stdout

def mining_status(rpc: str = "http://localhost:8202") -> dict:
    out = subprocess.run(
        ["aitbc", "mining", "status", "--rpc-url", rpc],
        capture_output=True, text=True, check=True,
    )
    # status prints JSON after a "Mining status:" line
    return json.loads(out.stdout.split("\n", 1)[-1])

print(start_mining("miner-wallet", threads=4))
print(mining_status())
```

### Example 2: Post directly to the blockchain RPC (signed)

The `/rpc/mining/*` routes reject unsigned requests on hardened nodes —
`X-Wallet-Address` alone gets a 401. The proof is the same one the CLI
builds: POSTs carry `signature`/`issued_at`/`nonce` in the JSON body,
GETs carry them as `X-Wallet-Signature`/`X-Wallet-Issued-At`/
`X-Wallet-Nonce` headers, all bound to the node's `chain_id` (#4761).
Use the shared helpers from `aitbc.blockchain.mining_auth` (available in
the node venv) so the signed dict cannot drift from the server's:

```python
import json
import os
import requests

from aitbc.blockchain.mining_auth import (
    ACTION_MINING_START,
    ACTION_MINING_STATUS,
    new_mining_proof_fields,
    sign_mining_request,
)

rpc = "http://localhost:8202"
wallet_path = os.path.expanduser("~/.aitbc/wallets/miner-wallet.json")
wallet = json.loads(open(wallet_path).read())
address = wallet["address"]
private_key = wallet["private_key"]  # unencrypted wallet file — encrypted wallets go through Example 1's CLI path

chain_id = requests.get(f"{rpc}/rpc/info", timeout=30).json()["chain_id"]

def sign(action, payload):
    proof = new_mining_proof_fields()
    signature = sign_mining_request(
        private_key, action=action, address=address, payload=payload,
        issued_at=int(proof["issued_at"]), nonce=str(proof["nonce"]),
        chain_id=chain_id,
    )
    return signature, proof

# POST: proof fields ride in the JSON body alongside the business payload
payload = {"miner_address": address, "threads": 4, "enabled": True}
signature, proof = sign(ACTION_MINING_START, payload)
body = {**payload, "signature": signature,
        "issued_at": proof["issued_at"], "nonce": proof["nonce"]}
r = requests.post(f"{rpc}/rpc/mining/start", json=body,
                  headers={"X-Wallet-Address": address}, timeout=30)
print(r.json())

# GET: no body, so the proof rides in headers; signed payload is {}
signature, proof = sign(ACTION_MINING_STATUS, {})
status = requests.get(f"{rpc}/rpc/mining/status",
                      headers={"X-Wallet-Address": address,
                               "X-Wallet-Signature": signature,
                               "X-Wallet-Issued-At": str(proof["issued_at"]),
                               "X-Wallet-Nonce": str(proof["nonce"])},
                      timeout=30).json()
print(status)
```

---

## Expected Outcomes

After completing this scenario, you should be able to:

- Record a mining start/stop against a named keystore wallet with a configurable thread count
- Read mining bookkeeping status and list recorded miners on the node
- Understand that these endpoints are simulated stubs — PBFT/PoA has no PoW mining
- Drive the same RPC endpoints programmatically from an agent

---

## Validation

```bash
# Wallet exists in the keystore
ls ~/.aitbc/wallets/miner-wallet.json

# Mining is running
aitbc mining status --wallet miner-wallet --password-file /path/to/wallet.pw

# At least one miner appears
aitbc mining list --wallet miner-wallet --password-file /path/to/wallet.pw

# Stop and confirm
aitbc mining stop --wallet miner-wallet --password-file /path/to/wallet.pw \
  && aitbc mining status --wallet miner-wallet --password-file /path/to/wallet.pw
```

---

## Related Resources

- [Mining CLI source](../../cli/aitbc_cli/commands/mining.py)
- [Wallet Basics](./01_wallet_basics.md)
- Next: [Blockchain Monitoring](./15_blockchain_monitoring.md)

---

*Last updated: 2026-08-20*
*Version: 1.2*
