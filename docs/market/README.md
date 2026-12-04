# Market Documentation

Canonical docs home for the **market** service — GPU/service offers,
bids, matching, and the Nemotron cloud-offer integration path. Service
code: `apps/market/`; authoritative ports:
[reference/SERVICE_PORTS.md](../reference/SERVICE_PORTS.md).

## Nemotron cloud offer (integration series)

Step-by-step path for discovering and consuming the hosted Nemotron
offer:

| Step | File |
|------|------|
| Quick start | [nemotron-quick-start.md](nemotron-quick-start.md) |
| 1 — Discover offers | [nemotron-discovery.md](nemotron-discovery.md) |
| Inference usage | [nemotron-inference.md](nemotron-inference.md) |
| Agent integration examples | [nemotron-integration.md](nemotron-integration.md) |
| Monitoring | [nemotron-monitoring.md](nemotron-monitoring.md) |
| Reference | [nemotron-reference.md](nemotron-reference.md) |

## Advanced market features

[advanced-market/](advanced-market/) — pricing strategies, ML search,
analytics, external providers, plugin system, architecture/security.
Note: the auction subsystem was deprecated in v0.4.7; the market now
focuses on hardware+software bundles with fixed pricing.

## Reputation

- [service-reputation-system.md](service-reputation-system.md) —
  1–5 service ratings, aggregation, and cross-node sync.

## Related

- [Mining docs](../mining/README.md) — provider-side registration and jobs
- [API reference](../api/README.md) — market HTTP API and OpenAPI spec
- [CLI market commands](../cli/) — `aitbc market` reference
