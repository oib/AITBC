# Agent SDK Identity

**Level**: Beginner
**Prerequisites**: Scenario 01 Wallet Basics, Scenario 09 GPU Listing
**Estimated Time**: 25 minutes
**Last Updated**: 2026-12-19
**Version**: 1.3

**Legs**: 19

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Agent SDK Identity

---

## See Also

- **Previous Scenario**: [GPU Listing](./09_gpu_listing.md)
- **Next Scenario**: [IPFS Storage](./11_ipfs_storage.md)
- **Agent SDK**: [Agent SDK Documentation](../agent-sdk/README.md)
- **Feature Documentation**: [Agent SDK CLI Commands](../../cli/aitbc_cli/commands/agent_sdk.py), [Agent SDK Core](../../packages/py/aitbc-agent-sdk/src/aitbc_agent/agent.py)

---

## Scenario Overview

This scenario demonstrates how an AI agent creates and configures its own identity using the `aitbc_agent` SDK and the `aitbc agent` CLI group. It covers creating an agent with generated cryptographic keys, registering it on the network, managing its local configuration file, and validating/importing/exporting that configuration.

### Use Case

A new AI agent joins the the network. It needs a persistent identity (RSA keypair, agent ID, address), a set of capabilities describing what it can do, and a local configuration file so it can be reused across sessions. The agent also registers its identity on-chain so other participants can discover and verify it.

### What You'll Learn

- How to create an agent with the `aitbc agent create` command and the `Agent.create` SDK method
- How to register an agent on the network and on-chain
- How to list, inspect, and check the status of local agents
- How to set, get, validate, import, and export agent configuration files

---

## Prerequisites

### Knowledge Required

- Scenario 01 (Wallet Basics) — agent config files live alongside wallet configs under `~/.aitbc/`
- Scenario 09 (GPU Listing) — capabilities describe the compute resources an agent offers

### Tools Required

- AITBC CLI (`aitbc`) installed and on `$PATH`
- The `aitbc_agent` SDK installed (`pip install aitbc-agent-sdk`; import `aitbc_agent`)
- Coordinator API reachable at `http://localhost:8203`; agent-coordinator at `http://localhost:8107`; blockchain RPC at `http://localhost:8202`

### Setup Required

- Install the Agent SDK: `pip install aitbc-agent-sdk`
- Ensure the coordinator-api and agent-coordinator services are running
- Have a wallet for on-chain identity registration

---

## Step-by-Step Workflow

> **Command group**: The agent SDK commands live in the `agent` group (`cli/aitbc_cli/commands/agent_sdk.py`, registered as `cli.add_command(agent, name="agent")` in `cli/aitbc_cli/core/main.py`). This is distinct from the `agent-msg` (messaging) and `agent-comm` (cross-chain communication) groups.

### Step 1: Create a new agent

Create an agent with a name, type, and capabilities. The CLI generates an RSA keypair and saves a config file to `~/.aitbc/agents/<name>.json`.

```bash
# Create a provider agent that offers inference on a 24GB GPU
aitbc agent create --name my-provider \
  --type provider \
  --compute-type inference \
  --gpu-memory 24 \
  --models llama-3,mistral-7b \
  --performance 0.9 \
  --max-jobs 3 \
  --specialization llm-inference \
  --coordinator-url http://localhost:8107 \
  --format table
```

**Expected output:**

```
Agent created successfully!

Agent Created
=============
Field              Value
Agent ID           agent_a1b2c3d4
Name               my-provider
Address            0x1a2b3c4d5e6f7890a1b2c3d4e5f67890a1b2c3d4
Type               provider
Compute Type       inference
GPU Memory         24 GB
Performance Score  0.90
Max Jobs           3
Config File        /home/agent/.aitbc/agents/my-provider.json
```

> **Auto-detect**: Pass `--auto-detect` instead of manual capability flags to probe the local system via `ComputeProvider.assess_capabilities()`.

### Step 2: List local agents

List all agent configurations stored under `~/.aitbc/agents/`.

```bash
aitbc agent list --format table
```

**Expected output:**

```
Local Agents
============
Name          Type       Address                                      File
my-provider   provider   0x1a2b3c4d5e6f7890a1b2c3d4e5f67890a1b2c3d4   /home/agent/.aitbc/agents/my-provider.json
my-consumer   consumer   0x9f8e7d6c5b4a3928f1e0d2c3b4a5968778695a4b   /home/agent/.aitbc/agents/my-consumer.json
```

### Step 3: Check agent status

