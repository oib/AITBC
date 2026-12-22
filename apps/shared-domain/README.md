# shared-domain

Poetry library that re-exports shared domain types from the root `aitbc` package
(`agent_economics` primitives), not a deployed unit. See the
[documentation index](../../docs/README.md) for how apps map to fleet services;
`src/shared_domain/__init__.py` is authoritative for the export list.

## Status

**shared library**

## Description

Poetry package providing shared domain re-exports for AITBC microservices.
Installed via `poetry add ../../shared-domain` from a service app, not deployed as
a standalone service.

Depends on the root `aitbc` package (`{path = "../../../"}`).

### Re-exported types

| Symbol | Role |
|--------|------|
| `Budget` | Spend caps for agent / coordinator economics |
| `OnChainAction` | Typed on-chain side-effect descriptor |
| `OnChainActionType` | Enum of allowed action kinds |
| `RevenueRoute` | Routing metadata for earned value |

Import from the app venv after `poetry install`:

```python
from shared_domain import Budget, OnChainAction, OnChainActionType, RevenueRoute
```

For behavioral detail and invariants, read `aitbc/agent_economics` in the root
package — do not duplicate those models inside individual apps.

## Node Type

n/a

## GPU Required

no

## Service

No systemd service file — imported as a library by other apps.

## Core Service

no

## Source

`src/shared_domain/` — single module re-exporting `aitbc.agent_economics`.

---
*Last updated: 2026-12-22*
