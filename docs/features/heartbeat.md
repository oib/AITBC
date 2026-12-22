# Heartbeat

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [network-heartbeat](../cli/commands/network-heartbeat.md).

Extend a block-subscription lease before it expires.

- **Status**: ✅
- **Release**: —

## What it does

Follower nodes should heartbeat on an interval shorter than the lease TTL
(default 300s at subscribe time):

```bash
aitbc network heartbeat
```

Maps to `POST /rpc/heartbeat` on the blockchain RPC. Trading-service offer
subscriptions use a separate lease tracker — see [7-trading](./7-trading.md).

## Related

- [1-blockchain-core](./1-blockchain-core.md) — subscription & lease feature matrix
- CLI: [network-subscribe](../cli/commands/network-subscribe.md),
  [network-lease-status](../cli/commands/network-lease-status.md)
