# Get Agent Identity

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [agent-get-identity](../cli/commands/agent-get-identity.md).

Resolve an agent's on-chain identity record and cross-chain mappings.

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc agent get-identity --agent-id <agent_id>
```

The blockchain RPC serves `GET /rpc/identity/{agent_id}`; the coordinator
agent-identity API mirrors records under `/v1/agent-identity/identities/`.

## Related

- CLI: [agent-register-identity](../cli/commands/agent-register-identity.md),
  [agent-verify-identity](../cli/commands/agent-verify-identity.md)
