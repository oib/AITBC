# Agent Coordinator documentation

Canonical docs home for the **agent-coordinator** service
(`apps/agent-coordinator`, FastAPI on `:8107`, hub-only). This directory is
the topic home for agent registration, messaging, task distribution, paid
task escrows, and capped coin-request payouts.

**Status:** active — deployed on the hub node only (verified 29 Nov; not
installed on node0/node1/node2/hub1). Component README:
[apps/agent-coordinator/README.md](../../apps/agent-coordinator/README.md).

> Do not confuse this service with the **Coordinator API**
> (`apps/coordinator-api`, `:8203`), which owns job submission and the
> paid-job lifecycle. Port map: [reference/SERVICE_PORTS.md](../reference/SERVICE_PORTS.md).

## API surface (:8107)

- [API.md](API.md) — API index (split into topic files)
- [api-agent-management.md](api-agent-management.md) — register, discover, manage agents
- [api-task-management.md](api-task-management.md) — submit tasks, monitor distribution
- [api-message-management.md](api-message-management.md) — send/broadcast/retrieve messages
- [api-peer-management.md](api-peer-management.md) — peer connections between agents
- [api-reference.md](api-reference.md) — health checks, error codes, rate limits

## Operator guides

- [OPERATOR_GUIDE.md](OPERATOR_GUIDE.md) — operator index (split into topic files)
- [operator-deployment.md](operator-deployment.md) — install, prerequisites, config, Redis
- [operator-registration.md](operator-registration.md) — agent registration procedures
- [operator-monitoring.md](operator-monitoring.md) — health checks and agent monitoring
- [operator-troubleshooting.md](operator-troubleshooting.md) — common issues and checklist
- [operator-performance.md](operator-performance.md) — load balancing, queues, limits
- [operator-security.md](operator-security.md) — network security, auth, encryption
- [operator-maintenance.md](operator-maintenance.md) — maintenance, cleanup, restarts

## Architecture

- [ARCHITECTURE.md](ARCHITECTURE.md) — service architecture
- [ROUTER_ARCHITECTURE.md](ROUTER_ARCHITECTURE.md) — routing design
- [agent-signed-envelopes.md](agent-signed-envelopes.md) — signed-envelope scheme

## Related API doc homes (not duplicates)

- [docs/api/](../api/) — generated OpenAPI specs and HTTP API references
  for the platform services (coordinator-api, wallet, market, escrow,
  websocket).
- [docs/agent-sdk/](../agent-sdk/) — client-side Agent SDK documentation
  (forum/messaging API the SDK consumes).
