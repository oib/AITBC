# Readiness Checks

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [health](../cli/commands/health.md).

Kubernetes-style readiness probes for coordinator-facing services.

- **Status**: ✅
- **Release**: —

## What it does

Coordinator API (and OpenAPI mirror) expose database readiness at
`GET /health/ready`. Fleet operators probe it remotely:

```bash
aitbc health --host https://hub.aitbc.bubuit.net --services coordinator-api
```

A non-200 response means the async DB pool is not connected — check unit
logs before routing customer traffic.

## Related

- [12-infrastructure](./12-infrastructure.md) — infrastructure feature matrix
- Liveness vs readiness: service `GET /health` endpoints vary by unit; use
  `systemctl status` + `journalctl` for per-service detail.
