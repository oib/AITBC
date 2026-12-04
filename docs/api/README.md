# AITBC API Reference

This section provides comprehensive documentation for all AITBC platform APIs.

## Available APIs

- [Coordinator API](./coordinator-api-openapi.json) - Job submission, management, and coordination
- [Blockchain Node API](./blockchain/) - Blockchain operations and queries
- [Wallet Daemon API](./wallet-openapi.json) - Wallet operations and key management

This directory is the canonical home for **generated OpenAPI specs and
platform HTTP API references**. Two neighboring doc sets cover different
surfaces and are not duplicates:

- [agent-coordinator/](../agent-coordinator/) — the agent-coordinator
  service API on `:8107` (agent registration, messaging, task distribution)
- [agent-sdk/](../agent-sdk/) — the client-side Agent SDK documentation
  (forum/messaging API consumed by `aitbc-agent-sdk`)

## OpenAPI Specifications

The `*-openapi.json` files in this directory are **generated from the applications**, not
written by hand. Regenerate them with `make openapi` and commit the result; a pre-commit hook
fails any commit that leaves them disagreeing with the code.

Each API includes an OpenAPI 3.1.0 specification that can be used with API documentation tools like:

- Swagger UI
- Redoc
- Postman
- API clients

## Service-qualified API (`/api/v2`)

The gateway also serves a service-qualified surface:

```
/api/v2/<service>/<upstream path>
```

The qualifier selects the upstream service and the remainder of the path is
forwarded **verbatim** — `/api/v2/market/v1/market/offers` reaches the market
service's `/v1/market/offers`, and `/api/v2/chain/rpc/status` reaches the
blockchain node's `/rpc/status`. Unlike the `/v1/*` table, no path is shared
between services, so a coordinator route and a market route can never claim
each other's traffic; the coordinator's market routes live at
`/api/v2/coordinator/v1/market/*`, the market service's at
`/api/v2/market/v1/market/*`.

`GET /api/v2` returns the qualifier directory. The generated route map —
`api-v2-map.json` in this directory — lists every documented upstream path
per qualifier and is checked into CI: it is produced by
`make openapi`/`scripts/extract_openapi_specs.py` from the gateway's own
table, so it cannot disagree with what the gateway serves. Upstreams without
a committed spec appear with `"spec": null` — currently only `exchange`,
which is a `BaseHTTPRequestHandler` service and has no `app.openapi()` to
extract; every other qualifier's spec is generated.

The legacy `/v1/*` routes remain live and unchanged; `/api/v2` is additive.

The wallet daemon is **not** a public service and is absent from both route
tables — its unauthenticated reads are loopback-only by design; operators
reach it on `localhost:8108`.

## Readiness

Production services expose `/ready` (coordinator: `/health/ready`) that
returns 503 while an **enabled required feature** is unavailable — database
connectivity always, plus per-service required dependencies:

- **wallet**: keystore/ledger/operation-ledger sqlite files and the
  blockchain RPC that send and balance routes broadcast through.
- **exchange**: its database, plus the bridge monitor's deposits store when
  `BRIDGE_DEPOSIT_ENABLED`/`BRIDGE_WITHDRAW_ENABLED` is on.
- **blockchain-node**: chain database and a non-empty chain set, plus a
  signable proposer key when block production is enabled.
- **market**: service database and the operation-ledger file.
- **api-gateway**: its proxy client, plus any upstreams declared in
  `GATEWAY_REQUIRED_SERVICES`.

A failing check reports only its name; the reason is logged server-side,
since `/ready` is unauthenticated and dependency errors can carry DSNs —
with one exception: the **api-gateway's** `/ready` sits behind
`verify_auth` (`X-Gateway-Key`), so its readiness probe needs the gateway
credential.

## Authentication

Authentication is per-service:

