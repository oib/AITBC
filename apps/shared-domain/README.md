# shared-domain

Poetry library that re-exports shared domain types from the root `aitbc` package
(`agent_economics` primitives such as `Budget` and `OnChainAction`), not a
deployed unit. See the
[documentation index](../../docs/README.md) for how apps map to fleet services;
this package's `src/shared_domain/` tree is authoritative for what is re-exported.

> **Orientation stub** — expand when shared models change; avoid duplicating type lists here.

## Status

**shared library**

## Description

Poetry package providing shared domain re-exports for AITBC microservices.
Installed via `poetry add ../../shared-domain` from a service app, not deployed as
a standalone service.

Depends on the root `aitbc` package (`{path = "../../../"}`).

## Node Type

n/a

## GPU Required

no

## Service

No systemd service file — imported as a library by other apps.

## Core Service

no

## Source

`src/` directory with 1 Python file(s)

---
*Last updated: 2026-12-22*
