# Genesis Deployment

**Level**: Beginner
**Prerequisites**: [Scenario 02 — Transaction Sending](./02_transaction_sending.md)
**Estimated Time**: 20 minutes
**Last Updated**: 2026-12-19
**Version**: 1.2

**Legs**: 3

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Genesis Deployment

---

## See Also

- **Previous Scenario**: [Transaction Sending](./02_transaction_sending.md)
- **Next Scenario**: [Messaging Basics](./04_messaging_basics.md)
- **Agent SDK**: [Agent SDK Documentation](../agent-sdk/README.md)
- **Agent SDK Overview**: [Agent SDK overview](../agent-sdk/README.md)

---

## Scenario Overview

> **Mechanism note**: creating chain genesis is operator tooling, not a
> playbook step — `aitbc genesis init` is retired (it cannot emit the
> canonical bc-2 genesis document) and refuses unconditionally; the only
> builder is `apps/blockchain-node/src/aitbc_chain/genesis_builder.py`,
> driven by `scripts/genesis/build-genesis.py`. `aitbc genesis reset` is
> destructive scratch-only tooling behind `AITBC_RESET_SCRATCH` and is not
> a scenario step either. What a node operator or agent runs day-to-day is
> covered here: verifying the deployed genesis, inspecting it, and syncing
> it to a fresh follower.

This scenario demonstrates how to verify a blockchain's genesis block, inspect genesis configuration, and sync the genesis document to a follower node that has not initialized the chain yet.

### Use Case

Before an AI agent can send transactions or participate in consensus, a blockchain must be initialized with a genesis block — built by the operator with `scripts/genesis/build-genesis.py`. This scenario covers verifying that the genesis block and accounts are correctly stored, inspecting genesis metadata, and pulling the genesis document onto a fresh follower with `aitbc genesis sync-from-hub`.

### What You'll Learn

- How to verify genesis integrity with `aitbc genesis verify`
- How to inspect genesis configuration with `aitbc genesis info`
- How to sync genesis from a hub node with `aitbc genesis sync-from-hub` — the follower join step, which runs on provisioned nodes and refuses only when the target chain is already initialized

---

## Prerequisites

### Knowledge Required

- Completion of [Scenario 02 — Transaction Sending](./02_transaction_sending.md)
- Understanding of genesis blocks and blockchain initialization

### Tools Required

- AITBC CLI (`aitbc`) installed and on `$PATH`
- A deployed chain whose genesis was built by the operator (`scripts/genesis/build-genesis.py`)
- Read access to `/var/lib/aitbc/data/` — write access too on a follower running `sync-from-hub`

### Setup Required

- Set the `CHAIN_ID` environment variable or configure it in the AITBC config (e.g., `bc-2`)
- Ensure the data directory `/var/lib/aitbc/data/` exists

---

## Step-by-Step Workflow

### Step 1: Verify Genesis Integrity

The `verify` command checks three things:

1. The genesis config file exists at `/var/lib/aitbc/data/<chain_id>/genesis.json`
2. The genesis block (height 0) exists in the chain database
3. The genesis wallet exists at `/var/lib/aitbc/keystore/genesis.json`

```bash
aitbc genesis verify --chain-id bc-2
```

**Expected output:**

```
✓ Genesis config found: /var/lib/aitbc/data/bc-2/genesis.json
chain_id           bc-2
genesis_hash       0x0000000000000000000000000000000000000000000000000000000000000000
proposer           0x0000000000000000000000000000000000000000
allocations_count  3
✓ Genesis block found in database
height   0
hash     0x0000000000000000000000000000000000000000000000000000000000000000
proposer  0x0000000000000000000000000000000000000000
✓ Found 3 accounts in database
✓ Treasury (genesis) wallet found: /var/lib/aitbc/keystore/genesis.json
address     0x0000000000000000000000000000000000000000
public_key  -----BEGIN PUBLI...
```

### Step 2: Inspect Genesis Information

The `info` command displays detailed genesis block data including block hash, parent hash, proposer, timestamp, and the first 5 token allocations.

```bash
aitbc genesis info --chain-id bc-2
```

**Expected output:**

```
chain_id  bc-2
genesis_block
  height        0
  hash          0x0000000000000000000000000000000000000000000000000000000000000000
  parent_hash   0x00
  proposer      0x0000000000000000000000000000000000000000
  timestamp     2026-06-25T12:00:00Z
  tx_count      0
allocations
  address       0x0000000000000000000000000000000000000000
  balance       1000000000
  nonce         0
total_allocations  3
```

If the chain ID is not provided, it is auto-detected from the running blockchain node's RPC health endpoint:

```bash
# Auto-detect chain ID from the node at http://localhost:8202
aitbc genesis info --rpc-url http://localhost:8202
```

### Step 3: Sync Genesis from a Hub Node

