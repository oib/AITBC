# Blockchain Documentation

Canonical docs home for the **blockchain-node** service — running a node,
validating transactions, producing blocks, and maintaining the AITBC
ledger. Component README:
[apps/blockchain-node/README.md](../../apps/blockchain-node/README.md).

## Reading order

| # | File | What you learn |
|---|------|----------------|
| 1 | [Node Quick Start](../getting-started/node-quickstart.md) | Get a node running in 10 minutes |
| 2 | [2_configuration.md](2_configuration.md) | Node, RPC, P2P, mempool settings |
| 3 | [3_operations.md](3_operations.md) | Start/stop, sync, peers, backups |
| 4 | [4_consensus.md](4_consensus.md) | PoA consensus mechanism |
| 5 | [5_validator.md](5_validator.md) | Become a validator, duties, rewards |
| 6 | [6_networking.md](6_networking.md) | Firewall, NAT, bootstrap nodes |
| 7 | [7_monitoring.md](7_monitoring.md) | Prometheus, dashboards, alerts |
| 8 | [8_troubleshooting.md](8_troubleshooting.md) | Common issues and fixes |
| 9 | [9_upgrades.md](9_upgrades.md) | Version upgrades, rollback |
| 10 | [10_api-blockchain.md](10_api-blockchain.md) | RPC and WebSocket API reference |

## Topic pages

- [operational-features.md](operational-features.md) — operational feature set
- [7_multichain.md](7_multichain.md) — multi-chain / island operations
  (shares the `7_` series prefix with `7_monitoring.md` — historical numbering)
- [governance/README.md](governance/README.md) — on-chain governance topics
  (community strategy, OpenClaw DAO governance)

## Transaction types

The AITBC blockchain supports the following transaction types:

- **TRANSFER**: Standard value transfer between accounts
- **MESSAGE**: On-chain messaging (amount=0, fee-only) — short text
  messages without balance transfers
- **RECEIPT_CLAIM**: Claim rewards from job completion receipts
- **GPU_MARKET**: GPU market transactions (bids, offers, purchases)
- **EXCHANGE**: Exchange transactions (orders, trades, swaps, liquidity)

### MESSAGE transactions

`amount` must be 0, `fee > 0`, and the message is stored in the
transaction payload — only the fee is deducted:

```bash
curl -X POST http://localhost:8202/rpc/transaction \
  -H "Content-Type: application/json" \
  -d '{"type":"MESSAGE","from":"address","to":"address","amount":0,"fee":360000,"nonce":1,"payload":{"message":"Hello blockchain!"},"signature":"0x..."}'
```

## App-level docs

App-adjacent documentation for the blockchain node lives at
[`docs/apps/blockchain-node/`](../apps/blockchain-node/README.md)
(schema, observability, and service metadata).

## Related

- [Mining docs](../mining/README.md) — GPU providers earning on the market
- [Contracts docs](../contracts/README.md) — Python + Solidity contract docs
- [CLI Guide](../cli/) — `aitbc blockchain` commands
- [Service Ports Reference](../reference/SERVICE_PORTS.md) — authoritative ports
