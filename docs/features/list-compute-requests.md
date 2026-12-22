# List Compute Requests

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [edge-serve-list-requests](../cli/commands/edge-serve-list-requests.md).

List edge compute / serve requests with optional filters.

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc edge serve list-requests
aitbc edge serve get-request --request-id <id>
```

Shop edge implements `GET /requests` and
`GET /requests/{request_id}` on the edge API (:8201 gateway path on node2).

## Related

- [8-edge-gpu](./8-edge-gpu.md) — edge compute section
- CLI: [edge-serve-submit-request](../cli/commands/edge-serve-submit-request.md),
  [get-compute-request](./get-compute-request.md)
