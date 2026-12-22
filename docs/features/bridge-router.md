# Bridge Router

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For the custodian vs RPC island bridge split see
> [2-bridge-cross-chain](./2-bridge-cross-chain.md) and
> [bridge-custodian](../security/bridge-custodian.md).

Wallet and node RPC surfaces that route ETH↔AIT custodian traffic and
island bridge requests.

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc wallet bridge status
aitbc bridge status
```

Island routing is exposed on the blockchain RPC (`POST /rpc/islands/bridge`);
shop edge nodes mirror a `/bridge` helper for local callers.

## Related

- CLI: [wallet-bridge-status](../cli/commands/wallet-bridge-status.md),
  [bridge-status](../cli/commands/bridge-status.md)
