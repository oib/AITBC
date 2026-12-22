# Get Lease Status

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [network-lease-status](../cli/commands/network-lease-status.md).

Check block-subscription lease state for a follower node.

- **Status**: ✅
- **Release**: —

## What it does

Followers that use lease-based block push register with the hub RPC lease
store. Operators poll lease expiry before debugging missed blocks:

```bash
aitbc network lease-status
aitbc network lease-status --node-id <node_id>
```

The blockchain RPC serves `GET /rpc/lease/{node_id}`.

## Related

- [1-blockchain-core](./1-blockchain-core.md) — subscription & lease feature matrix
- CLI: [network-subscribe](../cli/commands/network-subscribe.md),
  [network-heartbeat](../cli/commands/network-heartbeat.md),
  [network-subscribers](../cli/commands/network-subscribers.md)
