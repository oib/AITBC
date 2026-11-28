"""Trading service configuration (v0.8.0 §B1, v0.8.1 §B1, v0.10.7 §B5).

Subclasses ``aitbc_shared.core.config.ServiceSettings`` to inherit common
service fields (service_name, app_env, debug, log_level, database, api_prefix,
enable_metrics, enable_health_check) while adding blockchain/bridge integration
fields and inter-chain trading parameters.

v0.8.1 additions: offer sync settings (sync_enabled, sync_interval,
staleness thresholds, cache TTL, per-chain overrides).

All fields are env-var overridable with the ``TRADING_`` prefix.
"""

from __future__ import annotations

import os
from aitbc.constants import BLOCKCHAIN_RPC_URL

from functools import lru_cache

from aitbc_shared.core.config import ServiceSettings

from pydantic import Field
from pydantic_settings import SettingsConfigDict


class Settings(ServiceSettings):
    """Configuration for the AITBC Trading Service."""

    model_config = SettingsConfigDict(env_prefix="trading_", env_file=".env", case_sensitive=False, extra="allow")

    # Service bind (kept for backward compat with TRADING_BIND_HOST/PORT env vars;
    # ServiceSettings also provides app_host/app_port)
    # code default only; the effective bind is pinned per host in the systemd unit. the containers run no firewall of their own, so a bind-all default is reachable by every other container on the bridge; accepted deviation tracked in docs/deployment/NETWORK_POLICY.md, not a safe fallback
    bind_host: str = Field(default="0.0.0.0")
    bind_port: int = Field(default=8104)

    # Blockchain integration — port 8202 is the canonical blockchain RPC port
    blockchain_rpc_url: str = Field(default=BLOCKCHAIN_RPC_URL)
    blockchain_rpc_api_key: str | None = Field(default=None, alias="BLOCKCHAIN_RPC_API_KEY")
    bridge_rpc_url: str = Field(default=BLOCKCHAIN_RPC_URL)  # bridge is on blockchain node
    default_chain_id: str = Field(default="bc-2")

    # Exchange deposit treasury address (#3284, same contract as the
    # coordinator-api copy from #2709): create-payment answers 501 while
    # this is unset, blank, or the zero address — never a burn address.
    exchange_deposit_address: str = Field(default="")

    # Inter-chain trading parameters
    matching_enabled: bool = Field(default=True)
    execution_timeout: int = Field(default=300)  # seconds
    island_registry_sync_interval: int = Field(default=300)  # seconds

    # HTTP client timeout
    http_timeout: float = Field(default=10.0)

    # Rate limiting (#1544): per-client-IP limit on mutating endpoints, applied
    # by RateLimitMiddleware in main.py. Read methods (GET/HEAD/OPTIONS) are
    # not counted, so dashboard/explorer polling is never throttled; health,
    # readiness and metrics paths are exempt there. Same shape as the market
    # service's rate_limit_requests/rate_limit_window_seconds pair.
    rate_limit_requests: int = Field(default=120)
    rate_limit_window_seconds: int = Field(default=60)

    # v0.8.1: Offer sync settings
    offer_sync_enabled: bool = Field(default=True)
    offer_sync_interval_seconds: int = Field(default=60)
    offer_staleness_threshold_seconds: int = Field(default=300)  # 5 min default
    offer_cache_ttl_seconds: int = Field(default=300)
    # #1696: drop gossip OfferEvents older than the last one applied for the
    # same (chain, offer). Defeats replay of an old DELETED/OFFER event; does
    # not authenticate fresh forgeries (that needs a publisher key — #3061
    # residual). Enabled by default under #3061: each (chain, offer) pair has
    # a single publishing node, so per-key clock skew across hosts does not
    # apply; unparseable timestamps are never dropped.
    offer_event_stale_guard_enabled: bool = Field(default=True)
    offer_sync_max_bandwidth_kbps: int = Field(default=100)
    # Per-chain staleness overrides (JSON env var)
    offer_per_chain_staleness: dict[str, int] = Field(default_factory=dict)

    # v0.8.2: Offer subscription settings
    offer_subscription_enabled: bool = Field(default=True)
    offer_subscription_debounce_ms: int = Field(default=1000)
    offer_subscription_fallback_to_polling: bool = Field(default=True)
    offer_subscription_reconnect_delay_seconds: int = Field(default=5)
    offer_subscription_heartbeat_seconds: int = Field(default=20)
    # v0.8.2 §B20: Polling fallback thresholds
    subscription_silent_threshold_multiplier: int = Field(default=2)  # silent after 2x heartbeat
    subscription_max_reconnect_attempts: int = Field(default=3)
    subscription_reconnect_interval_seconds: int = Field(default=60)  # re-establish gossip every 60s
    # v0.8.2 §B18: Gossip backend config (mirrors blockchain-node gossip settings)
    gossip_backend: str = Field(default="broadcast")  # "broadcast" (Redis pub/sub) | "memory"
    # The fleet ships a credentialed REDIS_URL in blockchain-secrets.env; fall back to it
    # so these fields do not need TRADING_-prefixed duplicates of the same secret.
    gossip_broadcast_url: str = Field(default_factory=lambda: os.getenv("REDIS_URL", "redis://localhost:6379"))
    # v0.8.2 §B19: Lease tracker Redis URL (defaults to gossip_broadcast_url)
    lease_tracker_redis_url: str = Field(default_factory=lambda: os.getenv("REDIS_URL", "redis://localhost:6379"))
    # v0.8.2: Optional search index
    offer_search_index_enabled: bool = Field(default=False)
    offer_search_index_backend: str = Field(default="meilisearch")
    offer_search_index_url: str = Field(default="http://localhost:7700")
    # #2481: bound the in-memory fallback map. Entries also self-expire at
    # offer_cache_ttl_seconds (the OfferCache lifetime they mirror).
    offer_search_index_max_entries: int = Field(default=10000)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()


settings = get_settings()