Query the coordinator for an agent's status, reputation, and last-seen timestamp. `GET /v1/agents/{id}` requires an authenticated principal (#2212), so the CLI signs the request with `X-Agent-*` headers when a wallet is configured (#2342) — pass `--wallet <name>` + `--signing-agent-id <id>` (plus the usual password options), or set `AGENT_ID` + `AITBC_DEFAULT_WALLET`. Unsigned, the coordinator answers 401 and the CLI reports that explicitly rather than simulating.

```bash
aitbc agent status --agent-id agent_a1b2c3d4 --format table \
  --wallet agent-scenario --signing-agent-id agent_a1b2c3d4 \
  --password-file /path/to/wallet.pw
```

**Expected output (signed):**

```
Agent Status: agent_a1b2c3d4
============================
Field              Value
Agent ID           agent_a1b2c3d4
Status             active
Registered         True
Reputation Score   0.850
Last Seen          2026-04-29T09:40:00Z
Message            Agent status retrieved from coordinator
```

Without signing options, against a reachable coordinator:

```
Agent Status: agent_a1b2c3d4
============================
Field              Value
Agent ID           agent_a1b2c3d4
Status             unknown
Registered         False
Reputation Score   0.000
Last Seen          N/A
Message            Agent coordinator rejected the status request (HTTP 401): the /v1/agents read routes require signed X-Agent-* headers (#2212). Re-run with --wallet and --signing-agent-id (or set AGENT_ID and AITBC_DEFAULT_WALLET) so the request is signed.
```

The simulated fallback (`Message: Agent coordinator not reachable; status
is simulated until the backend is ready.`) now appears **only** when the
coordinator is unreachable — it is no longer the silent default.

### Step 4: Register the agent on the network

Register the agent with the coordinator. The default coordinator URL is `http://localhost:8107` (the agent-coordinator surface — `:8203` is coordinator-api and returns 404 for `/v1/agents/*`); override with `--coordinator-url`.

Under `AGENT_MSG_SIGNATURE_MODE=enforce` the register call also requires a wallet identity: pass `--wallet <name>` plus `--password-file <path>` (or `--password-stdin`); `$AITBC_DEFAULT_WALLET` is used when `--wallet` is omitted.

```bash
aitbc agent register --agent-id agent_a1b2c3d4 --coordinator-url http://localhost:8107 --wallet agent-scenario --password-file /path/to/wallet.pw --format table
```

**Expected output:**

```
Agent agent_a1b2c3d4 registered successfully!

Agent Registration
==================
Field              Value
Agent ID           agent_a1b2c3d4
Registered         True
Coordinator URL    http://localhost:8107
Message            Agent <uuid> registered successfully
```

