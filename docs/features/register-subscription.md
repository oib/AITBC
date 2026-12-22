# Register Subscription

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [network-subscribe](../cli/commands/network-subscribe.md).

Register a follower for lease-based block delivery from the hub.

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc network subscribe
aitbc network subscribe --duration 600 --transport websocket
```

Registers the local `NODE_ID` (from `/etc/aitbc/node.env` when omitted) via
`POST /rpc/subscribe`. Pair with periodic
`aitbc network heartbeat` and check
`aitbc network lease-status`.

## Related

- [1-blockchain-core](./1-blockchain-core.md) — subscription & lease feature matrix
- CLI: [network-heartbeat](../cli/commands/network-heartbeat.md),
  [network-subscribers](../cli/commands/network-subscribers.md)
