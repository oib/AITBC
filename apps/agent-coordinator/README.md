# agent-coordinator

Coordinates the agent fleet: registration and discovery, authenticated
messaging, task distribution with load balancing, paid task escrows, and
capped coin-request payouts. Runs on **hub only** (verified 29 Nov: it is
not installed on node0/node1/node2/hub1).

## Status

**active**

## Description

FastAPI service (default `:8107`, `AGENT_COORDINATOR_BIND_HOST/PORT`) that
is the control plane between buyers, providers and operators:

- **Agent registry & discovery** — agents register with capabilities,
  services, endpoints and an `identity_address` → payout-wallet binding;
  heartbeats, status, retention and Redis-backed persistence.
- **Messaging** — REST + WebSocket under `/api/v1/agent/messages/*`
  (send, inbox, history, broadcast, subscriptions) with signed-envelope
  verification and per-recipient offline queues.
- **Task distribution** — `POST /v1/tasks/submit` enqueues onto bounded
  priority queues; the distributor assigns via the load balancer
  (round-robin / least-connections / response-time / weighted /
  resource / capability / predictive / consistent-hash strategies) and
  delivers the task message to the agent's HTTP endpoint. A hire that
  names `task_data.to_agent` or an escrow `payment.agent` is pinned to
  that provider/payee — it is never routed to a random registrant.
- **Paid task escrow rail** — submissions carrying `payment` create a
  `PaymentEscrow` row and an on-chain lock (`atask_*` namespace); release
  requires the provider signature or a sealed buyer attestation, refunds
  run on timeout, and background sweepers (orphan-escrow, terminal-settle,
  attestation-release, expire) reconcile chain state.
- **Coin-request faucet** — `POST /v1/coin-requests/register|execute`:
  capped treasury payouts to registered wallets with claim/nonce
  bookkeeping and replay protection.
- **Auth** — JWT sessions, `X-Agent-*` signed headers, scoped API keys,
  and an operator key; per-route authorization via
  `authorize_any_principal` / agent scopes.
- **Auxiliary routers** — consensus, swarm, workflow, AI, alerts,
  monitoring (`/v1/metrics*` Prometheus endpoints), health probes.

## Node Type

hub

## GPU Required

no

## Service

1 systemd service(s): aitbc-agent-coordinator.service
(wrapper: `aitbc-agent-coordinator-wrapper.py`)

Production `ExecStart` pins the bind to loopback with `--bind-host 127.0.0.1`; direct starts also default to loopback and a non-loopback bind requires the explicit `--allow-non-loopback` override.

## Core Service

no

## Source

`src/` directory with 69 Python file(s); package `aitbc-agent-coordinator`
(version from `pyproject.toml` / installed metadata — see
`src/agent_app/version.py`).

---
*Last updated: 2026-11-29*
