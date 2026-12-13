# AITBC Repository File Structure

This document describes the current organization and status of files and folders in the **product** repository (`oib/AITBC`). Fleet operations scripts and Incus sandbox provisioning live in separate private companion repos (below).

Last updated: 2026-12-13

## Current Snapshot

This is the layout of a product checkout root — the operator's live checkouts are at `/opt/aitbc` (the IDE host's clone there is reference-only).

```text
/opt/aitbc/
├── aitbc/            # core shared Python package
├── apps/
├── cli/
├── contracts/
├── docs/
├── examples/
├── mcp-server/
├── packages/
├── plugins/
├── scripts/
├── tests/
└── website/
```

### Companion repositories (not inside this tree)

| Checkout | Gitea repo | Role |
|---|---|---|
| `/opt/aitbc-ops` | `oib/aitbc-ops` | Private fleet ops: monitoring rules, prometheus deploy, stress/workflow harnesses, export pipeline, agent **skills/** |
| `/opt/aitbc-sandbox` | `oib/aitbc-sandbox` | Private A2 Incus meshes: `test/`, `drill/`, `drill2/`, `fuzz/`, `webfwd/` provisioning scripts |

Unversioned operator material (TOPOLOGY, scenarios, credentials, live sandbox state) stays under `~/windsurf/aitbc/` on the IDE host — not in any repo.

### Main directories at a glance

- **`aitbc/`** — the core shared Python package (crypto, caching, database, network, oracles, …)
- **`apps/`** — application and service packages
- **`cli/`** — CLI entrypoints and command modules
- **`contracts/`** — Solidity contracts and deployment tooling
- **`docs/`** — documentation tree, including `getting-started/`, `infrastructure/`, `reference/`, `deployment/`, `features/`, `scenarios/`, and `archive/`
- **`mcp-server/`** — the MCP server exposing node operations to agents
- **`packages/py/`** — shared Python libraries (`aitbc-agent-core`, `aitbc-agent-sdk`, `aitbc-crypto`, `aitbc-errors`, `aitbc-sdk`); `aitbc-core` lives at `packages/aitbc-core/`
- **`plugins/`** — plugin entry points
- **`scripts/`** — CI, deployment, development, testing, and product-side utilities (`scripts/monitoring/` is only the shared `health_check.sh`; fleet monitoring units live in `aitbc-ops`). A small **PRODUCT** set remains under `scripts/genesis/`, `scripts/exchange/` and `scripts/website/` (genesis builder, exchange verify, bootstrap render, website sync) — fleet ops paths are `/opt/aitbc-ops/scripts/`.
- **`tests/`** — repository-wide test suites and fixtures
- **`website/`** — public site, dashboards, docs portal, and wallet assets

### Notes

- **Repo root**: `/opt/aitbc`
- **Legacy home paths**: historical only
- **Deployment docs**: see `docs/deployment/` and `docs/infrastructure/`

---

## See Also

- `docs/deployment/`
- `docs/infrastructure/`
- `docs/getting-started/`
- `docs/developer/sandbox.md` — public quickstart vs operator Incus meshes (`aitbc-sandbox`)

This page intentionally stays short. For detailed historical context, use the infrastructure and completed-deployments docs above.
