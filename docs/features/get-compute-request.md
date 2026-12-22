# Get Compute Request

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [edge-serve-get-request](../cli/commands/edge-serve-get-request.md).

Fetch a single edge compute request by ID.

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc edge serve get-request --request-id <request_id>
aitbc edge serve list-requests
```

Shop edge serves `GET /requests/{request_id}`; list peers with
`GET /requests`.

## Related

- CLI: [edge-serve-submit-request](../cli/commands/edge-serve-submit-request.md),
  [submit-compute-request](./submit-compute-request.md)
