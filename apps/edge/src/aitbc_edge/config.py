"""Configuration for Edge API Service"""

import os
import socket
from decimal import Decimal

from pydantic import AliasChoices, Field
from pydantic_settings import SettingsConfigDict

from aitbc_shared import DatabaseConfig, ServiceSettings


class EdgeDatabaseConfig(DatabaseConfig):
    """Database configuration for edge service."""

    db_filename: str = "aitbc_edge.db"


class Settings(ServiceSettings):
    """Edge API settings"""

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=False, extra="ignore")

    # Override defaults for edge service
    service_name: str = "aitbc-edge"
    # Bind address only. This used to default to 0.0.0.0 AND double as the address
    # advertised to /rpc/edge/register, so the service published itself at the
    # meaningless "http://0.0.0.0:8111". The advertised address is now separate --
    # see _register_edge_node_on_blockchain() in main.py. Override with APP_HOST.
    app_host: str = "127.0.0.1"
    app_port: int = 8111
    api_prefix: str = "/v1"

    # Database — uses shared adapter logic with edge-specific filename.
    #
    # #3271: DatabaseConfig now has env_prefix="DATABASE_", so the pair that
    # works is DATABASE_ADAPTER + DATABASE_URL (the URL must match the
    # adapter's base scheme; driver qualifiers like +asyncpg are kept).
    # The old bare names URL/ADAPTER and any CWD .env no longer apply —
    # setting URL=... silently did nothing before and now does nothing
    # either, but for a different reason. For alembic against a scratch
    # copy: DATABASE_ADAPTER=sqlite DATABASE_URL=sqlite:///path/copy.db
    # alembic upgrade head (see apps/edge/alembic/env.py).
    database: EdgeDatabaseConfig = Field(default_factory=EdgeDatabaseConfig)

    # Blockchain node RPC settings
    blockchain_rpc_host: str = "localhost"
    blockchain_rpc_port: int = 8202
    blockchain_rpc_api_key: str | None = Field(default=None, alias="BLOCKCHAIN_RPC_API_KEY")

    # GPU service settings
    gpu_service_host: str = "localhost"
    gpu_service_port: int = 8101
    edge_gpu_miner_id: str = ""
    # API key presented to the gpu service as X-Api-Key (#2238). Its
    # APIKeyAuthenticator gates state-changing endpoints (edge-gpu scan,
    # gpu queue) whenever auth_enabled=true and a key is configured —
    # the service default. GPU_SERVICE_API_KEY is the edge-specific name;
    # GPU_API_KEY is the same variable aitbc-gpu reads, so a shared env
    # file or a copied value authenticates edge -> gpu with no extra key.
    gpu_service_api_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices("GPU_SERVICE_API_KEY", "GPU_API_KEY"),
    )

    # v0.6.6: Market integration — edge advertises capabilities to market
    market_url: str = Field(
        default="http://localhost:8102",
        validation_alias="MARKET_URL",
    )
    # #3733: X-Api-Key presented to the market on service calls. The
    # operator-tier key satisfies both the route's require_market_api_key
    # and the advertisement's operator identity (no wallet signature
    # needed); the user-tier key still requires EDGE_WALLET_PRIVATE_KEY +
    # CHAIN_ID for the route-bound signature.
    market_api_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices("MARKET_OPERATOR_API_KEY", "MARKET_API_KEY"),
    )

    # #3078: agent_coordinator_url / agent_heartbeat_interval_seconds removed —
    # the coordinator heartbeat POSTed to /agents/heartbeat, a route that
    # does not exist (coordinator serves /agents/{id}/heartbeat), so edge
    # presence reporting was illusory. Edge presence is reported on-chain
    # via /rpc/edge/register instead.

    # v0.6.6: Payment verification (v0.10.1: enabled by default for end-to-end flow)
    require_payment_verification: bool = True
    edge_escrow_provider_wallet: str | None = None
    edge_min_escrow_ait: Decimal | None = Field(default=None, gt=0, max_digits=20, decimal_places=8, allow_inf_nan=False)

    # v0.10.2: background compute worker settings
    edge_worker_enabled: bool = True
    edge_worker_poll_interval: int = 5
    # #3735: bound the per-poll queue read — the worker used to load every
    # queued row into memory on each poll.
    edge_worker_batch_size: int = Field(default=100, ge=1)
    edge_worker_executor: str = "stub"  # stub or ollama
    ollama_url: str = "http://localhost:11434"
    island_id: str = "default"

    # All /v1 routes require a fleet JWT (aitbc.auth AuthDep) since #1205 —
    # JWT_SECRET arrives via /etc/aitbc/blockchain-secrets.env in the unit.
    # cors_origins retained for cross-origin requests
    cors_origins: list[str] = ["http://localhost:3000", "http://localhost:8080"]


settings = Settings()


def advertised_endpoint() -> str:
    """Base URL this node advertises to peers (market edge-advertise and
    /rpc/edge/register).

    ``EDGE_PUBLIC_URL`` is the externally reachable form — e.g.
    ``https://edge.example.net`` when a TLS reverse proxy fronts the
    loopback-bound service. Without it we fall back to
    ``http://<EDGE_ADVERTISE_HOST|hostname>:<app_port>``, which is only
    correct when that port is directly reachable (#3733).
    """
    public = os.getenv("EDGE_PUBLIC_URL")
    if public:
        return public.rstrip("/")
    host = os.getenv("EDGE_ADVERTISE_HOST") or socket.gethostname()
    return f"http://{host}:{settings.app_port}"
