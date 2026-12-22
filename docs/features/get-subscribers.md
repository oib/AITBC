# Get Subscribers

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [network-subscribers](../cli/commands/network-subscribers.md).

List valid block-subscription subscribers on the proposer.

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc network subscribers
```

Returns followers with active leases from `GET /rpc/subscribers` on the
blockchain RPC (hub lease store).

## Related

- [1-blockchain-core](./1-blockchain-core.md) — subscription & lease feature matrix
- CLI: [network-subscribe](../cli/commands/network-subscribe.md),
  [get-lease-status](./get-lease-status.md)
