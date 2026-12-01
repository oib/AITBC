# Blockchain Event Bridge

Bridge between AITBC blockchain events and agent triggers.

## Overview

This service subscribes to blockchain events (blocks, transactions, smart contract events) through:

- **Event-driven**: Subscribe to gossip broker topics for real-time delivery
- **Polling**: Periodic checks for batch operations and conditions
- **Smart Contract Events**: Monitor contract events via blockchain RPC (Phase 2)

> **#3745**: the action-handler layer (coordinator API / agent daemon / market
> triggers) was retired — it matched tx types and payload fields the chain
> never emits and called coordinator routes that do not exist. The bridge is
> now an event observer: it deduplicates and finality-gates block deliveries
> (#3749) and records Prometheus metrics. If a real consumer is built, wire it
> behind a new handler module rather than reviving the retired paths.

## Features

- Subscribes to blockchain block events via gossip broker
- Subscribes to transaction events (when available)
- Monitors smart contract events via blockchain RPC:
  - AgentStaking (stake creation, rewards, tier updates)
  - PerformanceVerifier (performance verification, penalties, rewards)
  - AgentServiceMarket (service listings, purchases)
  - BountyIntegration (bounty creation, completion)
  - CrossChainBridge (bridge initiation, completion)
- Deduplicates gossiped blocks by (height, hash) and holds them until
  `BLOCK_FINALITY_DEPTH` confirming heights arrive (#3749)
- Prometheus metrics for monitoring
- Health check endpoint

## Installation

```bash
cd apps/blockchain-event-bridge
poetry install
```

## Configuration

Environment variables:

- `BLOCKCHAIN_RPC_URL` - Blockchain RPC endpoint (default: `http://localhost:8202`)
- `GOSSIP_BACKEND` - Gossip broker backend: `memory`, `broadcast`, or `redis` (default: `memory`)
- `GOSSIP_BROADCAST_URL` - Broadcast URL for Redis backend (optional)
- `SUBSCRIBE_BLOCKS` - Subscribe to block events (default: `true`)
- `SUBSCRIBE_TRANSACTIONS` - Subscribe to transaction events (default: `false`, CE-009)
- `BLOCK_FINALITY_DEPTH` - Heights a block must sit behind the head before processing (default: `12`)
- `POLLING_INTERVAL_SECONDS` - Polling interval in seconds (default: `60`)

## Running

### Development

```bash
poetry run uvicorn blockchain_event_bridge.main:app --reload --host 127.0.0.1 --port 8205
```

### Production (Systemd)

```bash
systemctl start aitbc-blockchain-event-bridge
systemctl enable aitbc-blockchain-event-bridge
```

## API Endpoints

- `GET /` - Service information
- `GET /health` - Health check
- `GET /metrics` - Prometheus metrics

## Architecture

```
blockchain-event-bridge/
├── src/blockchain_event_bridge/
│   ├── main.py              # FastAPI app
│   ├── config.py            # Settings
│   ├── bridge.py            # Core bridge logic
│   ├── metrics.py           # Prometheus metrics
│   ├── event_subscribers/   # Event subscription modules
└── tests/
```

## Event Flow

1. Blockchain publishes block event to gossip broker (topic: "blocks")
2. Block event subscriber receives event
3. Bridge deduplicates by (height, hash) and buffers until finality
4. Confirmed blocks are logged and counted in event metrics
5. (Retired in #3745: coordinator/agent-daemon/market action handlers —
   they matched fields and routes that do not exist.)

## CLI Commands

The blockchain event bridge service is managed through the `aitbc bridge` CLI
group and systemd:

```bash
# Start / stop the event bridge service (wraps systemd)
aitbc bridge start
aitbc bridge stop

# Service health and detailed status
systemctl status aitbc-blockchain-event-bridge
aitbc system check

# List pending bridge transfers
aitbc bridge pending --chain-id <chain-id>

# Check a specific transfer
aitbc bridge status --transfer-id <transfer-id>
```

## Testing

```bash
poetry run pytest
```

## Future Enhancements

- Phase 2: Smart contract event subscription
- Phase 3: Enhanced polling layer for batch operations
- WebSocket support for real-time event streaming
- Event replay for missed events
