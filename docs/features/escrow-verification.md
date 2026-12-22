# Escrow Verification

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [market-escrow-status](../cli/commands/market-escrow-status.md) and
> [ai-status](../cli/commands/ai-status.md).

Verify escrow / payment state before serving a paid job.

- **Status**: ✅
- **Release**: 2026.0.0

## What it does

Providers confirm on-chain escrow and coordinator payment state for a
`job_id` before executing work:

```bash
aitbc market escrow status --job-id <job_id>
aitbc ai status --job-id <job_id>
```

Job-payment escrow uses `POST /rpc/escrow/create` (when enabled) plus
coordinator reads (`GET /v1/jobs/{job_id}/payment`). The retired native HTLC
settlement surface (`/rpc/bridge/settlement/*` mutations) is not part of this
path — see [2-bridge-cross-chain](./2-bridge-cross-chain.md).

## Related

- [3-market](./3-market.md) — marketplace feature matrix
- CLI: [market-escrow-release](../cli/commands/market-escrow-release.md)
