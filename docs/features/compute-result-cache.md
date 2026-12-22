# Compute Result Cache

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see [ai-results](../cli/commands/ai-results.md).

Coordinator and edge layers cache job / compute results with TTL where
configured; operators fetch delivered output through the AI CLI.

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc ai results --job-id <job_id>
```

Edge compute results are also available at
`GET /requests/{request_id}/result` on the shop edge API; the coordinator
serves `GET /v1/jobs/{job_id}/result`.

## Related

- CLI: [edge-serve-get-result](../cli/commands/edge-serve-get-result.md)
