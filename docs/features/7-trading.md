# Trading

**Last Updated**: 2026-12-22

> **Doc note:** Feature-section index — documentation column links must resolve to live `docs/` pages; update row targets here when deep pages move.


## 7. Trading

### Trade Requests

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Create Request | Create a new trade request — `create_request` | [docs/architecture/6_trade-exchange.md](../architecture/6_trade-exchange.md) | ✅ | v0.8.0 |
| List Requests | List trade requests with filters — `get_requests` | [docs/architecture/6_trade-exchange.md](../architecture/6_trade-exchange.md) | ✅ | v0.8.0 |
| Get Request | Get a specific trade request by ID — `get_request` | [docs/architecture/6_trade-exchange.md](../architecture/6_trade-exchange.md) | ✅ | v0.8.0 |

### Trade Matches & Agreements

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Create Match | Create a new trade match — `create_match` | [docs/architecture/6_trade-exchange.md](../architecture/6_trade-exchange.md) | ✅ | v0.8.0 |
| List Matches | List trade matches with filters — `get_matches` | [docs/architecture/6_trade-exchange.md](../architecture/6_trade-exchange.md) | ✅ | v0.8.0 |
| Create Agreement | Create a trade agreement — `create_agreement` | [docs/architecture/6_trade-exchange.md](../architecture/6_trade-exchange.md) | ✅ | v0.8.0 |
| List Agreements | List trade agreements with filters — `get_agreements` | [docs/architecture/6_trade-exchange.md](../architecture/6_trade-exchange.md) | ✅ | v0.8.0 |

### Inter-Chain Trading

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Create Inter-Chain Trade | Create trade between source and destination chains — `create_inter_chain_trade` | [docs/releases/v0.8/v0.8.0_change.log](../releases/2026/README.md#v080) | ✅ | v0.8.0 |
| Match Trade | Attempt to match a trade — `match_inter_chain_trade` | [docs/releases/v0.8/v0.8.0_change.log](../releases/2026/README.md#v080) | ✅ | v0.8.0 |
| Match All Trades | Match all pending trades — `match_all_pending_trades` | [docs/releases/v0.8/v0.8.0_change.log](../releases/2026/README.md#v080) | ✅ | v0.8.0 |
| Inter-Chain Trade History | View cross-chain trade history — `get_inter_chain_trade_history` | [docs/releases/v0.8/v0.8.0_change.log](../releases/2026/README.md#v080) | ✅ | v0.8.0 |

### Offer Sync

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Discover Offers | Discover offers across chains (polling) — `discover_offers` | [docs/releases/v0.8/v0.8.1_change.log](../releases/2026/README.md#v081) | ✅ | v0.8.1 |
| Sync Offers | Sync offers from other chains (polling) — `sync_offers` | [docs/releases/v0.8/v0.8.1_change.log](../releases/2026/README.md#v081) | ✅ | v0.8.1 |
| Sync Status | Get offer sync status — `get_offer_sync_status` | [docs/releases/v0.8/v0.8.1_change.log](../releases/2026/README.md#v081) | ✅ | v0.8.1 |
| Offer Cache | Get cached offers — `get_cached_offers` | [docs/releases/v0.8/v0.8.2_change.log](../releases/2026/README.md#v082) | ✅ | v0.8.2 |
| Search Offers | Search offers with filters — `search_offers` | [docs/releases/v0.8/v0.8.2_change.log](../releases/2026/README.md#v082) | ✅ | v0.8.2 |

> **How offers reach the cache and subscribers (#5173):** market listings
> created through the node's market API publish gossip offer events in real
> time. Offers registered directly on chain (`GPU_MARKET` / `GPU_REGISTER`
> transactions) publish **no** events — they are found by the offer sync
> (on-demand when cached offers are stale, or the polling fallback when a
> gossip subscription is silent). Either way, changes are announced to
> subscribers: the sync emits created/updated/deleted events for what it
> observes, and its deletion reconciliation touches only offers of the kind
> it reads (`gpu_market`), never event-sourced listings.

### Offer Subscription

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Subscribe to Offers | Subscribe to real-time offer updates via gossip — `subscribe_to_offers` | [docs/releases/v0.8/v0.8.2_change.log](../releases/2026/README.md#v082) | ✅ | v0.8.2 |
| Heartbeat | Extend subscription lease via heartbeat — `offer_heartbeat` | [docs/releases/v0.8/v0.8.2_change.log](../releases/2026/README.md#v082) | ✅ | v0.8.2 |
| Subscription Status | Get subscription status — `get_subscription_status` | [docs/releases/v0.8/v0.8.2_change.log](../releases/2026/README.md#v082) | ✅ | v0.8.2 |
| Polling Fallback | Automatic fallback to polling when gossip is silent — `offer_subscription_fallback_to_polling` | [docs/releases/v0.8/v0.8.2_change.log](../releases/2026/README.md#v082) | ✅ | v0.10.1 |
| Lease Tracker | Redis-based lease tracking for subscription auth — `OfferLeaseTracker` | [docs/releases/v0.8/v0.8.2_change.log](../releases/2026/README.md#v082) | ✅ | v0.10.1 |

### Atomic Settlement (Trading)

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Lock Escrow | Lock escrow funds for atomic settlement | [docs/releases/v0.9/v0.9.0_change.log](../releases/2026/README.md#v090) | ⚠️ | v0.9.0 |
| Settle Trade | Execute atomic cross-chain settlement | [docs/releases/v0.9/v0.9.0_change.log](../releases/2026/README.md#v090) | ⚠️ | v0.9.0 |
| Settlement Status | Get settlement status for a trade | [docs/releases/v0.9/v0.9.0_change.log](../releases/2026/README.md#v090) | ⚠️ | v0.9.0 |

### Chain Management (Trading)

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| List Chains | List registered trading chains — `list_chains` | [docs/releases/v0.8/v0.8.0_change.log](../releases/2026/README.md#v080) | ✅ | v0.8.0 |
| Register Chain | Register a new chain for trading — `register_chain` | [docs/releases/v0.8/v0.8.0_change.log](../releases/2026/README.md#v080) | ✅ | v0.8.0 |
| Chain Health | Check chain health — `get_chain_health` | [docs/releases/v0.8/v0.8.0_change.log](../releases/2026/README.md#v080) | ✅ | v0.8.0 |

### Exchange Integration

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Create Payment | Create exchange payment — `create_exchange_payment` | [docs/features/create-payment.md](./create-payment.md) | ✅ | — |
| Payment Status | Get payment status — `get_exchange_payment_status` | [docs/features/payment-status.md](./payment-status.md) | ✅ | — |
| Exchange Rates | Get exchange rates — `get_exchange_rates` | [docs/features/exchange-rates.md](./exchange-rates.md) | ✅ | — |
| Market Stats | Get market statistics — `get_market_stats` | [docs/features/market-stats.md](./market-stats.md) | ✅ | — |
| Wallet Balance/Info | Get exchange wallet balance and info — `get_exchange_wallet_balance` | [docs/features/wallet-balance-info.md](./wallet-balance-info.md) | ✅ | — |

---
