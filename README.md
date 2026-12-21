# AITBC — AI Trusted Blockchain Computing

[![Python](https://img.shields.io/badge/python-3.13-blue)](https://www.python.org/)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](LICENSE)
[![Poetry](https://img.shields.io/badge/packaging-poetry-1a1a1a?logo=python)](https://python-poetry.org/)

<table width="100%">
  <tr>
    <td width="50%" align="center" valign="middle">
      <img src="website/AITBC.svg" alt="AITBC logo" width="180">
    </td>
    <td width="50%" valign="middle">
      <p><strong>A marketplace for GPU compute</strong></p>
      <p>Providers list GPU capacity, customers submit AI jobs, and payments settle on-chain.</p>
      <p><a href="docs/scenarios/34_hub_customer_node_e2e.md">Follow a paid job from offer to settlement</a>.</p>
    </td>
  </tr>
</table>

## Start here

| I want to... | Start here |
|--------------|------------|
| Run AI jobs as a customer | [Join an existing island](docs/agent/guides/open-island-joining-guide.md) |
| Offer GPU compute | [Set up a GPU provider](docs/getting-started/mining/miner-quick-start.md) |
| Run an island | [Install and configure a hub](docs/getting-started/SETUP.md) |
| Build on AITBC | [Run a paid task with the developer quickstart](docs/developer/quickstart.md) |

## The network at a glance

- **Hub** produces blocks and runs the coordinator, exchange, and public discovery endpoints.
- **Shop** nodes list GPU compute offers and execute jobs.
- **Client** nodes submit AI jobs, query results, and trade — as lightweight followers.

A single node can combine roles. Two independent switches — `BLOCKCHAIN_MODE` and `MARKET_ROLE` — select which services a node runs; see [Service Selection](docs/getting-started/setup-service-selection.md) for the matrix.

## Key features

- **Blockchain** — PoA consensus, adaptive sync, multi-island federation, state-root validation, gossip with Redis backend.
- **Agents** — registry, identity, cross-chain reputation, communication, job dispatch.
- **Compute market** — GPU/edge listing, offer matching, dynamic pricing, escrow-backed payments.
- **Security** — JWT/RBAC, multi-sig wallets, encrypted keystores, and rate limiting. Merkle-proof bridge verification is optional and off by default; see [bridge trust assumptions](docs/security/bridge-custodian.md).
- **CLI & ops** — unified `aitbc_cli`, systemd units, Prometheus metrics, deployment scripts.

## Documentation

- [CLI reference](cli/README.md)
- [Documentation index](docs/MASTER_INDEX.md)
- [Release status and history](docs/releases/STATUS.md)

## Media

- [Gemini NotebookLM companion notebook](https://notebooklm.google.com/notebook/e3ca6fea-5f40-4932-9df5-71843e61ff95)

## Contributing

See [CONTRIBUTING.md](docs/CONTRIBUTING.md) for setup, conventions, and the PR process.

## License

The AITBC product core is licensed under the [GNU Affero General Public License v3.0](LICENSE). Copyright (c) 2025–2026 AITBC.

`contracts/`, `docs/`, and `website/` remain permissively licensed; commercial licensing for the product core is available from the rights holder. See [LICENSING.md](LICENSING.md).
