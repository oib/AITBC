# Query Disputes

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [dispute-active](../cli/commands/dispute-active.md),
> [dispute-user](../cli/commands/dispute-user.md), and
> [dispute-arbitrator-queue](../cli/commands/dispute-arbitrator-queue.md).

List active disputes, per-user cases, or an arbitrator's queue.

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc dispute active
aitbc dispute user --user-address <address>
aitbc dispute arbitrator-queue --arbitrator-address <address>
```

RPC routes: `GET /rpc/disputes/active`,
`GET /rpc/disputes/user/{user_address}`,
`GET /rpc/disputes/arbitrators/{arbitrator_address}`.

## Related

- [1-blockchain-core](./1-blockchain-core.md) — dispute resolution section
- CLI: [file-dispute](./file-dispute.md),
  [submit-evidence](./submit-evidence.md),
  [arbitration-voting](./arbitration-voting.md)
