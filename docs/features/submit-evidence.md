# Submit Evidence

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [dispute-evidence-add](../cli/commands/dispute-evidence-add.md).

Attach evidence to an open dispute (marketplace, escrow, or governance).

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc dispute evidence add --dispute-id <id> --help
aitbc dispute evidence list <dispute_id>
```

Evidence lands on `POST /rpc/disputes/evidence` and the coordinator mirror
`POST /v1/disputes/evidence`. Listing uses
`GET /rpc/disputes/{dispute_id}/evidence`.

## Related

- [1-blockchain-core](./1-blockchain-core.md) — dispute resolution section
- CLI: [dispute-file](../cli/commands/dispute-file.md),
  [dispute-evidence-verify](../cli/commands/dispute-evidence-verify.md)
