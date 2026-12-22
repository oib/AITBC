# File Dispute

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [dispute-file](../cli/commands/dispute-file.md).

Open a dispute for marketplace / escrow disagreements.

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc dispute file --help
```

Files hit both the blockchain RPC (`POST /rpc/disputes/file`) and the
coordinator (`POST /v1/disputes/file`). Escrow-specific disputes use the
settlement router on `POST /rpc/bridge/settlement/{escrow_id}/dispute`.

## Related

- CLI: [dispute-evidence-add](../cli/commands/dispute-evidence-add.md),
  [ai-reject](../cli/commands/ai-reject.md)
