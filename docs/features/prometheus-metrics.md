# Prometheus Metrics

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [prometheus-query](../cli/commands/prometheus-query.md) and
> [monitor-metrics](../cli/commands/monitor-metrics.md).

Scrape or query Prometheus exposition endpoints across the fleet.

- **Status**: ✅
- **Release**: —

## What it does

Each major service exposes `GET /metrics` for Prometheus scrapers (blockchain
node, agent-coordinator, pool-hub, etc.). Operators can run PromQL locally:

```bash
aitbc prometheus query --expr 'up{job="aitbc-blockchain-node"}'
aitbc monitor metrics --period 24h
```

Coordinator dashboards also serve JSON metrics at
`GET /v1/monitoring/dashboard/metrics` for UI clients — not a scrape target.

## Related

- [12-infrastructure](./12-infrastructure.md) — observability section
- Alert triage: [monitor-alerts](../cli/commands/monitor-alerts.md)
