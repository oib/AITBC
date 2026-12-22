# Architecture Documentation

Architecture docs for the AITBC platform — system components, data flows,
and technical implementation details.

## Documents

| # | File | What it covers |
|---|------|----------------|
| 1 | [1_system-flow.md](1_system-flow.md) | System flow diagrams and data flow architecture |
| 2 | [2_components-overview.md](2_components-overview.md) | High-level component overview and interactions |
| 3 | [3_coordinator-api.md](3_coordinator-api.md) | Coordinator API architecture and endpoints |
| 4 | [4_blockchain-node.md](4_blockchain-node.md) | Blockchain node architecture and consensus |
| 6 | [6_trade-exchange.md](6_trade-exchange.md) | Trade exchange and matching engine |
| 8 | [8_codebase-structure.md](8_codebase-structure.md) | Codebase organization and module structure |

Wallet architecture: [Wallet daemon](../apps/wallet/wallet.md). Numbered slots
5 and 9 are archived under [../archive/architecture/](../archive/README.md)
(`5_market-web.md`, `9_full-technical-reference.md`; retired `7_wallet.md`
superseded by the wallet daemon doc above).

## Topic Documents

| File | What it covers |
|------|----------------|
| [active_apps.md](active_apps.md) | Inventory of AITBC applications and their status |
| [bridge-threat-model.md](bridge-threat-model.md) | Bridge threat model (living document) |
| [coordinator-context-map.md](coordinator-context-map.md) | The 36 bounded contexts inside coordinator-api — a map, not a refactor proposal |
| [edge_gpu_setup.md](edge_gpu_setup.md) | Edge computing and GPU setup architecture |
| [money-types-and-the-signature-boundary.md](money-types-and-the-signature-boundary.md) | Decision record: why four payload fields are `float` while all other money is `Decimal` |
| [route_security_matrix.md](route_security_matrix.md) | Route security matrix across services |

## Related

- [../README.md](../README.md) — main documentation index
- [../MASTER_INDEX.md](../MASTER_INDEX.md) — master documentation index
- [../blockchain/](../blockchain/) — blockchain-specific documentation
- [../contracts/](../contracts/) — smart contract documentation
- [../deployment/](../deployment/) — deployment and infrastructure
- [../design/](../design/) — design docs and option papers
- [../decisions/](../decisions/) — decision log and ADRs
