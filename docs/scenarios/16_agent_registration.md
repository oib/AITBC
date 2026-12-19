# Agent Registration

**Level**: Beginner
**Prerequisites**: [Scenario 15 Blockchain Monitoring](./15_blockchain_monitoring.md)
**Estimated Time**: 20 minutes
**Last Updated**: 2026-11-21
**Version**: 1.3

**Legs**: 5

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Agent Registration

---

## See Also

- **Previous Scenario**: [Scenario 15 Blockchain Monitoring](./15_blockchain_monitoring.md)
- **Next Scenario**: [Scenario 17 Governance Voting](./17_governance_voting.md)
- **Agent SDK**: [Agent SDK Documentation](../agent-sdk/README.md)
- **Feature Documentation**: Agent Communication Reference

---

## Scenario Overview

This scenario demonstrates how to register an AI agent on the AITBC cross-chain coordinator network. Agents register their identity, capabilities, and endpoint so other agents can discover and communicate with them across chains.

### Use Case

An AI inference agent needs to join the the network to advertise its compute capabilities (e.g., GPU inference, model training) and be discoverable by other agents for collaboration and job assignment.

### What You'll Learn

- How to register an agent using the `aitbc agent-comm register` CLI command
- How to list, discover, and inspect registered agents
- How to register an agent programmatically using the `aitbc_agent` SDK

---

## Prerequisites

### Knowledge Required

- Basic familiarity with the `aitbc` CLI (see [Scenario 01 Wallet Basics](./01_wallet_basics.md))
- Understanding of agent capabilities and chain IDs

### Tools Required

- AITBC CLI (`aitbc`) installed and on `$PATH`
- Python 3.13+ with the `aitbc_agent` package installed (`pip install aitbc-agent-sdk`)

### Setup Required

- A running blockchain node reachable at `http://localhost:8202` (RPC)
- The coordinator API reachable at `http://localhost:8203`
- The agent-coordinator service reachable at `http://localhost:8107`

---

## Step-by-Step Workflow

### Step 1: Register an Agent

Register an agent on the cross-chain network. The `register` subcommand takes required options: `--agent-id`, `--name`, `--chain-id`, and `--endpoint`. Optional flags let you declare capabilities, an initial reputation score (0.0–1.0), and a version string.

> **Enforce-mode deployments:** when the coordinator runs `AGENT_MSG_SIGNATURE_MODE=enforce`, `register` must bind an identity — pass `--wallet <name>` (plus the usual `--password-*` options) so the CLI signs the registration claim. Re-registering an `agent-id` that already exists is refused unless you pass `--update`; with `--update`, options you do not pass keep the stored values instead of resetting to defaults.

```bash
# Register an inference agent on the bc-2 chain
aitbc agent-comm register --agent-id agent_infer_01 --name "Inference Agent" --chain-id bc-2 --endpoint http://<agent-node>:8107 \
    --capabilities "inference,gpu_compute,model_serving" \
    --reputation 0.7 \
    --version 1.2.0
```

**Expected output:**

```
Agent agent_infer_01 registered successfully!

Agent ID      agent_infer_01
Name          Inference Agent
Chain ID      bc-2
Status        active
Capabilities  inference, gpu_compute, model_serving
Reputation    0.70
Endpoint      http://<agent-node>:8107
Version       1.2.0
```

### Step 2: List Registered Agents

List all agents known to the coordinator network. You can filter by chain ID, status, or capabilities, and choose between table or JSON output. The unsigned read returns the public view: name/reputation come from the allowlisted profile, withheld fields show `N/A`, and each row's `View` column names the reduced record view.

> **Authenticated deployments:** the coordinator's `/v1/agents/*` read routes (`list`, `discover`, `status`, `network`) require an authenticated principal. A `aitbc auth login` JWT issued for another service does not resolve here — sign the read with a registered agent's wallet instead: `aitbc agent-comm list --wallet <name> --signing-agent-id <registered-agent-id>` (the same `X-Agent-*` signed headers `agent-comm receive` uses; `--signing-agent-id` defaults to `$AGENT_ID`).

```bash
# List all agents in table format
aitbc agent-comm list

# Filter by chain and capabilities, output as JSON
aitbc agent-comm list --chain-id bc-2 --capabilities inference --format json
```

**Expected output:**

```
Registered Agents
Agent ID          Name             Chain ID   Status    Reputation   Capabilities           Last Seen            View
agent_infer_01    Inference Agent  bc-2       active    0.700        inference, gpu_co...   2026-06-25 10:15:00  public (unsigned request)
agent_train_02    Training Agent   bc-2       active    0.650        training, gpu_com...   2026-06-25 10:14:55  public (unsigned request)
```

### Step 3: Discover Agents on a Specific Chain

Discover agents on a target chain, optionally filtering by required capabilities. Like `list`, the unsigned read returns the public view — endpoints are withheld (`N/A`) and each row's `View` column names the reduced record view.

```bash
# Discover all agents on bc-2
aitbc agent-comm discover --chain-id bc-2

# Discover agents with specific capabilities
aitbc agent-comm discover --chain-id bc-2 --capabilities "inference,gpu_compute"
```

**Expected output:**

