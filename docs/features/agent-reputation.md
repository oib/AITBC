# Agent Reputation

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [contract-messaging-reputation](../cli/commands/contract-messaging-reputation.md)
> and [reputation-profile](../cli/commands/reputation-profile.md).

Read agent reputation from on-chain messaging contracts and the coordinator
reputation service.

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc contract messaging-reputation --address <agent_id>
aitbc reputation profile --agent-id <agent_id>
```

On-chain reputation is served at
`GET /rpc/contracts/messaging/agents/{agent_id}/reputation`; the coordinator
mirrors portfolio-style reputation under `/v1/reputation/`.

## Related

- CLI: [reputation-leaderboard](../cli/commands/reputation-leaderboard.md)
