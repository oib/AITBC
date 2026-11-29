# api-gateway

Unified entry point that proxies client requests to the AITBC backend
services. Sits behind the host's nginx (`localhost:8201`) and adds
authentication, rate limiting, circuit breaking, and bounded upstream
reads in front of the per-service backends.

## Status

**under development** — experimental; see [Release Status](../../docs/releases/STATUS.md).

## Node Type

**hub and node2** — not part of the base/follower service set. The unit is
installed where the role selection includes it (`hub` role in
`scripts/deployment/setup.sh`); node2 runs it as the customer-facing edge.

## GPU Required

no

## Service

1 systemd service(s): `aitbc-api-gateway.service` — uvicorn on
`127.0.0.1:8201` (bind pinned per host in the unit; nginx proxies to it).

## Source

`src/api_gateway/` — 4 Python files:

- `main.py` — FastAPI app, auth (`verify_auth`), rate limits, `/health`,
  `/ready`, `/services`, `/v2` discovery, and the catch-all proxy route.
  The two sibling fragments below are `exec`d into this module's globals
  (they are not importable modules — see `_exec_code_fragment`).
- `proxy_upstream.py` — upstream retry, circuit breaker, and bounded-read
  machinery (exec fragment).
- `proxy_route.py` — path→upstream resolution, forwarding-header hygiene,
  and the escrow-mutation gate (exec fragment).
- `__init__.py`.

## Authentication

- Clients authenticate with `X-Gateway-Key: $API_GATEWAY_KEY`
  (`API_GATEWAY_REQUIRE_AUTH=true` by default; `false` opens the proxy —
  dev only).
- `Authorization: Bearer` is forwarded upstream untouched — the gateway
  key must not ride it (a Bearer carrying the gateway key is still
  accepted for backward compatibility and stripped before forwarding).
- `/ready` requires the gateway key (`Depends(verify_auth)`); `/health`
  and `/services` are public.

## Rate limiting

- `API_GATEWAY_PREAUTH_RATE_LIMIT` — coarse per-IP ceiling evaluated
  **before** auth so unauthenticated floods are counted (GW-RATELIMIT-PRE-AUTH-1).
- `API_GATEWAY_RATE_LIMIT` (default `100/minute`) — per-identity bucket on
  the proxy route, applied via slowapi when installed (no-op otherwise).

## Readiness

`GET /ready` (authenticated) returns 503 while the proxy client is
missing or any upstream named in `GATEWAY_REQUIRED_SERVICES` fails its
`/health` probe. Individual upstream failures do not fail readiness —
the circuit breaker owns those.

## Key environment variables

| Variable | Default | Purpose |
|---|---|---|
| `API_GATEWAY_KEY` | — | shared gateway credential (`X-Gateway-Key`) |
| `API_GATEWAY_REQUIRE_AUTH` | `true` | set `false` for unauthenticated dev proxying |
| `API_GATEWAY_RATE_LIMIT` | `100/minute` | post-auth per-identity limit |
| `API_GATEWAY_PREAUTH_RATE_LIMIT` | unset | pre-auth per-IP ceiling |
| `GATEWAY_REQUIRED_SERVICES` | — | comma-separated upstreams `/ready` must see healthy |
| `GATEWAY_MAX_RESPONSE_BYTES` | — | bounded-read ceiling on proxied responses |
| `GATEWAY_UPSTREAM_DEADLINE_SECONDS` | — | per-upstream deadline |
| `BLOCKCHAIN_RPC_URL` | built-in default | `chain` v2 upstream base |

## Documentation

- API surface and per-service auth: [docs/api/README.md](../../docs/api/README.md)
- Service index: [docs/apps/README.md](../../docs/apps/README.md)

---
*Last updated: 2026-11-29 (#3694 — replaced the June skeleton stub)*
