# File Dispute

**Last Updated**: 2026-12-22

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [dispute-file](../cli/commands/dispute-file.md).

Open a dispute for marketplace / escrow disagreements.

- **Status**: ✅
- **Release**: 2026.0.0

## What it does

```bash
aitbc dispute file --help
```

Files hit the blockchain RPC (`POST /rpc/disputes/file`) and the coordinator
mirror (`POST /v1/disputes/file`). HTLC **settlement** dispute routes
(`POST /rpc/bridge/settlement/{escrow_id}/dispute`) were retired with native
settlement (#2385) and return HTTP 410.

## Related

- CLI: [dispute-evidence-add](../cli/commands/dispute-evidence-add.md),
  [dispute-get](../cli/commands/dispute-get.md),
  [ai-reject](../cli/commands/ai-reject.md)
- Feature index: [query disputes](./query-disputes.md)
- Bridge: retired HTLC settlement dispute routes (`POST /rpc/bridge/settlement/{escrow_id}/dispute`) — see [bridge threat model](../architecture/bridge-threat-model.md#settlement--htlc-env-keys-historical--not-live-bridge-release-defaults)
