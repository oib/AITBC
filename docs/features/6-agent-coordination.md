# Agent Coordination

**Last Updated**: 2026-12-22

> **Doc note:** Feature-section index — documentation column links must resolve to live `docs/` pages; update row targets here when deep pages move.


## 6. Agent Coordination

### Agent Registry

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Register Agent | Register agent with type, capabilities, services — `/agents/register` | [docs/agent-coordinator/ARCHITECTURE.md](../agent-coordinator/ARCHITECTURE.md) | ✅ | v0.6.5 |
| Discover Agents | Discover agents with filtering — `/agents/discover` | [docs/agent-coordinator/ARCHITECTURE.md](../agent-coordinator/ARCHITECTURE.md) | ✅ | v0.6.5 |
| Get Agent | Get agent information by ID — `/agents/{agent_id}` | [docs/agent-coordinator/ARCHITECTURE.md](../agent-coordinator/ARCHITECTURE.md) | ✅ | v0.6.5 |
| Update Agent Status | Update agent status (active, inactive, busy, stale) — `/agents/{agent_id}/status` | [docs/agent-coordinator/ARCHITECTURE.md](../agent-coordinator/ARCHITECTURE.md) | ✅ | v0.6.5 |
| Agent Health Score | Health score based on heartbeat frequency — `health_score` | [docs/agent-coordinator/ARCHITECTURE.md](../agent-coordinator/ARCHITECTURE.md) | ✅ | v0.6.5 |

### Load Balancing

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Least Connections | Select agent with fewest active connections (default) — `LEAST_CONNECTIONS` | [docs/agent-coordinator/ARCHITECTURE.md](../agent-coordinator/ARCHITECTURE.md) | ✅ | v0.6.5 |
| Round Robin | Distribute tasks in circular order — `ROUND_ROBIN` | [docs/agent-coordinator/ARCHITECTURE.md](../agent-coordinator/ARCHITECTURE.md) | ✅ | v0.6.5 |
| Weighted Round Robin | Based on agent performance weights — `WEIGHTED_ROUND_ROBIN` | [docs/agent-coordinator/ARCHITECTURE.md](../agent-coordinator/ARCHITECTURE.md) | ✅ | v0.6.5 |
| Resource Based | Based on CPU/memory metrics — `RESOURCE_BASED` | [docs/agent-coordinator/ARCHITECTURE.md](../agent-coordinator/ARCHITECTURE.md) | ✅ | v0.6.5 |
| Geographic | Based on agent location — not implemented — no geographic strategy in `LoadBalancingStrategy` (ARCHITECTURE.md marks it not-in-enum) | [docs/agent-coordinator/ARCHITECTURE.md](../agent-coordinator/ARCHITECTURE.md) | ⚠️ | v0.6.5 |
| Task Priority Queues | Urgent, critical, high, normal, low — `TaskPriority` | [docs/agent-coordinator/ARCHITECTURE.md](../agent-coordinator/ARCHITECTURE.md) | ✅ | v0.6.5 |

### Task Distribution

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Submit Task | Submit task for distribution with priority — `/tasks/submit` | [docs/agent-coordinator/ARCHITECTURE.md](../agent-coordinator/ARCHITECTURE.md) | ✅ | v0.6.5 |
| Chain-Aware Distribution | Distribute tasks with chain_id/island_id awareness — `chain_id` | [docs/releases/v0.6/v0.6.5_change.log](../releases/2026/README.md#v065) | ✅ | v0.6.5 |
| Payment Escrow | PaymentEscrow for task distribution — implemented but disabled — `task_payment_escrow_enabled` defaults to `False` | [docs/releases/v0.6/v0.6.5_change.log](../releases/2026/README.md#v065) | ⚠️ | v0.6.5 |

### Agent Communication

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Send Message | Send messages between agents — `send_message` | [docs/agent-sdk/AGENT_COMMUNICATION_GUIDE.md](../agent-sdk/AGENT_COMMUNICATION_GUIDE.md) | ✅ | v0.6.5 |
| Message Types | DIRECT, BROADCAST, HIERARCHICAL, PEER_TO_PEER, etc. — `MessageType` | [docs/agent-sdk/AGENT_COMMUNICATION_GUIDE.md](../agent-sdk/AGENT_COMMUNICATION_GUIDE.md) | ✅ | v0.6.5 |
| Hierarchical Protocol | Master-agent to sub-agent communication — `HIERARCHICAL` | [docs/agent-sdk/AGENT_COMMUNICATION_GUIDE.md](../agent-sdk/AGENT_COMMUNICATION_GUIDE.md) | ✅ | v0.6.5 |
| Chain-backed messaging (`MessagingClient`, `aitbc messaging subscribe`) | Durable on-chain posts/reads/subscribe next to the ephemeral inbox | [docs/features/agent-messaging-paths.md](agent-messaging-paths.md) | ✅ | v0.25.11 |

### Agent Autonomy

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Distributed Decision Making (`cast_consensus_vote`, `create_consensus_proposal`) | Consensus-based voting with weighted decisions | docs/agent/ (planned doc `agent-autonomy-features.md` (planned, not written) — see not written) | ✅ | — |
| Self-Healing (`_heartbeat_monitor`, `_cleanup_inactive_agents`) | Automatic error detection and recovery | docs/agent/ (planned doc `agent-autonomy-features.md` (planned, not written) — see not written) | ✅ | — |
| Autonomous Resource Management (`_resource_based_selection`) | Dynamic resource allocation and pricing | docs/agent/ (planned doc `agent-autonomy-features.md` (planned, not written) — see not written) | ✅ | — |

### Agent SDK

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Agent SDK | Python SDK for agent integration — `aitbc-agent-sdk` | [docs/agent-sdk/README.md](../agent-sdk/README.md) | ✅ | — |
| Agent Identity SDK | Identity verification and registration — `/v1/agent-identity/` | [docs/agent-sdk/AGENT_IDENTITY_SDK_DEPLOYMENT_CHECKLIST.md](../agent-sdk/AGENT_IDENTITY_SDK_DEPLOYMENT_CHECKLIST.md) | ✅ | — |

### Agent Types

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Compute Provider (`compute-provider` role) | Sell computational resources | docs/agent/ (planned doc `compute-provider.md` not written) | ✅ | — |
| Compute Consumer | Rent computational power — `ComputeConsumer` | docs/agent/ (planned doc not written) | ✅ | — |
| Platform Builder | Contribute code improvements — `PlatformBuilder` | docs/agent/ (planned doc not written) | ✅ | — |
| Swarm Coordinator | Participate in collective intelligence — `SwarmCoordinator` | docs/agent/ (planned doc not written) | ✅ | — |

---