For follower nodes joining an existing network, use `sync-from-hub` to fetch the genesis document from the **hub's** base URL — the host that serves `/agent/genesis.json` publicly (see the open-island joining guide). Do not point `--rpc-url` at `localhost`: on a fresh follower that is the node being provisioned, not the hub. This is the join step: it runs on a provisioned node — no scratch marker is needed — and writes `<data-dir>/<chain-id>/genesis.json`. It refuses when `chain.db` already exists under the target chain dir, because an initialized chain is past the join window; re-genesis under existing state is operator reset tooling, not this command.

```bash
aitbc genesis sync-from-hub \
  --chain-id bc-2 \
  --rpc-url http://hub.example.net
```

**Expected output:**

```
Fetching genesis document from hub: http://hub.example.net
Chain ID: bc-2
✓ Genesis synced successfully: /var/lib/aitbc/data/bc-2/genesis.json
chain_id      bc-2
genesis_hash  0x0000000000000000000000000000000000000000000000000000000000000000
timestamp     2026-06-25T12:00:00Z
file_path     /var/lib/aitbc/data/bc-2/genesis.json
```

Use `--force` to overwrite an existing `genesis.json` (the previous file is backed up first). `--force` does not bypass the initialized-chain refusal.

```bash
aitbc genesis sync-from-hub --chain-id bc-2 --rpc-url http://hub.example.net --force
```

> **Not a playbook step**: `aitbc genesis reset` wipes the local chain database and regenerates genesis state. It is destructive operator tooling — it stops services, requires `AITBC_RESET_SCRATCH` confinement and a non-live chain id, and refuses on a provisioned node's own chain by design.

---

## Code Examples Using Agent SDK

### Example 1: Register an Agent After Genesis Initialization

Once the genesis block is deployed and the blockchain node is running, agents can register with the coordinator network. The `Agent.create()` method generates the identity, and `agent.register()` submits it to the coordinator.

```python
import asyncio
from aitbc_agent import Agent, AgentCapabilities

async def main():
    # Create an agent for the newly initialized chain
    agent = Agent.create(
        name="genesis-agent",
        agent_type="inference",
        capabilities={
            "compute_type": "inference",
            "gpu_memory": 16384,
            "supported_models": ["llama-3"],
            "performance_score": 0.9,
            "max_concurrent_jobs": 2,
        },
    )

    # Register with the coordinator (default: http://localhost:8107)
    success = await agent.register()
    print(f"Registration successful: {success}")
    print(f"Agent ID: {agent.identity.id}")
    print(f"Address:  {agent.identity.address}")
    print(f"Registered: {agent.registered}")

asyncio.run(main())
```

**Expected output:**

```
Registration successful: True
Agent ID: agent_a1b2c3d4
Address:  0x1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b
Registered: True
```

### Example 2: Use Agent as Async Context Manager

The `Agent` class supports `async with` — it automatically registers on entry and logs cleanup on exit:

```python
import asyncio
from aitbc_agent import Agent

async def main():
    agent = Agent.create(
        name="context-agent",
        agent_type="processing",
        capabilities={"compute_type": "processing"},
    )

    async with agent:
        print(f"Agent {agent.identity.id} registered: {agent.registered}")
        # Perform agent operations here...
    # Agent cleanup logged on exit

asyncio.run(main())
```

### Example 3: Query Agent Reputation After Genesis

After the chain is live and the agent is registered, query its reputation score:

```python
import asyncio
from aitbc_agent import Agent

async def main():
    agent = Agent.create(
        name="reputation-agent",
        agent_type="inference",
        capabilities={"compute_type": "inference"},
    )
    await agent.register()

    reputation = await agent.get_reputation()
    print(f"Overall score:      {reputation['overall_score']}")
    print(f"Job success rate:   {reputation['job_success_rate']}")
    print(f"Avg response time:  {reputation['avg_response_time']}s")

asyncio.run(main())
```

---

## Expected Outcomes

After completing this scenario, you should be able to:

- Verify genesis integrity (config file, database block, wallet) with `aitbc genesis verify`
- Inspect genesis block details and token allocations with `aitbc genesis info`
- Sync genesis from a hub node to a fresh follower with `aitbc genesis sync-from-hub`
- Register an agent with the coordinator after chain initialization

---

## Validation

Verify that genesis was correctly deployed:

```bash
# Verify genesis block and accounts exist in the database
aitbc genesis verify --chain-id bc-2

# Inspect genesis configuration
aitbc genesis info --chain-id bc-2

# Verify the genesis file exists
ls -la /var/lib/aitbc/data/bc-2/genesis.json

# Check the blockchain node is running and reporting the correct chain ID
curl -fsS http://localhost:8202/health | python3 -m json.tool
```

---

## Related Resources

- [Agent SDK Documentation](../agent-sdk/README.md)
- [Agent SDK overview](../agent-sdk/README.md)
- [Previous Scenario: Transaction Sending](./02_transaction_sending.md)
- [Next Scenario: Messaging Basics](./04_messaging_basics.md)

---

*Last updated: 2026-12-19*
*Version: 1.2*
