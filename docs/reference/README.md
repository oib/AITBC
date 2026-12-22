# Reference Documentation

Lookup material: glossaries, port/service tables, generated documentation
mesh, and specifications. For task-oriented guides start at
[getting-started](../getting-started/) or the [docs index](../README.md).

## Core references

| File | Contents |
|------|----------|
| [GLOSSARY.md](GLOSSARY.md) | Terms and acronyms used across the docs |
| [QUICK_REFERENCE.md](QUICK_REFERENCE.md) | Fast command/config lookup |
| [SERVICE_PORTS.md](SERVICE_PORTS.md) | Authoritative service port table |
| [REPOSITORY_STRUCTURE.md](REPOSITORY_STRUCTURE.md) | Repo layout guide |
| [packages.md](packages.md) | Shared package inventory |
| [backend.md](backend.md) | Backend service notes |
| [faq.md](faq.md) | Frequently asked questions |

## Specifications

- [PLUGIN_SPEC.md](PLUGIN_SPEC.md) — plugin interface specification
- [4_confidential-transactions.md](4_confidential-transactions.md) —
  confidential transaction architecture and implementation notes
- [1_cli-reference.md](1_cli-reference.md) — full CLI command reference

## Generated documentation mesh

These files are machine-generated — do not hand-edit; change the
generator or its inputs and regenerate (see
[meta/writing-docs.md](../meta/writing-docs.md)).

- [record-types.md](record-types.md) — per-type hub: seal evidence, CLI
  pages, scenarios, feature docs, RPC routes, waivers
- [all-routes.md](all-routes.md) — route inventory
- [cli-rpc-route-map.md](cli-rpc-route-map.md) — `aitbc` command →
  `/rpc/...` route → owner function → record types
- [mcp-tool-inventory.md](mcp-tool-inventory.md) — every `@mcp.tool`:
  name, file, kind, route or command literal

## Cross-indexes

- [feature-scenario-record-mesh.md](feature-scenario-record-mesh.md) —
  record type → `aitbc` CLI path → scenario(s) → feature doc(s)
- [record-type test map](../testing/record-type-test-map.md) —
  record type → `tests/` files index (generated)

## Historical numbered documents

The `N_*` series (payment architecture, wallet↔coordinator integration,
ZK proofs, deployment summaries, security audit records) is historical:
historical copies were archived under `docs/archive/reference/`; per-version
records live under [releases/](../releases/). Treat the numbered series as
records, not current guidance.
