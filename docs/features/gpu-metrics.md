# GPU Metrics

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [edge-gpu-gpu-metrics](../cli/commands/edge-gpu-gpu-metrics.md).

Read utilization and telemetry for shop edge GPUs.

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc edge gpu gpu-metrics --gpu-id <gpu_id>
aitbc edge gpu list-gpus
```

Edge serves `GET /{gpu_id}/metrics` on the shop API; the coordinator
aggregator exposes `GET /v1/edge-gpu/metrics` and
`GET /v1/edge-gpu/metrics/{gpu_id}` for fleet dashboards.

## Related

- [8-edge-gpu](./8-edge-gpu.md) — edge GPU feature matrix
- CLI: [edge-serve-list-requests](../cli/commands/edge-serve-list-requests.md)
