"""Configuration settings for blockchain event bridge (v0.10.7 §B5).

Subclasses ``aitbc_shared.core.config.ServiceSettings`` to inherit common
service fields (service_name, app_env, debug, log_level, database, api_prefix,
enable_metrics, enable_health_check) while adding blockchain event bridge
specific fields.
"""

import os

from aitbc.constants import BLOCKCHAIN_RPC_URL
from aitbc.utils.env import is_production
from aitbc_shared.core.config import ServiceSettings
from pydantic import Field, field_validator
from pydantic_settings import SettingsConfigDict


class Settings(ServiceSettings):
    """Configuration settings for the blockchain event bridge."""

    # Service configuration
    app_name: str = "Blockchain Event Bridge"
    # bind_host/bind_port kept for backward compat; ServiceSettings provides app_host/app_port
    bind_host: str = Field(default="127.0.0.1")
    bind_port: int = Field(default=8204)

    # Blockchain RPC
    blockchain_rpc_url: str = Field(default=BLOCKCHAIN_RPC_URL)

    # Gossip broker
    gossip_backend: str = Field(default="memory")  # memory, broadcast, redis
    gossip_broadcast_url: str | None = Field(default=None)

    # Block events are published on the chain-scoped topic "blocks.<chain_id>"
    # (aitbc_chain/consensus/poa.py). Reads CHAIN_ID from the environment, which
    # the unit already receives via /etc/aitbc/blockchain.env. Empty falls back
    # to the legacy global topic, matching chain_sync.py.
    chain_id: str = Field(default="")

    # How many gossip heights a block must sit behind the highest height
    # seen before its transactions trigger actions (#3749). The chain
    # re-publishes a height on PBFT re-seal/retry rounds, so acting on the
    # first delivery fires coordinator calls for blocks that may be
    # replaced; the contract subscriber uses the same 12-block window.
    # 0 restores act-on-first-delivery (dedup still applies).
    block_finality_depth: int = Field(default=12, ge=0)

    # Coordinator API
    coordinator_api_url: str = Field(default="http://localhost:8203")
    coordinator_api_key: str | None = Field(default=None)

    # Event subscription filters
    subscribe_blocks: bool = Field(default=True)
    # CE-009: the gossip "transactions" topic is PUBLIC_GOSSIP_TOPICS —
    # unauthenticated, so forged events would reach the coordinator/agent
    # action handlers with the bridge's service bearer (confused deputy).
    # Transaction data still reaches handlers via authenticated block
    # events, so the public subscription stays off unless explicitly
    # re-enabled for a future authenticated variant.
    subscribe_transactions: bool = Field(default=False)
    subscribe_contracts: bool = Field(default=False)  # Phase 2

    # Smart contract addresses (Phase 2)
    agent_staking_address: str | None = Field(default=None)
    performance_verifier_address: str | None = Field(default=None)
    market_address: str | None = Field(default=None)
    bounty_address: str | None = Field(default=None)
    bridge_address: str | None = Field(default=None)

    # Action handler enable/disable flags
    enable_agent_daemon_trigger: bool = Field(default=True)
    enable_coordinator_api_trigger: bool = Field(default=True)
    enable_market_trigger: bool = Field(default=True)

    # Polling interval for contract event subscriber sleep
    polling_interval_seconds: int = Field(default=60)

    # Gossip resilience (#3750): a subscription that delivers nothing for
    # this long is resubscribed — a mesh leg whose Redis backend ended waits
    # on its queue forever without raising, so errors alone never fire.
    gossip_idle_timeout_seconds: float = Field(default=300.0, gt=0)
    # /health reports unhealthy when no block event has arrived for this
    # long while the block subscriber is enabled.
    block_event_stale_seconds: float = Field(default=300.0, gt=0)

    @field_validator("blockchain_rpc_url")
    @classmethod
    def validate_blockchain_rpc_url(cls, v: str) -> str:
        if "localhost" in v or "127.0.0.1" in v:
            if is_production() and os.getenv("ALLOW_LOCAL_BLOCKCHAIN_RPC", "").strip().lower() not in (
                "1",
                "true",
                "yes",
                "on",
            ):
                raise ValueError("BLOCKCHAIN_RPC_URL cannot be localhost in production")
        return v

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


settings = Settings()