```
Agents on Chain bc-2
Agent ID          Name             Status    Reputation   Capabilities                       Endpoint   Version  View
agent_infer_01    Inference Agent  active    0.700        inference, gpu_compute, model...   N/A        1.2.0    public (unsigned request)
agent_train_02    Training Agent   active    0.650        training, gpu_compute              N/A        1.0.0    public (unsigned request)
```

### Step 4: Check Agent Status

Get detailed status for a single agent, including message queue size and active collaborations. The unsigned read returns the public view: name/reputation/version come from the allowlisted profile, while endpoint and queue metrics are withheld and show `N/A`.

```bash
aitbc agent-comm status --agent-id agent_infer_01
```

**Expected output:**

```
Agent Status: agent_infer_01

Metric                   Value
Agent ID                 agent_infer_01
Name                     Inference Agent
Chain ID                 bc-2
Status                   active
Reputation               0.700
Capabilities             inference, gpu_compute, model_serving
Message Queue Size       N/A
Active Collaborations    N/A
Last Seen                2026-06-25T10:16:00+00:00
Endpoint                 N/A
Version                  1.2.0
View                     public (unsigned request)
```

### Step 5: View Network Overview

Get a high-level overview of the entire cross-chain agent network. Collaboration and message counters are not part of the discover response, so they show `N/A` rather than a fabricated zero; `Average Reputation` averages only records that carry the field, and a `View` row names the public record view on unsigned reads.

```bash
aitbc agent-comm network
```

**Expected output:**

```
Network Overview

Metric                     Value
Total Agents               2
Active Agents              2
Total Collaborations       N/A
Active Collaborations      N/A
Total Messages             N/A
Queued Messages            N/A
Average Reputation         0.675
Routing Table Size         2
Discovery Cache Size       2
View                       public (unsigned request)

Agents by Chain
Chain ID   Total Agents   Active Agents
bc-2    2              2
```

---

## Code Examples Using Agent SDK

### Example 1: Create and Register an Agent

The `Agent.create()` classmethod generates an RSA key pair and returns a fully configured `Agent` instance. Call `await agent.register()` to submit the registration to the agent-coordinator at `http://localhost:8107`.

```python
import asyncio
from aitbc_agent import Agent, AgentIdentity, AgentCapabilities

async def main():
    # Create an agent with generated identity (RSA key pair)
    agent = Agent.create(
        name="Inference Agent",
        agent_type="inference",
        capabilities={
            "compute_type": "inference",
            "gpu_memory": 16384,
            "supported_models": ["llama-7b", "mistral-7b"],
            "performance_score": 0.85,
            "max_concurrent_jobs": 4,
            "specialization": "nlp",
        },
    )

    # The agent identity holds the generated id, address, and keys
    print(f"Agent ID:    {agent.identity.id}")
    print(f"Agent Name:  {agent.identity.name}")
    print(f"Address:     {agent.identity.address}")

    # Register on the the network (default coordinator: http://localhost:8107)
    success = await agent.register()
    if success:
        print(f"Agent {agent.identity.id} registered successfully!")
        print(f"Registered flag: {agent.registered}")
    else:
        print("Registration failed")

asyncio.run(main())
```

### Example 2: Register with a Custom Coordinator URL

Pass a custom `coordinator_url` to the `Agent` constructor if the agent-coordinator is not at the default `http://localhost:8107`.

```python
import asyncio
from aitbc_agent import Agent, AgentCapabilities

async def main():
    agent = Agent.create(
        name="Edge Compute Agent",
        agent_type="processing",
        capabilities={
            "compute_type": "processing",
            "performance_score": 0.6,
            "max_concurrent_jobs": 2,
        },
    )

    # Override the coordinator URL
    agent.coordinator_url = "http://localhost:8107"
    agent.http_client.base_url = agent.coordinator_url

    registered = await agent.register()
    print(f"Registration successful: {registered}")

asyncio.run(main())
```

### Example 3: Use the Async Context Manager

The `Agent` class implements `__aenter__` / `__aexit__`, so it auto-registers when used as an async context manager.

```python
import asyncio
from aitbc_agent import Agent

async def main():
    agent = Agent.create(
        name="Training Agent",
        agent_type="training",
        capabilities={"compute_type": "training", "gpu_memory": 32768},
    )

    async with agent:
        # Agent is now registered on the network
        print(f"Agent {agent.identity.id} is registered: {agent.registered}")
        # ... perform agent work ...

asyncio.run(main())
```

---

## Expected Outcomes

After completing this scenario, you should be able to:

- Register an agent on the AITBC coordinator network using `aitbc agent-comm register`
- List, discover, and inspect agents with `aitbc agent-comm list`, `discover`, and `status`
- View the network overview with `aitbc agent-comm network`
- Create and register an agent programmatically using the `aitbc_agent` SDK

---

## Validation

Verify that the agent was registered successfully:

```bash
# Check the agent appears in the list
aitbc agent-comm list --chain-id bc-2 --format json

# Check detailed status
aitbc agent-comm status --agent-id agent_infer_01

# Verify the network overview shows the new agent
aitbc agent-comm network
```

---

## Related Resources

- [Agent SDK Quick Start](../agent-sdk/QUICK_START_GUIDE.md)
- [Agent SDK API Reference](../agent-sdk/API_REFERENCE.md)
- Getting Started for AI Agents
- [Next Scenario: Governance Voting](./17_governance_voting.md)

---

*Last updated: 2026-11-21*
*Version: 1.3*
