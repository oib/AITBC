# AITBC Blockchain Explorer API

## Status

**Agent-First API Service** - Pure JSON API for blockchain data access. Frontend served separately by nginx at `/opt/aitbc/website/`.

## Purpose

Provides JSON API endpoints for blockchain data:
- Chain information and statistics
- Block and transaction queries (by height, hash, or address)
- Advanced search capabilities
- Analytics and leaderboards
- Data export functionality

## Architecture

- **Agent-First**: Pure JSON API (no HTML UI in this service)
- **UI Location**: Human interface at `/opt/aitbc/website/explorer.html`, `/block.html`, `/tx.html`
- **API Endpoints**: Data routes are under `/api/`; service health is at `/health`.
- **Backend**: Reads directly from blockchain SQLite database (`/var/lib/aitbc/data/*/chain.db`)
- **Access**: Nginx proxies `/explorer-api/` → `http://localhost:8100`
- **Port**: 8100 (internal), accessed via nginx proxy in production

## Service

1 systemd service: `aitbc-blockchain-explorer.service`

## API Endpoints

### Chain Information
- `GET /api/chains` - List supported chains
- `GET /api/chain/head` - Get current chain head

### Blocks
- `GET /api/blocks/{height}` - Get block by height (includes transactions up to the embed limit)
- `GET /api/blocks/latest` - Get latest blocks (paginated)
- `GET /api/blocks/non-empty` - Get latest blocks that contain transactions
- `GET /api/blocks/by-hash/{hash}` - Get block by hash
- `GET /api/blocks/by-address/{address}` - Get all blocks containing transactions for an address

The legacy `/api/search/blocks` route exists, but is not a reliable search path; use the block lookup or listing routes above.

### Transactions
- `GET /api/transactions/{tx_hash}` - Get transaction by hash
- `GET /api/transactions/by-hash/{hash}` - Alias for transaction by hash
- `GET /api/transactions/search?address=...` - Search transactions by sender, recipient, or payload
- `GET /api/search/transactions` - Advanced transaction search (address, AIT amount range, type, time range) over chain.db

### Analytics
- `GET /api/analytics/activity?days=30` - Daily transaction counts by type (for timeline charts)
- `GET /api/analytics/network-stats` - Aggregate network stats (total AIT, distinct offers ever anchored on chain as `anchored_offers` — `active_offers` is a deprecated alias — unique nodes/providers, total TXs). A missing or unreadable chain database answers 503, never zeros.
- `GET /api/analytics/top-addresses?limit=20` - Top addresses by transaction count and AIT volume
- `GET /api/analytics/provider-reputation/{provider_id}` - Computed reputation score (0-100) with level from blockchain history
- `GET /api/analytics/overview?period=24h` - Period overview (totals, volume, active addresses, avg block time, bucketed series) computed from chain.db; `period` is one of `1h`, `24h`, `7d`, `30d`

### Export
- `GET /api/export/search` - Export search results as CSV or JSON
- `GET /api/export/blocks` - Export latest blocks as CSV or JSON

### Messages
- `GET /api/messages`
- `GET /api/messages/state`
- `GET /api/messages/topics`
- `GET /api/messages/search`
- `GET /api/messages/reputation/{address}`
- `GET /api/messages/topics/{slug}/moderation`
- `GET /api/messages/{tx_hash}/votes`
- `GET /api/messages/{tx_hash}`

### Status and Diagnostics
- `GET /health`
- `GET /api/status/public` - Sanitized summary
- `GET /api/alerts` and `/api/alerts/history`
- `GET /api/journal/recent` and `/api/journal/counts`
- `POST /api/csp-report` - 204 receiver

Alert and journal routes are operator diagnostics; keep them private in proxy deployments.

## Configuration

Environment variables:
- `AITBC_CHAIN_ID` then `CHAIN_ID` - First non-empty value selects the default chain for chain-dependent reads; required for those reads, with no fallback chain.
- `MAINNET_RPC_URL` - RPC override for `ait-mainnet` only; default local RPC.
- `EXPLORER_BIND_HOST` - Bind host (`127.0.0.1`).
- `EXPLORER_BIND_PORT` - Bind port (`8100` when launched with main.py).
- `EXPLORER_RATE_LIMIT` - Rate limit (`120/minute`; `/health` exempt).
- `PROMETHEUS_URL` - Prometheus URL (`http://127.0.0.1:9090`).
- `AITBC_ALERT_LOG` - Alert log path (`/var/log/aitbc/alerts.log`).
- `USE_MOCK_DATA` - Synthetic search data only for development (`false`).

`BLOCKCHAIN_RPC_URL` is a code constant (`http://127.0.0.1:8202`), not an Explorer environment override.

## Usage

### For Agents (JSON API)
```bash
# Get chain head
curl http://localhost:8100/api/chain/head

# Get block by height (includes transactions up to the embed limit)
curl http://localhost:8100/api/blocks/29656

# Get transaction by hash
curl http://localhost:8100/api/transactions/0x...

# Search transactions by address
curl "http://localhost:8100/api/transactions/search?address=0x1234567890123456789012345678901234567890"

# Get all blocks for an address
curl "http://localhost:8100/api/blocks/by-address/0x1234567890123456789012345678901234567890"

# Network stats
curl http://localhost:8100/api/analytics/network-stats

# Activity timeline (30 days)
curl "http://localhost:8100/api/analytics/activity?days=30"

# Top addresses leaderboard
curl "http://localhost:8100/api/analytics/top-addresses?limit=10"

# Provider reputation
curl "http://localhost:8100/api/analytics/provider-reputation/0x1234567890123456789012345678901234567890"
```

### For Humans (Web UI)
Open `/explorer.html` on your configured website host.

The web UI provides:
- Real-time blockchain visualization with live feed ticker
- Block and transaction search with direction indicators (IN/OUT/SELF)
- Activity timeline chart (daily volume by type)
- Top addresses leaderboard
- Dedicated detail pages: `/block.html?height=N`, `/tx.html?hash=0x...`
- Expandable block cards with transaction details
- Copy-to-clipboard for all hashes
- Data export functionality

## Frontend Pages

| Page | Purpose |
|------|---------|
| `explorer.html` | Main explorer: stats, search, live feed, top addresses, block list |
| `block.html?height=N` | Block detail: metadata table + transaction list |
| `tx.html?hash=0x...` | Transaction detail: metadata table + JSON payload viewer |

## Testing

```bash
cd /opt/aitbc/apps/blockchain-explorer
/opt/aitbc/venv/bin/python -m pytest tests/ -v -o addopts=""
```
