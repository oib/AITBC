# Register Agent Identity

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [agent-register-identity](../cli/commands/agent-register-identity.md).

Register an agent identity on-chain and in the coordinator catalog.

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc agent register-identity --help
```

Submits to `POST /rpc/identity/register` on the blockchain RPC. Cross-chain
aliases are managed under coordinator
`POST /v1/agent-identity/identities/{agent_id}/cross-chain/register`.

## Related

- [1-blockchain-core](./1-blockchain-core.md) — agent identity section
- CLI: [agent-get-identity](../cli/commands/agent-get-identity.md),
  [agent-verify-identity](../cli/commands/agent-verify-identity.md)
