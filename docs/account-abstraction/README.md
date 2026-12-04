# Agent spend policy (account-abstraction design docs)

> **Status: design-only — not implemented.** Every document in this
> directory is a design assessment for row **AGENT-WALLET-AA-1**
> (Gitea #1136): how agents get *permission to spend* without owning the
> wallet — marketplace jobs, escrow, ZK-gated release, native AIT, and
> the wallet daemon. None of it describes shipped behavior; for live
> wallet, market, and escrow behavior use the service docs under
> [docs/api/](../api/), [docs/market/](../market/), and
> [docs/blockchain/](../blockchain/README.md).
>
> The directory name is historical — this is **not** an Ethereum-style
> account-abstraction implementation.

## Documents

| File | Contents |
|------|----------|
| [implementation-plan.md](implementation-plan.md) | Staged delivery plan (start here) |
| [architecture.md](architecture.md) | Architecture assessment |
| [api.md](api.md) | API and CLI surface (reuse-first) |
| [database.md](database.md) | Persistence design (Alembic notes) |
| [security.md](security.md) | Security considerations |

All five carry the same row header (`AGENT-WALLET-AA-1`, issue #1136)
and self-label as design-only; `database.md` notes its Alembic head was
recorded at assessment time and must be re-checked before any migration.