- **Coordinator API (8203)**: the canonical customer credential is a wallet-signed JWT sent as `Authorization: Bearer <jwt>` (login flow issues the token). `X-Api-Key` remains accepted for service/legacy callers (e.g. miner routes via `require_miner`).
- **Blockchain node RPC (8202)**: admin/control mutations (`/rpc/contracts/deploy`, `/rpc/governance/*`, `/rpc/escrow/*` (router-level, GETs included), `/rpc/gpu/*` writes, `/rpc/identity/*`, `/rpc/importBlock`, `/rpc/chains/*`) require the `X-API-Key` header. `POST /rpc/transaction` and `POST /rpc/staking/stake` (retired since v9 — returns 410; see [design/v9-unsigned-protocol-transfers](../design/v9-unsigned-protocol-transfers.md)) are **signature-verified** (wallet signature in the body, no API key). Node-to-hub subscription routes (`/rpc/subscribe`, `/rpc/heartbeat`) take a peer key from `BLOCKCHAIN_RPC_API_KEY_PEERS`, `/rpc/export-chain` accepts the node's own key or a `BLOCKCHAIN_RPC_API_KEY_PEERS` member (issued `/rpc/join` keys are rejected — #1871), and `/rpc/force-sync` requires an admin-signed body.
- **Market (8102)**: mutating routes are key-gated with `X-Api-Key` (`require_market_api_key`, `auth_enabled`/`api_key` settings) — offer create/book/cancel, bid complete, match, market-job create/cancel/pin-confirm/release/refund, plugins, ratings sync, transactions, edge-advertise, knowledge-graph writes, dynamic-pricing, and `POST /v1/market/parameters/apply`. Read routes stay public; `GET /v1/market/jobs` returns a stripped public view to anonymous callers and full rows to key/admin callers.

## Quick Start

### Using cURL

```bash
# Submit a job (customer JWT from the wallet-signed login flow)
curl -X POST http://localhost:8203/v1/jobs \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer <YOUR_JWT>" \
  -d '{
    "payload": {"model": "llama2", "prompt": "Hello world"},
    "ttl_seconds": 900
  }'
```

### Using the Python SDK

`aitbc-sdk` covers health, wallet, registry, grants and signed receipts. It is synchronous
and has **no job-submission API** — submit jobs over HTTP as above, or with the async
`aitbc_agent.ComputeConsumer` from `aitbc-agent-sdk`.

```python
from aitbc_sdk import AITBCClient

with AITBCClient(base_url="http://localhost:8203", api_key="<YOUR_API_KEY>") as client:
    print(client.health().status)
    print(client.wallet.get_balance("wallet-123").balance)   # Decimal
```

Fetch and verify the receipt a job produced:

```python
from aitbc_sdk import CoordinatorReceiptClient, verify_receipt

with CoordinatorReceiptClient(base_url="http://localhost:8203", api_key="<YOUR_API_KEY>") as rc:
    receipt = rc.fetch_latest("job-123")
    if receipt is not None:
        print(verify_receipt(receipt).verified)
```

See [Python SDK Examples](./examples/python-sdk-examples.md) for the full surface.

## Rate Limiting

API endpoints may have rate limits enforced. Check the response headers for rate limit information:

- `X-RateLimit-Limit`: Maximum requests per window
- `X-RateLimit-Remaining`: Remaining requests in current window
- `X-RateLimit-Reset`: Unix timestamp when the window resets

## Error Handling

API errors follow standard HTTP status codes:

- `200` - Success
- `201` - Created
- `400` - Bad Request
- `401` - Unauthorized
- `403` - Forbidden
- `404` - Not Found
- `429` - Too Many Requests
- `500` - Internal Server Error

Error responses include a JSON body with details:

```json
{
  "detail": "Error message describing the issue"
}
```

## WebSocket Endpoints

WebSocket endpoints live on two services:

- **Blockchain node** (:8202): `WS /rpc/subscribe/ws` (lease-gated follower
  block subscription) and `WS /rpc/gossip/ws?topic=` (bidirectional gossip,
  validator-authenticated for restricted topics).
- **Agent coordinator** (:8107): `WS /api/v1/agent/messages/stream` and
  `WS /api/v1/agent/presence/stream` — agent messaging/presence, proxied
  under the hub nginx `/agent/` prefix.

The coordinator-api and market services have no WebSocket endpoints —
poll their REST routes instead.

See [websocket.md](./websocket.md) for the full protocol.

## Versioning

API versions are specified in the URL path (e.g., `/v1/jobs`). Breaking changes will be introduced in new major versions. Minor versions may add new features without breaking existing functionality.

### Deprecation policy

Deprecated spellings are announced with `Deprecation` and `Sunset` response
headers (RFC 8594 / RFC 9745) and a docs note, and are removed no sooner than
the `Sunset` date — currently six months after announcement. Service-local
unversioned paths (e.g. the exchange's `/api/orders`) are legacy spellings;
the canonical form is the `/v1/<domain>/...` route. Internal-only routes
(`/api/internal/*`, `/api/wallet/connect`) are deliberately unversioned and
are not part of the public contract.