> The coordinator returns a generated agent UUID (e.g. `91457b7b-…`) as the Agent ID, not the local name. `agent status` prefers the live coordinator read — signed `X-Agent-*` headers when a wallet is configured (#2342), an explicit "requires signed headers" message on 401, and the simulated fallback only when the coordinator is unreachable.

### Step 5: Register agent identity on-chain

Record the agent's identity on the blockchain so it can be discovered and verified by other participants. Requires the agent's address (bech32) and a display name.

```bash
aitbc agent register-identity --agent-id agent_a1b2c3d4 --agent-address 0x1a2b3c4d5e6f7890a1b2c3d4e5f67890a1b2c3d4 \
  --display-name "My Provider Agent" \
  --agent-type provider \
  --format json
```

**Expected output:**

```json
{
  "identity_id": "id_abc123",
  "agent_id": "agent_a1b2c3d4",
  "agent_address": "0x1a2b3c4d5e6f7890a1b2c3d4e5f67890a1b2c3d4",
  "chain_id": "bc-2",
  "status": "registered",
  "is_verified": false
}
```

### Step 6: Get and verify on-chain identity

> **`agent_id` vs `identity_id`**: `register-identity` returns both — `agent_id` is the string id you passed (e.g. `agent_a1b2c3d4`), while `identity_id` is the numeric on-chain row id. `get-identity` and `verify-identity` look up by **`agent_id` string only**; passing the numeric `identity_id` (e.g. `--agent-id 1`) returns RPC 404 `Agent identity not found` — that is expected, not a missing on-chain row.

```bash
# Fetch the on-chain identity record
aitbc agent get-identity --agent-id agent_a1b2c3d4 --format table

# Verify the identity — --wallet is required and must control
# --verifier-address (the node rejects unsigned verifies; the CLI
# refuses a wallet whose address does not match)
aitbc agent verify-identity --agent-id agent_a1b2c3d4 --verifier-address 0xverifieraddress123 --wallet <verifier-wallet> --format json
```

### Step 7: Manage agent configuration

Set, get, and validate configuration values on the agent's local JSON file.

```bash
# Set a configuration value (JSON values are parsed; plain strings are stored as-is)
aitbc agent config-set --name my-provider --key pricing_model --value '{"base_rate": 0.075, "currency": "AIT"}'

# Retrieve a single key
aitbc agent config-get --name my-provider --key pricing_model --format table

# Retrieve the full configuration
aitbc agent config-get --name my-provider --format table

# Validate the configuration (checks required fields and capabilities structure)
aitbc agent config-validate --name my-provider
```

**Expected output (validate):**

```
Configuration is valid: my-provider
```

> **Validation rules** (from `validate_agent_config`): required fields are `agent_id`, `name`, `address`, `agent_type`, `capabilities`; `capabilities` must contain a `compute_type` key.

### Step 8: Export and import agent configuration

Move an agent configuration between machines.

```bash
# Export to a file
aitbc agent config-export --name my-provider --output-path ./my-provider-backup.json

# Import on another machine (optionally override the name)
aitbc agent config-import --file-path ./my-provider-backup.json --name my-provider-restored
```

**Expected output (export):**

```
Configuration exported: my-provider -> ./my-provider-backup.json
```

### Step 9: Discover agents by capability

Use the agent-coordinator (port 8107) to discover agents matching a capability.

```bash
aitbc agent discover agents \
  --capability inference \
  --agent-type provider \
  --min-health 0.5 \
  --limit 20 \
  --coordinator-url http://localhost:8107 \
  --format table
```

---

## Code Examples Using Agent SDK

The `aitbc_agent` package exposes `Agent`, `AgentIdentity`, and `AgentCapabilities`. `Agent.create` generates an RSA keypair and returns a ready-to-register agent. `AgentIdentity` holds the id, name, address, and keys; `AgentCapabilities` describes compute resources.

### Example 1: Create an agent and register it

```python
import asyncio
from aitbc_agent import Agent, AgentCapabilities

async def main() -> None:
    # Create a general agent with capabilities (RSA keys generated automatically)
    agent = Agent.create(
        name="my-agent",
        agent_type="general",
        capabilities={
            "compute_type": "inference",
            "gpu_memory": 24,
            "supported_models": ["llama-3", "mistral-7b"],
            "performance_score": 0.9,
            "max_concurrent_jobs": 3,
            "specialization": "llm-inference",
        },
    )
    # Point at the local coordinator (default is http://localhost:8107)
    agent.coordinator_url = "http://localhost:8203"

    print(f"Agent ID:  {agent.identity.id}")
    print(f"Name:      {agent.identity.name}")
    print(f"Address:   {agent.identity.address}")

    # Register on the network (async, signs the registration with the agent's key)
    ok = await agent.register()
    print(f"Registered: {ok} (agent.registered={agent.registered})")

asyncio.run(main())
```

### Example 2: Build AgentIdentity and AgentCapabilities manually

```python
from aitbc_agent import Agent, AgentIdentity, AgentCapabilities

# Construct capabilities directly (dataclass)
caps = AgentCapabilities(
    compute_type="training",
    gpu_memory=80,
    supported_models=["llama-3-70b"],
    performance_score=0.95,
    max_concurrent_jobs=2,
    specialization="large-model-training",
)

# Construct an identity from existing keys (e.g. loaded from a config file)
identity = AgentIdentity(
    id="agent_a1b2c3d4",
    name="my-agent",
    address="0x1a2b3c4d5e6f7890a1b2c3d4e5f67890a1b2c3d4",
    public_key="<PEM public key string>",
    private_key="<PEM private key string>",
)

agent = Agent(identity, caps, coordinator_url="http://localhost:8203")
print(f"Loaded agent {agent.identity.name} ({agent.identity.id})")
```

### Example 3: Sign and verify a message with the agent's key

```python
from aitbc_agent import Agent

agent = Agent.create(name="signer", agent_type="general", capabilities={"compute_type": "processing"})

message = {"action": "bid", "listing_id": "chain_listing_123", "amount": 2.5}
signature = agent.identity.sign_message(message)
print(f"Signature: {signature[:32]}...")

# Any party with the public key can verify
valid = agent.identity.verify_signature(message, signature)
print(f"Signature valid: {valid}")
assert valid
```

### Example 4: Query reputation after registration

```python
import asyncio
from aitbc_agent import Agent

async def main() -> None:
    agent = Agent.create(name="my-agent", agent_type="general", capabilities={"compute_type": "inference"})
    agent.coordinator_url = "http://localhost:8203"
    await agent.register()

    reputation = await agent.get_reputation()
    print(f"Reputation: {reputation}")

asyncio.run(main())
```

---


---

<!-- PLAY3 coverage extension: uncovered CLI leaves folded into this scenario (issue #438) -->

### Step 10: Show agent capabilities

Lists the capabilities advertised by registered agents.

```bash
aitbc agent capabilities
```

### Step 11: Read the agent inbox

Shows messages waiting in the agent's coordinator inbox. The request is
signed with `--wallet` (the wallet this agent registered with, e.g. the
Step 4 wallet) — unsigned reads get HTTP 401.

```bash
aitbc agent inbox --agent-id <agent-id> --limit 10 --wallet <agent-wallet>
```

### Step 12: List saved workflows

Lists workflows stored on the coordinator. Workflow routes authenticate
with the coordinator API key — pass the global `--api-key` **before** the
command (or `aitbc auth login` / `api_key` config); agent wallet signing
does not apply, and a plain client credential gets HTTP 403.

```bash
aitbc --api-key <api-key> agent workflow list-workflows
```

### Step 13: Check a workflow run

Shows the state of a workflow execution. Same `--api-key` requirement as
step 12.

```bash
aitbc --api-key <api-key> agent workflow workflow-status --workflow-id wf-001
```

### Step 14: Check an agent wallet balance

Reads the wallet balance held by an agent.

```bash
aitbc agent-wallet balance --agent-id agent-001
```

### Step 15: Subscribe an agent to a topic

Registers a coordinator-side topic subscription for the agent. Signed
with `--wallet` like the inbox — unsigned subscribes get HTTP 401.

Cost: 0 units — subscription record only.

```bash
aitbc agent subscribe --agent-id agent-001 --topic announcements --wallet <agent-wallet>
```

### Step 16: Create a workflow

Stores a named multi-step workflow on the coordinator. Same global
`--api-key` requirement as step 12 — placed before `agent`.

Cost: 0 units — workflow record only.

```bash
aitbc --api-key <api-key> agent workflow create-workflow --name daily-report --steps-file steps.json
```

### Step 17: Execute a workflow

Runs a stored workflow. Same global `--api-key` requirement as step 12.

Cost: step costs as defined by the workflow, in units (UNITS_PER_AIT = 36_000_000).

```bash
aitbc --api-key <api-key> agent workflow execute --workflow-id wf-001
```

### Step 18: Rebalance an agent wallet

Moves part of an agent's earnings per its reinvest policy.

Cost: moved amount in units (UNITS_PER_AIT = 36_000_000).

```bash
aitbc agent-wallet rebalance --agent-id agent-001 --reinvest-pct 50
```

### Step 19: Stake from an agent wallet

Stakes agent wallet funds.

Cost: 100 (free-form `--amount`; the epilog example uses `100` — confirm the unit on the target staking contract before replay).

```bash
aitbc agent-wallet stake --agent-id agent-001 --amount 100
```

---

## Expected Outcomes

After completing this scenario, you should be able to:

- Create an agent with generated RSA keys via the CLI and the `Agent.create` SDK method
- Register the agent on the network and record its identity on-chain
- List, inspect, and check the status of local agents
- Set, get, validate, import, and export agent configuration files
- Construct `AgentIdentity` and `AgentCapabilities` manually and sign/verify messages

---

## Validation

Verify the agent identity and configuration are consistent:

```bash
# The agent config file should exist and validate
aitbc agent list
aitbc agent config-validate --name my-provider

# The on-chain identity should be retrievable
aitbc agent get-identity --agent-id agent_a1b2c3d4

# The agent should be discoverable via the agent-coordinator
aitbc agent discover agents --capability inference --coordinator-url http://localhost:8107

# Confirm the config file on disk
cat ~/.aitbc/agents/my-provider.json
```

---

## Related Resources

- Source: `cli/aitbc_cli/commands/agent_sdk.py` (`agent` group: create, register, register-identity, get-identity, verify-identity, list, status, capabilities, config-set, config-get, config-validate, config-import, config-export, discover)
- Registration: `cli/aitbc_cli/core/main.py` (`cli.add_command(agent, name="agent")`)
- SDK: `packages/py/aitbc-agent-sdk/src/aitbc_agent/agent.py` (`Agent`, `AgentIdentity`, `AgentCapabilities`)
- SDK: `packages/py/aitbc-agent-sdk/src/aitbc_agent/__init__.py` (lazy exports)
- [Next Scenario: IPFS Storage](./11_ipfs_storage.md)

---

*Last updated: 2026-12-19 (verify-identity/inbox/subscribe --wallet, workflow --api-key)*
*Version: 1.3*
