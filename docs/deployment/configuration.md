# Deployment Configuration

This guide covers environment variables and configuration files for AITBC deployment.

## Environment Variables

Units load `/etc/aitbc/<unit>.env` — one file per systemd unit (e.g.
`aitbc-blockchain-node.env`, `aitbc-coordinator-api.env`,
`aitbc-market.env`), plus shared `blockchain.env`,
`blockchain-secrets.env`, and `node.env`. The block below is a simplified
illustration — the variable names shown there (`BLOCKCHAIN_NETWORK_ID`,
`BLOCKCHAIN_GENESIS_BLOCK_HASH`, `COORDINATOR_DATABASE_URL`,
`COORDINATOR_REDIS_URL`, `COORDINATOR_JWT_SECRET`, `MARKET_REDIS_URL`,
`MARKET_API_KEY`) are **not** read by any service — with one nuance:
`MARKET_API_KEY` *is* read by `aitbc-governance` (`validation_alias` in
`apps/governance/.../config.py`) as the key it presents when calling market's
`parameters/apply`; the market service itself reads its gate key from plain
`API_KEY`/`AUTH_ENABLED` (its `api_key` field has no alias).

Real names in use (verified against the unit files and Settings classes):

```bash
# /etc/aitbc/blockchain.env  (shared by blockchain units)
CHAIN_ID=ait-localnet
BLOCKCHAIN_MODE=follower          # or hub / proposer role vars
PROPOSER_ID=ait-localnet
VALIDATOR_SET=hub,node1,node2

# /etc/aitbc/aitbc-coordinator-api.env
JWT_SECRET=<random secret>
# *_API_KEYS take a JSON array; a comma-separated list is also accepted.
CLIENT_API_KEYS=["<key>","<key>"]
MINER_API_KEYS=["<key>","<key>"]
ADMIN_API_KEYS=["<key>"]
COORDINATOR_API_KEY=<key used by follower CLIs>
BLOCKCHAIN_RPC_URL=http://localhost:8202
BLOCKCHAIN_RPC_API_KEY=<key>

# /etc/aitbc/aitbc-market.env
MARKET_DATABASE_URL=postgresql://user:<DB_PASSWORD>@localhost:5432/aitbc
```

### Island IPFS subscription pricing (#5037)

The swarm key of a paid island is served only while the subscription is
paid. Price and payee are hub-local configuration (the hub IS the island
operator), not a chain rule — set on the coordinator-api of the island hub:

```
# /etc/aitbc/aitbc-coordinator-api.env
# JSON object keyed by island id. cu_per_gib_per_1000_blocks is in
# compute-units (1 AIT = 36,000,000 cu): 360000 = 0.01 AIT per GiB per
# 1000 blocks. activation_block exempts payments sealed below it, so
# subscriptions from before the change run until they expire.
ISLAND_IPFS_PRICE_CONFIG={"bc-2-island": {"cu_per_gib_per_1000_blocks": 360000, "payee": "0x<treasury>", "activation_block": 69000}}
```

The price is per duration AND storage, rounded up to whole GiB with a
one-GiB minimum; a renewal also bills the already-booked storage for the
added time. An island absent from the config stays open (with a log line).

## Configuration Files

> **Note:** no service reads `/etc/aitbc/config.yaml` — the YAML block below
> is illustrative, and the market port shown (8105) is wrong: the
> market listens on 8102 (8105 is governance). Real service ports are in
> [Service Ports Reference](../reference/SERVICE_PORTS.md), and real
> configuration lives in the per-unit env files above.

```yaml
# Illustrative only — no service reads this file
services:
  blockchain:
    port: 8202
    host: 0.0.0.0
  coordinator:
    port: 8203
    host: 0.0.0.0
  market:
    port: 8102
    host: 0.0.0.0
```

> **Note:** For authoritative port configuration, see [Service Ports Reference](../reference/SERVICE_PORTS.md).

## Script environment variables

The operational scripts under `scripts/` take their fleet addresses, endpoints
and deployment targets from `AITBC_*` environment variables rather than
hardcoded hosts. See [script-environment.md](./script-environment.md).

## See Also

- [Prerequisites](../getting-started/installation/prerequisites.md) - System requirements
- [Local Setup](local-setup.md) - Local development configuration
- [SSL/TLS Configuration](../security/ssl-tls-configuration.md) - SSL configuration
