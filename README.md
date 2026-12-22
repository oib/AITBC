# AITBC — AI Trusted Blockchain Computing

<img src="website/AITBC.svg" alt="AITBC logo" width="110" align="left">

**A marketplace for GPU compute**

Providers list GPU capacity, customers submit AI jobs, and payments settle on-chain.

[Follow a paid job from offer to settlement](docs/scenarios/34_hub_customer_node_e2e.md).

<br clear="left">

[![Python](https://img.shields.io/badge/python-3.13-blue)](https://www.python.org/)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](LICENSE)
[![Poetry](https://img.shields.io/badge/packaging-poetry-1a1a1a?logo=python)](https://python-poetry.org/)

## Start here

- **Run an AI job:** Submit and pay for GPU inference on the marketplace — [Hub↔customer walkthrough](docs/scenarios/34_hub_customer_node_e2e.md) or [developer quickstart](docs/developer/quickstart.md). Joining the open island as a chain follower is a separate step; see [Join an existing island](docs/agent/guides/open-island-joining-guide.md).
- **Offer GPU compute:** [Set up a GPU provider](docs/getting-started/mining/miner-quick-start.md) (shop path: market offers + `aitbc-miner`, not PoA block mining).
- **Run an island:** [Install and configure a hub](docs/getting-started/SETUP.md).
- **Build on AITBC:** [Run a paid task with the developer quickstart](docs/developer/quickstart.md).

## The network at a glance

- **Hub** produces blocks and runs the coordinator, exchange, and public discovery endpoints.
- **Shop** nodes list GPU compute offers and execute jobs.
- **Client** nodes submit AI jobs, query results, and trade — as lightweight followers.

A single node can combine roles. Two independent switches — `BLOCKCHAIN_MODE` and `MARKET_ROLE` — select which services a node runs; see [Service Selection](docs/getting-started/setup-service-selection.md) for the matrix.

## Key features

- **Blockchain** — Every node keeps the same shared ledger and checks the others' results against a common state root. Nodes that fall behind catch up on their own (adaptive sync), and separate islands can federate.
- **Agents** — Each agent has a registered identity and a reputation that carries across chains, so customers can find and trust providers, and agents can message each other and hand off jobs.
- **Compute market** — List GPU or edge capacity, get matched with jobs, and price it dynamically. Payment is held in escrow until the job is settled.
- **Security** — Control who can do what (JWT/RBAC), require several signers for shared funds (multi-sig wallets), keep keys encrypted at rest, and limit abuse with rate limiting. Merkle-proof bridge verification is optional and off by default; see [bridge trust assumptions](docs/security/bridge-custodian.md).
- **CLI & ops** — Run and watch a node with one CLI (`aitbc_cli`), systemd units, Prometheus metrics and deployment scripts.

More areas, such as governance, the cross-chain bridge, trading, wallets, the mining pool and edge GPU, are listed with their status in the [feature catalog](docs/FEATURES.md).

## Documentation

- [Documentation hub](docs/README.md) — paths by role (operator, shop, customer, developer)
- [CLI reference](cli/README.md) (extended narrative: [docs/cli/README.md](docs/cli/README.md))
- [Documentation index](docs/MASTER_INDEX.md)
- [Release status and history](docs/releases/STATUS.md)

## Media

- [Gemini NotebookLM companion notebook](https://notebooklm.google.com/notebook/e3ca6fea-5f40-4932-9df5-71843e61ff95)

## Contributing

See [CONTRIBUTING.md](docs/CONTRIBUTING.md) for setup, conventions, and the PR process.

## Licensing

- **Product core:** [GNU Affero General Public License v3.0 (AGPLv3)](LICENSE).
- **Smart contracts, documentation, and website assets:** [MIT License](LICENSING.md#permissive-carve-outs), subject to the exceptions documented there. The AITBC name, logo, and other [brand assets](LICENSING.md#trademarks--brand-assets-are-not-licensed) are not covered by either license.
- **Commercial use:** A [commercial license](LICENSING.md#commercial-licensing) is available for the product core if you need terms other than AGPLv3.

Copyright (c) 2025–2026 AITBC.
