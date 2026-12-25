"""
Unified configuration for AITBC Coordinator API

Provides environment-based adapter selection and consolidated settings.
"""

import logging
import os
import platform
from decimal import Decimal
from typing import Annotated, Any

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from aitbc.config import BaseAITBCConfig
from aitbc.market.energy_pricing import DEFAULT_MAX_RATE_AGE_SECONDS
from aitbc.constants import DATA_DIR, KEYSTORE_DIR, LOG_DIR
from aitbc.utils.env import is_production
from aitbc_shared import DatabaseConfig as BaseDatabaseConfig


logger = logging.getLogger(__name__)


def _is_production() -> bool:
    """Check if running in a production environment."""
    return is_production()


class DatabaseConfig(BaseDatabaseConfig):
    """Database configuration for coordinator-api with extended pool settings."""

    db_filename: str = "coordinator.db"
    pool_recycle: int = 3600  # Recycle connections after 1 hour
    pool_timeout: int = 30  # Connection timeout in seconds


class RedisConfig(BaseSettings):
    """Redis configuration for state management."""

    url: str = Field(default="redis://localhost:6379/0", description="Redis connection URL")
    enabled: bool = Field(default=False, description="Enable Redis for state backing")
    max_connections: int = Field(default=10, description="Maximum Redis connections")
    socket_timeout: int = Field(default=5, description="Redis socket timeout in seconds")
    socket_connect_timeout: int = Field(default=5, description="Redis socket connect timeout")
    retry_on_timeout: bool = Field(default=True, description="Retry on Redis timeout")
    health_check_interval: int = Field(default=30, description="Health check interval in seconds")

    # ``env_prefix="REDIS_"`` (#2180): without it the nested model read bare
    # field names from the environment, so ``REDIS_ENABLED``/``REDIS_URL``
    # silently did nothing while the unrelated ``URL`` env var (the app's own
    # database URL) leaked into ``redis.url``.
    model_config = SettingsConfigDict(
        env_file=None, env_file_encoding="utf-8", case_sensitive=False, extra="allow", env_prefix="REDIS_"
    )


