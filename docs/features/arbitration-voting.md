# Arbitration Voting

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [dispute-vote](../cli/commands/dispute-vote.md) and
> [dispute-votes](../cli/commands/dispute-votes.md).

Submit and inspect arbitrator votes on an open dispute.

- **Status**: ✅
- **Release**: —

## What it does

Authorized arbitrators cast votes through the CLI (RPC + coordinator paths):

```bash
aitbc dispute vote --dispute-id <id> --vote <outcome> --reasoning "<text>"
aitbc dispute votes <dispute_id>
```

## Related

- CLI: [dispute-file](../cli/commands/dispute-file.md),
  [dispute-resolve](../cli/commands/dispute-resolve.md)