class Settings(BaseAITBCConfig):
    """Unified application settings with environment-based configuration."""

    model_config = SettingsConfigDict(env_file=None, env_file_encoding="utf-8", case_sensitive=False, extra="allow")

    # Override defaults for coordinator-api
    app_name: str = Field(default="AITBC Coordinator API", description="Application name")
    # code default only; the effective bind is pinned per host in the systemd unit. the containers run no firewall of their own, so a bind-all default is reachable by every other container on the bridge; accepted deviation tracked in docs/deployment/NETWORK_POLICY.md, not a safe fallback
    app_host: str = Field(default="0.0.0.0", description="Application host")
    port: int = Field(default=8203, description="Server port")
    environment: str = Field(default="development", description="Environment")
    fhe_enabled: bool | None = Field(
        default=None,
        description="Mount /v1/fhe/* endpoints and require a real FHE provider in production; default follows tenseal platform support (x86_64 only)",
    )
    fhe_allow_mock: bool | None = Field(
        default=None, description="Allow the plaintext MockFHEProvider; default is True in dev/test, False in production"
    )
    grant_quorum: float = Field(
        default=1.0,
        ge=0.0,
        description="Minimum total voting power a grant proposal must attract to resolve (#5057). "
        "Combined with the applicant self-vote refusal, any positive value forces participation beyond "
        "the applicant. Tune to the deployment's voting-power scale.",
    )

    @model_validator(mode="before")
    @classmethod
    def _resolve_environment(cls, data: dict[str, Any]) -> dict[str, Any]:
        """Keep Settings.environment in sync with the env vars is_production() reads."""
        if not data.get("environment"):
            env = os.getenv("ENVIRONMENT") or os.getenv("APP_ENV") or os.getenv("NODE_ENV")
            if env:
                data["environment"] = env.strip().lower()
        return data

    @model_validator(mode="after")
    def validate_fhe_allow_mock(self) -> "Settings":
        """Default FHE mock allowance from environment; warn if enabled in production."""
        if self.fhe_enabled is None:
            self.fhe_enabled = platform.machine() == "x86_64"
        if self.fhe_allow_mock is None:
            self.fhe_allow_mock = not _is_production()
        if _is_production() and self.fhe_allow_mock:
            logger.warning(
                "FHE_ALLOW_MOCK is enabled in production: the plaintext MockFHEProvider can be used. "
                "Do not run confidential FHE workloads with this configuration."
            )
        return self

    audit_log_dir: str = Field(default=str(LOG_DIR / "audit"), description="Audit log directory")
    key_storage_dir: str = Field(default=str(KEYSTORE_DIR / "confidential"), description="Key storage directory")
    media_storage_dir: str = Field(default=str(DATA_DIR / "media"), description="Media upload storage directory")
    max_media_upload_bytes: int = Field(default=100 * 1024 * 1024, description="Maximum media upload size in bytes")
    media_storage_max_bytes: int = Field(default=10 * 1024**3, description="Global media storage quota in bytes (#1752)")
    media_storage_max_files: int = Field(default=10_000, description="Global media blob count cap (#1752)")
    media_storage_ttl_seconds: int = Field(default=30 * 24 * 3600, description="Media blob lifetime before GC (#1752)")
    media_download_public_base_url: str | None = Field(
        default=None,
        description=(
            "Operator-routed base URL for miner-facing media download links (#5299). "
            "When set (or MEDIA_DOWNLOAD_PUBLIC_BASE_URL), replaces request.base_url so "
            "workers receive a mesh-routable host instead of loopback/LAN."
        ),
    )
    max_request_body_bytes: int = Field(
        default=5 * 1024 * 1024,
        description="App-level request body cap matching the nginx API bound (defense-in-depth, #1234)",
    )
    max_request_body_exempt_prefixes: str = Field(
        default="/v1/media/",
        description="Comma-separated path prefixes exempt from the body cap (own size governance applies)",
    )
    max_request_body_exempt_max_bytes: int = Field(
        default=128 * 1024 * 1024,
        description=(
            "Envelope Content-Length ceiling for body-cap-exempt prefixes (#3907): "
            "bounds the whole request body, not just the per-file upload cap"
        ),
    )

    # Database
    database: DatabaseConfig = Field(default_factory=DatabaseConfig, description="Database configuration")
    redis: RedisConfig = Field(default_factory=RedisConfig, description="Redis configuration")
    db_echo: bool = Field(default=False, description="Enable SQLAlchemy query echo")
    db_pool_pre_ping: bool = Field(default=True, description="Enable connection pool pre-ping")
    db_pool_size: int = Field(default=10, description="Database connection pool size")
    db_max_overflow: int = Field(default=20, description="Database connection pool max overflow")
    db_pool_recycle: int = Field(default=3600, description="Database connection pool recycle time in seconds")

    # API Keys.
    #
    # Both `MINER_API_KEYS=["k1","k2"]` (JSON array, the documented canonical
    # form) and `MINER_API_KEYS=k1,k2` (comma-separated) parse — see
    # `parse_api_keys` below. NoDecode is what lets that validator see the raw
    # environment string: without it pydantic-settings JSON-decodes any
    # complex-typed variable inside EnvSettingsSource *before* validators run
    # and raises SettingsError on the comma-separated form, so a plain
    # `MINER_API_KEYS=key-one,key-two` took coordinator-api's startup down with
    # it (V23-68b).
    client_api_keys: Annotated[list[str], NoDecode] = []
    miner_api_keys: Annotated[list[str], NoDecode] = []
    admin_api_keys: Annotated[list[str], NoDecode] = []

    # Dedicated key for coordinator -> chain RPC calls (X-Api-Key). An admin key
    # used here is replayable against every admin surface on the coordinator, so
    # CHAIN_RPC_API_KEY should be a separate credential that only the chain RPC
    # accepts. Empty falls back to admin_api_keys[0] with a warning for backward
    # compatibility — set it in production.
    chain_rpc_api_key: str = ""

    @field_validator("client_api_keys", "miner_api_keys", "admin_api_keys", mode="before")
    @classmethod
    def parse_api_keys(cls, v: str | list[str]) -> list[str]:
        import json

        if isinstance(v, str):
            try:
                parsed = json.loads(v)
                if isinstance(parsed, list):
                    return parsed
            except (json.JSONDecodeError, TypeError):
                pass
            # Fall back to comma-separated
            return [k.strip() for k in v.split(",") if k.strip()]
        return v

    @field_validator("client_api_keys", "miner_api_keys", "admin_api_keys")
    @classmethod
    def validate_api_keys(cls, v: list[str]) -> list[str]:
        # Allow empty API keys in development/test environments
        if not _is_production() and not v:
            return v
        if not v:
            raise ValueError("API keys cannot be empty in production")
        for key in v:
            if not key or key.startswith("$") or key == "your_api_key_here":
                raise ValueError("API keys must be set to valid values")
            if len(key) < 16:
                raise ValueError("API keys must be at least 16 characters long")
        return v

    # Security - using inherited secret_key and jwt_secret from BaseAITBCConfig
    jwt_secret: str = ""  # Override None default from base; must be set via env in production
    # #3078: hmac_secret removed — documented as internal-service auth material
    # but no verifier/signer/middleware ever consumed it.
    # Comma-separated list of wallet addresses authorized as admin users.
    # Addresses must match the canonical lower-case form used in signatures.
    admin_wallet_addresses: str = ""

    @field_validator("jwt_secret")
    @classmethod
    def _validate_jwt_secret(cls, v: str) -> str:
        """Validate jwt_secret is set and not a known default in production."""
        if _is_production():
            if not v:
                raise ValueError("JWT secret must be set in production")
            if v in ("change-me-in-production", "change-this-secret-key-in-production", "your_secret_here"):
                raise ValueError("JWT_SECRET must be changed from default value")
            if len(v) < 32:
                raise ValueError("JWT_SECRET must be at least 32 characters long in production")
        return v

    @field_validator("admin_wallet_addresses")
    @classmethod
    def _validate_admin_wallet_addresses(cls, v: str) -> str:
        """Warn when the admin allowlist is empty in production."""
        if _is_production() and not v:
            logger.warning("admin router configured with no admin wallets; all admin routes will 403")
        return v

    # CORS - override inherited allow_origins with coordinator-api specific defaults
    allow_origins: list[str] = Field(
        default=[
            "http://localhost:8203",  # Coordinator API
            "http://localhost:8202",  # Blockchain Node RPC
            "http://localhost:8106",  # Exchange API
            "http://localhost:8101",  # GPU service
            "http://localhost:8102",  # Market
            "http://localhost:8103",  # Edge
            "http://localhost:8104",  # Trading
            "http://localhost:8105",  # Governance
            "http://localhost:8107",  # Agent Coordinator
            "http://localhost:8108",  # Wallet
        ],
        description="CORS allowed origins",
    )

    @field_validator("allow_origins")
    @classmethod
    def validate_cors_origins(cls, v: list[str]) -> list[str]:
        # V23-32a: main.py installs CORS via aitbc.middleware.setup_cors, which refuses
        # "*" with credentials; the parallel core/middleware.py that used to bypass that
        # guard was dead code and was deleted (#3076). Reject "*" here anyway: ALLOW_ORIGINS
        # is settable from the environment, and a wildcard origin echoed with credentials is
        # a security risk in browsers even through the guarded path's opt-in. (#3076)
        if "*" in v:
            raise ValueError(
                "CORS allow_origins cannot contain '*': coordinator-api sends credentials, and "
                "wildcard-with-credentials lets any site make authenticated requests on a "
                "user's behalf. List the origins explicitly."
            )
        if _is_production():
            localhost_origins = [origin for origin in v if "localhost" in origin or "127.0.0.1" in origin]
            if localhost_origins:
                raise ValueError(f"CORS cannot allow localhost origins in production: {localhost_origins}")
        return v

    # Job Configuration
    job_ttl_seconds: int = Field(default=900, description="Job TTL in seconds")
    heartbeat_interval_seconds: int = Field(default=10, description="Heartbeat interval in seconds")
    heartbeat_timeout_seconds: int = Field(default=30, description="Heartbeat timeout in seconds")

    # Configurable Rate Limits (per minute) - extending inherited rate limiting
    rate_limit_jobs_submit: str = Field(default="100/minute", description="Rate limit for job submission")
    rate_limit_miner_register: str = Field(default="30/minute", description="Rate limit for miner registration")
    rate_limit_miner_heartbeat: str = Field(default="60/minute", description="Rate limit for miner heartbeat")
    rate_limit_admin_stats: str = Field(default="20/minute", description="Rate limit for admin stats")
    rate_limit_market_list: str = Field(
        default="100/minute",
        description="Rate limit for market list",
        validation_alias="RATE_LIMIT_MARKET_LIST",
    )
    rate_limit_market_stats: str = Field(
        default="50/minute",
        description="Rate limit for market stats",
        validation_alias="RATE_LIMIT_MARKET_STATS",
    )
    rate_limit_market_bid: str = Field(
        default="30/minute",
        description="Rate limit for market bid",
        validation_alias="RATE_LIMIT_MARKET_BID",
    )
    rate_limit_exchange_payment: str = Field(default="20/minute", description="Rate limit for exchange payment")

    # #3856: the lazy MarketDataCollector singleton behind
    # GET /market/pricing/{model} spawns ~10 background asyncio loops plus a
    # localhost WebSocket server on first use — for the process lifetime.
    # Default off so an unauthenticated request cannot grow the footprint;
    # operators opt in via MARKET_DATA_COLLECTOR_ENABLED=true. When off the
    # endpoint still answers, just without market_analysis.
    market_data_collector_enabled: bool = Field(
        default=False,
        description="Enable the market data collector loops behind pricing market_analysis (spawns ~10 loops + localhost WebSocket server)",
    )

    # ETH treasury address that receives exchange deposits. Empty/unset (or the
    # zero address) means the deposit flow is not configured — create-payment
    # refuses with 501 rather than handing out a burn address (#2709).
    exchange_deposit_address: str = Field(default="", description="ETH treasury address for exchange deposits")

    # Receipt Signing
    receipt_signing_key_hex: str | None = None
    receipt_attestation_key_hex: str | None = None

    # Logging - using inherited log_level and log_format from BaseAITBCConfig
    log_format: str = Field(default="json", description="Log format (json or text)")

    # Mempool
    mempool_backend: str = Field(default="database", description="Mempool backend (database, memory)")

    # Blockchain RPC
    blockchain_rpc_url: str = Field(default="http://localhost:8202", description="Blockchain RPC URL")
    # #5191: the market service is the authority for a hosted rental's hire
    # end — the escrow refund relay consults it before refunding a
    # market-bound escrow, because the mirror job's capped expires_at cannot
    # carry the hire length. Same default the market binds (MARKET_BIND_PORT).
    market_api_url: str = Field(default="http://localhost:8102", description="Market service base URL")
    # Settle margin added to the market-recorded hire end before a market-bound
    # escrow becomes refundable through the relay: the market sweeper settles
    # at the hire end and must never race a relayed refund at the boundary.
    # Matches the one-day slack the booking flow itself designs for.
    rental_settle_margin_seconds: int = Field(
        default=86400, description="Margin after a rental's hire end before relay refunds open"
    )
    # AI engine upstream for the /v1/multi-modal-rl proxy (#2712). Same env
    # name/default as AI_SERVICE_URL used by the portfolio aggregator.
    ai_service_url: str = Field(default="http://localhost:8005", description="AI engine service URL")
    # #3753: the engine on :8005 is the aitbc_ai job service; its proxy keys
    # (AITBC_AI_PROXY_KEYS engine-side) let this credential assert the
    # end-user client_id. Sent as Authorization: Bearer on every upstream call.
    ai_engine_api_key: str = Field(default="", description="Bearer key for the AI engine job service")
    blockchain_rpc_api_key: str = Field(default="", description="API key for blockchain RPC escrow endpoints")
    # Dedicated settlement credential for the chain's escrow release/refund
    # routes (#1917): the node requires it as X-Settlement-Key IN ADDITION to
    # the shared BLOCKCHAIN_RPC_API_KEY (X-API-Key). Same env name as the
    # node's BLOCKCHAIN_RPC_SETTLEMENT_API_KEY so one value configures both.
    blockchain_rpc_settlement_api_key: str = Field(
        default="", description="Settlement API key (X-Settlement-Key) for chain escrow release/refund routes"
    )
    # Server-side password used to encrypt agent wallets at rest. Must be set in production.
    wallet_encryption_password: str = ""

    # EVM energy pricing oracle (used to build fixed-duration GPU rental quotes)
    eth_rpc_url: str | None = Field(default=None, description="Ethereum JSON-RPC URL for energy oracle reads")
    energy_pricing_contract_address: str | None = Field(default=None, description="IEnergyPricing contract address")
    energy_pricing_chain_id: int = Field(default=1, description="EVM chain ID for energy oracle reads")
    native_energy_pricing: bool = Field(
        default=False, description="Use coordinator-native tables instead of EVM for energy inputs"
    )
    energy_quote_lifetime_seconds: int = Field(default=300, description="Default energy quote lifetime")
    energy_max_rate_age_seconds: int = Field(
        default=DEFAULT_MAX_RATE_AGE_SECONDS, description="Maximum age of an energy rate observation"
    )
    # Plausibility band for POST /market/native-energy/rate (SD-7: the row sat at the stub value 1 for
    # nine days in Sep/Oct 2026 and nothing refused it). Bounds are AIT per EUR around the ~4.0
    # operating point — wide enough for real market moves, tight enough to reject stub/zero/scale
    # slips. A wrong-but-plausible value still passes; staleness is the alert rule's job.
    # The upper bound must stay under ~9.22 AIT/EUR: ait_per_eur_scaled is an int64 column holding
    # rate*1e18, so a rate above ~9.223 cannot be stored (the POST would 500 on insert).
    energy_rate_min_ait_per_eur: Decimal = Field(
        default=Decimal("0.5"), description="Minimum plausible native AIT/EUR rate accepted by the rate POST"
    )
    energy_rate_max_ait_per_eur: Decimal = Field(
        default=Decimal("8"), description="Maximum plausible native AIT/EUR rate accepted by the rate POST"
    )
    # Plausibility band for POST /market/native-energy/profile (#2820): the
    # profile's EUR/kWh is miner-writable and feeds the protected-funding
    # floor — same treatment as the global rate band. tbp_watts is bounded
    # by the pricing library's MAX_TBP_WATTS instead of a second knob.
    energy_eur_per_kwh_min: Decimal = Field(
        default=Decimal("0.01"), description="Minimum plausible EUR/kWh accepted by the profile POST"
    )
    energy_eur_per_kwh_max: Decimal = Field(
        default=Decimal("2.0"), description="Maximum plausible EUR/kWh accepted by the profile POST"
    )
    energy_quote_domain: str = Field(default="aitbc.energy.quote.v1", description="Energy quote EIP-712/signing domain")
    native_chain_id: str = Field(default="", description="Native chain ID for quote binding; derived from CHAIN_ID when unset")

    # Operator key used to sign EnergyQuote payloads returned by the market.
    # Stored as SecretStr so it cannot leak through repr/logs. When unset, the
    # coordinator returns unsigned quotes (legacy behaviour) and the CLI must
    # refuse to fund them.
    energy_operator_key: SecretStr | None = Field(
        default=None, description="Operator private key (hex) used to sign energy quotes"
    )
    energy_operator_address: str | None = Field(default=None, description="Operator address (0x...) that signs energy quotes")

    # EVM contracts used for protected GPU rentals. Required for the EVM
    # settlement rail; the native rail only needs the energy pricing contract.
    energy_rental_contract_address: str | None = Field(default=None, description="AIPowerRental contract address")
    energy_escrow_contract_address: str | None = Field(default=None, description="EscrowService contract address")
    energy_token_contract_address: str | None = Field(default=None, description="ERC-20 AITBC token contract address")

    @field_validator("blockchain_rpc_url")
    @classmethod
    def validate_blockchain_rpc_url(cls, v: str) -> str:
        if "localhost" in v or "127.0.0.1" in v:
            if _is_production() and os.getenv("ALLOW_LOCAL_BLOCKCHAIN_RPC", "").strip().lower() not in (
                "1",
                "true",
                "yes",
                "on",
            ):
                raise ValueError("BLOCKCHAIN_RPC_URL cannot be localhost in production")
        return v

    # Test Configuration
    test_mode: bool = Field(default=False, description="Test mode")

    # Feature Flags
    debug: bool = Field(default=False, description="Debug mode for development features")
    enable_orchestration_simulation: bool = Field(default=False, description="Enable simulated AI agent workflow execution")
    auth_enabled: bool = Field(default=True, description="Enforce route-level authentication middleware")

    # Agent-economics operator (hub) used to sign agent-stake/bounty chain calls.
    agent_economics_operator_key: str = Field(default="", description="Agent economics operator private key (hex, env)")
    agent_economics_operator_address: str = Field(default="", description="Agent economics operator address (0x...)")

    @field_validator("debug", mode="before")
    @classmethod
    def _parse_bool_env(cls, v: Any) -> bool:
        """Parse boolean-ish env values (true/1/yes vs false/0/no/release)."""
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            lowered = v.strip().lower()
            if lowered in ("true", "1", "yes", "on"):
                return True
            if lowered in ("false", "0", "no", "off", "release"):
                return False
        return bool(v)

    @field_validator("enable_orchestration_simulation")
    @classmethod
    def validate_mock_flags(cls, v: bool) -> bool:
        if v and _is_production():
            raise ValueError("Mock endpoints cannot be enabled in production")
        return v

    @model_validator(mode="after")
    def validate_debug_not_in_production(self) -> "Settings":
        """Fail fast if DEBUG is enabled in a production environment."""
        if _is_production() and self.debug:
            raise ValueError("DEBUG cannot be enabled in production")
        return self

    @model_validator(mode="after")
    def validate_service_keys_are_not_hub_credentials(self) -> "Settings":
        """A service credential must not also be a hub credential (V23-68c).

        On the deployed host, `MINER_API_KEY` in the miner's environment held the same value as
        `COORDINATOR_API_KEY` — the key published in the world-readable bootstrap file — so the
        published key was a working miner credential and nothing in the system said so. The two
        keys grant different authority (V23-68), and a deployment that sets them to one value
        has no boundary left between them, so this raises rather than warns.

        Checked in every environment, not just production: the reuse is wrong wherever it
        happens.
        """
        hub_credentials = {
            value for value in (os.getenv("COORDINATOR_API_KEY"), os.getenv("SECRET_KEY"), self.secret_key) if value
        }

        for field_name in ("client_api_keys", "miner_api_keys", "admin_api_keys"):
            if hub_credentials & set(getattr(self, field_name)):
                raise ValueError(
                    f"{field_name.upper()} reuses COORDINATOR_API_KEY or SECRET_KEY. Those are hub "
                    "credentials with wider authority, and COORDINATOR_API_KEY has been published; "
                    "generate a separate key for this role."
                )

        return self


settings = Settings()

# Enable test mode if environment variable is set
if os.getenv("TEST_MODE") == "true":
    settings.test_mode = True


def validate_critical_environment_variables() -> None:
    """Validate critical environment variables at startup."""
    # An empty miner list is only *validated* in production, so on a development-flagged
    # deployment it passes silently and then answers 401 to every miner. Say so at startup,
    # where an operator restarting the service will actually see it (V23-68c).
    if not settings.miner_api_keys:
        from aitbc.aitbc_logging import get_logger

        get_logger(__name__).warning(
            "MINER_API_KEYS is empty: every X-Api-Key request to the miner, settlement and "
            "market routers will be refused. Set it in /etc/aitbc/aitbc-coordinator-api.env "
            "(JSON array form) — see docs/development/6_api-authentication.md."
        )


# Note: Secret validation moved to application startup (create_app() or main entry point)
# to allow importing config without production .env files during testing
