"""
Configuration Management for AITBC Agent Coordinator
"""

import os
from aitbc.constants import BLOCKCHAIN_RPC_URL
from typing import Any

from pydantic import Field, field_validator

__all__ = ["validated_cors_origins", "Settings", "settings", "Environment", "LogLevel", "ConfigConstants", "EnvironmentConfig"]

try:
    from pydantic_settings import SettingsConfigDict
except ImportError:
    SettingsConfigDict = None  # type: ignore[misc,assignment]
from enum import StrEnum

from aitbc_shared import DatabaseConfig, ServiceSettings

from .version import service_version


def validated_cors_origins(origins: list[str]) -> list[str]:
    """Validate CORS origins - wildcard not allowed when credentials enabled."""
    if "*" in origins:
        raise ValueError("Wildcard CORS origins are not allowed when credentials are enabled")
    return origins


class Environment(StrEnum):
    """Environment types"""

    DEVELOPMENT = "development"
    TESTING = "testing"
    STAGING = "staging"
    PRODUCTION = "production"


class LogLevel(StrEnum):
    """Log levels"""

    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class Settings(ServiceSettings):
    """Application settings"""

    if SettingsConfigDict is not None:
        model_config = SettingsConfigDict(
            env_file=".env",
            env_file_encoding="utf-8",
            case_sensitive=False,
            extra="ignore",
        )

    # Application settings
    app_name: str = "AITBC Agent Coordinator"
    app_version: str = service_version()
    environment: Environment = Environment.DEVELOPMENT
    debug: bool = False

    # Server settings (standardized: AGENT_COORDINATOR_BIND_HOST/PORT, fallback to HOST/PORT for backward compatibility)
    # code default only; the effective bind is pinned per host in the systemd unit. the containers run no firewall of their own, so a bind-all default is reachable by every other container on the bridge; accepted deviation tracked in docs/deployment/NETWORK_POLICY.md, not a safe fallback
    host: str = os.getenv("AGENT_COORDINATOR_BIND_HOST", os.getenv("HOST", "0.0.0.0"))
    port: int = int(os.getenv("AGENT_COORDINATOR_BIND_PORT", os.getenv("PORT", "8107")))

    # Redis settings
    redis_url: str = os.getenv("REDIS_URL", "redis://localhost:6379/1")
    redis_max_connections: int = int(os.getenv("REDIS_MAX_CONNECTIONS", "10"))
    redis_timeout: int = int(os.getenv("REDIS_TIMEOUT", "5"))

    # Database settings — uses shared DatabaseConfig
    database: DatabaseConfig = Field(
        default_factory=lambda: DatabaseConfig(adapter="sqlite", db_filename="agent_coordinator.db")
    )

    @property
    def database_url(self) -> str | None:
        """Backward-compatible property: returns the effective database URL."""
        return self.database.effective_url

    # Agent registry settings
    heartbeat_interval: int = 30  # seconds
    max_heartbeat_age: int = 120  # seconds
    cleanup_interval: int = 60  # seconds
    agent_ttl: int = 86400  # 24 hours in seconds

    # Load balancer settings
    default_strategy: str = "least_connections"
    max_task_queue_size: int = 10000
    task_timeout: int = 300  # 5 minutes

    # Task distribution bounds (#3470): the priority queues, the in-flight
    # delivery workers, and the per-delivery HTTP deadline/response cap.
    task_queue_max_depth: int = int(os.getenv("TASK_QUEUE_MAX_DEPTH", "256"))
    task_distribution_concurrency: int = int(os.getenv("TASK_DISTRIBUTION_CONCURRENCY", "8"))
    task_delivery_timeout_seconds: float = float(os.getenv("TASK_DELIVERY_TIMEOUT_SECONDS", "10"))
    task_delivery_max_response_bytes: int = int(os.getenv("TASK_DELIVERY_MAX_RESPONSE_BYTES", "65536"))

    # Communication settings
    message_ttl: int = 300  # 5 minutes
    max_message_size: int = 1024 * 1024  # 1MB
    connection_timeout: int = 30

    # Security settings
    secret_key: str = os.getenv("SECRET_KEY", "")  # Required field
    # #3078: ALLOWED_HOSTS was parsed but never enforced — now wired to
    # TrustedHostMiddleware in main.py. Kept as a raw comma-separated string:
    # pydantic-settings JSON-decodes list fields from env, so a plain
    # "a,b" value would crash settings load; allowed_hosts_list parses it.
    allowed_hosts: str = os.getenv("ALLOWED_HOSTS", "*")
    # #3418: same pydantic-settings JSON-decode trap as allowed_hosts (#3078)
    # and island_members below — a list-typed field makes Settings() raise
    # SettingsError on a plain "a,b" env value. Kept as raw comma-separated
    # strings; cors_origins_list / island_members_list parse them.
    cors_origins: str = os.getenv(
        "CORS_ORIGINS",
        # Legacy ports 8001/8011/8016 removed: 8001 was Exchange (now 8106) and
        # 8010-8016 were the pre-migration service block (now 8101-8108). The
        # same stale list was remediated in coordinator-api in v0.10.9; this
        # copy was missed. Nothing binds them today, so trusting them as
        # origins only grants standing access to whatever binds them next.
        "http://localhost:8107,http://127.0.0.1:8107",
    )

    # Monitoring settings
    enable_metrics: bool = True
    metrics_port: int = 9002
    health_check_interval: int = 30

    # Logging settings
    log_level: LogLevel = LogLevel.INFO
    log_format: str = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    log_file: str | None = None

    # Performance settings
    max_concurrent_tasks: int = 100
    task_batch_size: int = 10
    load_balancer_cache_size: int = 1000

    # Blockchain integration (v0.6.5)
    blockchain_rpc_url: str = os.getenv("BLOCKCHAIN_RPC_URL", BLOCKCHAIN_RPC_URL)
    blockchain_rpc_api_key: str = os.getenv("BLOCKCHAIN_RPC_API_KEY", "")
    # Dedicated settlement credential for the chain's escrow release/refund
    # routes (#1917) — sent as X-Settlement-Key in addition to X-API-Key.
    blockchain_rpc_settlement_api_key: str = os.getenv("BLOCKCHAIN_RPC_SETTLEMENT_API_KEY", "")
    default_chain_id: str = os.getenv("DEFAULT_CHAIN_ID", "ait-hub")
    default_island_id: str = os.getenv("DEFAULT_ISLAND_ID", "")

    # Task payment escrow (v0.6.5)
    task_payment_escrow_enabled: bool = False
    # not-money: a duration in seconds; only the escrow it guards is money
    task_payment_timeout_seconds: float = 3600.0
    # #3080 (HIGH-4): floor on a buyer-chosen escrow timeout. A near-zero
    # timeout lets the expire sweep refund the lock before the provider can
    # finish — free work for the buyer. 15 minutes covers the bounded
    # whisper/ffmpeg/ollama task paths plus attest+release latency.
    # not-money: a duration in seconds; only the escrow it guards is money
    task_payment_min_timeout_seconds: float = float(os.getenv("TASK_PAYMENT_MIN_TIMEOUT_SECONDS", "900"))
    # not-money: a duration in seconds; interval between expire_stale() sweeps (0 disables)
    task_payment_sweep_seconds: float = float(os.getenv("TASK_PAYMENT_SWEEP_SECONDS", "60"))
    task_max_retries: int = 3

    # Orphaned atask escrow reconciler (#2998): PENDING/REJECTED escrow rows
    # whose on-chain lock landed anyway (ambiguous submit 502, lost persist).
    # The sweep point-reads the chain per candidate and refunds or adopts.
    task_payment_orphan_sweep_enabled: bool = os.getenv("TASK_PAYMENT_ORPHAN_SWEEP_ENABLED", "true").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    # not-money: a duration in seconds; interval between orphan reconcile passes (0 disables)
    task_payment_orphan_sweep_seconds: float = float(os.getenv("TASK_PAYMENT_ORPHAN_SWEEP_SECONDS", "300"))
    # not-money: a duration in seconds; minimum row age before the chain is probed
    task_payment_orphan_grace_seconds: float = float(os.getenv("TASK_PAYMENT_ORPHAN_GRACE_SECONDS", "900"))
    # not-money: max candidates per pass
    task_payment_orphan_sweep_batch_size: int = int(os.getenv("TASK_PAYMENT_ORPHAN_SWEEP_BATCH_SIZE", "25"))
    task_payment_orphan_sweep_dry_run: bool = os.getenv("TASK_PAYMENT_ORPHAN_SWEEP_DRY_RUN", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )

    # Terminal-settle reconciler (#3026): RELEASED/REFUNDED rows record the
    # terminal status at mempool admission; a settle tx evicted before
    # sealing leaves the row terminal while the on-chain escrow stays
    # locked. The sweep probes the settle hash past a grace horizon and
    # demotes proven-dead rows back to LOCKED for the normal settle paths.
    task_payment_terminal_sweep_enabled: bool = os.getenv("TASK_PAYMENT_TERMINAL_SWEEP_ENABLED", "true").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    # not-money: a duration in seconds; interval between terminal settle probe passes (0 disables)
    task_payment_terminal_sweep_seconds: float = float(os.getenv("TASK_PAYMENT_TERMINAL_SWEEP_SECONDS", "300"))
    # not-money: a duration in seconds; minimum settle age before the chain is probed (~chain demote horizon)
    task_payment_terminal_grace_seconds: float = float(os.getenv("TASK_PAYMENT_TERMINAL_GRACE_SECONDS", "900"))
    # not-money: max candidates per pass
    task_payment_terminal_sweep_batch_size: int = int(os.getenv("TASK_PAYMENT_TERMINAL_SWEEP_BATCH_SIZE", "25"))
    # not-money: max unproven escrow legs probed per expire-sweep pass (#3453)
    task_payment_reconcile_batch_size: int = int(os.getenv("TASK_PAYMENT_RECONCILE_BATCH_SIZE", "25"))
    task_payment_terminal_sweep_dry_run: bool = os.getenv("TASK_PAYMENT_TERMINAL_SWEEP_DRY_RUN", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )

    # Server-side attestation release (#3085): a LOCKED on-chain escrow whose
    # buyer sealed a software_job completion record is released by the expire
    # sweep itself — discovered by job id on-chain, independent of the
    # provider executor's volatile quote state. Runs inside the expire sweep
    # before expire_stale so an attested escrow can never converge to a
    # buyer refund.
    task_payment_attest_release_enabled: bool = os.getenv("TASK_PAYMENT_ATTEST_RELEASE_ENABLED", "true").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    # not-money: max non-expired LOCKED candidates probed per pass (expired
    # candidates are always all checked — they are about to be refunded)
    task_payment_attest_release_batch_size: int = int(os.getenv("TASK_PAYMENT_ATTEST_RELEASE_BATCH_SIZE", "25"))

    # Agent TTL (v0.6.5 — configurable, was hardcoded in agent_discovery.py)
    agent_heartbeat_timeout_seconds: int = 120
    agent_cleanup_interval_seconds: int = 60
    # #2367: seconds an INACTIVE (heartbeat-reaped) agent record is retained so
    # its identity binding keeps resolving for signed reads. Discovery and
    # task assignment already require ACTIVE, so retention grants read/auth
    # resolution only; expiry unregisters the agent entirely.
    agent_registry_retention_seconds: int = 7 * 24 * 3600

    # #3487: the /v1/ai surface (ai/advanced_ai + ai/realtime_learning) is
    # simulated — nothing consumes it, it reports fabricated accuracies and
    # answered errors as HTTP 200. Default off: the routes 404 until a real
    # implementation lands behind this flag.
    agent_ai_routes_enabled: bool = os.getenv("AGENT_AI_ROUTES_ENABLED", "false").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )

    # v0.10.8: trusted island members are no longer inferred from journalctl log lines.
    # Provide a comma-separated list via the ISLAND_MEMBERS env var (or leave empty).
    # #3418: str, not list[str] — pydantic-settings JSON-decodes complex env
    # fields, so "node1,node2" used to crash Settings() at import; the
    # island_members_list property parses the comma form.
    island_members: str = os.getenv("ISLAND_MEMBERS", "")

    # v2.0 phase A: agent-message envelope signatures
    # (docs/agent-coordinator/agent-signed-envelopes.md §5/§8). ``enforce`` is
    # the in-code default — #1846 (R11 audit F1) closed the advisory
    # anonymous-reachable hole: mutating/admin/message routes now require a
    # principal credential in advisory AND enforce (``advisory`` only
    # downgrades scope mismatches to log-and-allow). ``advisory``/``disabled``
    # remain as explicit env opt-downs for migration. WS agent_id binding is
    # enforced regardless of mode.
    agent_msg_signature_mode: str = os.getenv("AGENT_MSG_SIGNATURE_MODE", "enforce")
    # not-money: a duration in seconds; the envelope timestamp tolerance
    agent_msg_max_skew_seconds: int = int(os.getenv("AGENT_MSG_MAX_SKEW_SECONDS", "300"))

    @field_validator("agent_msg_signature_mode")
    @classmethod
    def _validate_agent_msg_signature_mode(cls, v: str) -> str:
        """AGENT_MSG_SIGNATURE_MODE is one of disabled|advisory|enforce."""
        mode = str(v).strip().lower()
        if mode not in ("disabled", "advisory", "enforce"):
            raise ValueError("AGENT_MSG_SIGNATURE_MODE must be disabled, advisory or enforce")
        return mode

    @field_validator("secret_key")
    @classmethod
    def _validate_secret_key(cls, v: str) -> str:
        """#3464: SECRET_KEY is optional — it is only consulted as a legacy
        shared-key credential under ``AITBC_ALLOW_LEGACY_SHARED_KEYS``
        (#1855), so requiring it forced every deployment to carry a
        cluster-wide secret this service never uses. Still reject the
        shipped placeholder so a copied default can never authenticate.
        """
        if v == "default_secret_key_change_in_production":
            raise ValueError("SECRET_KEY must be changed from default value")
        return v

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

    if SettingsConfigDict is None:

        class Config:
            env_file = ".env"
            env_file_encoding = "utf-8"
            case_sensitive = False

    @property
    def allowed_hosts_list(self) -> list[str]:
        """ALLOWED_HOSTS as a list for TrustedHostMiddleware (#3078)."""
        return [h.strip() for h in self.allowed_hosts.split(",") if h.strip()]

    @property
    def cors_origins_list(self) -> list[str]:
        """CORS_ORIGINS as a list for setup_cors (#3418)."""
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def island_members_list(self) -> list[str]:
        """ISLAND_MEMBERS as a list for the automatic-approval trust set (#3418)."""
        return [m.strip() for m in self.island_members.split(",") if m.strip()]


# Global settings instance
settings = Settings()


# Configuration constants
class ConfigConstants:
    """Configuration constants"""

    # Agent types
    AGENT_TYPES = ["coordinator", "worker", "specialist", "monitor", "gateway", "orchestrator"]

    # Agent statuses
    AGENT_STATUSES = ["active", "inactive", "busy", "maintenance", "error"]

    # Message types
    MESSAGE_TYPES = [
        "coordination",
        "task_assignment",
        "status_update",
        "discovery",
        "heartbeat",
        "consensus",
        "broadcast",
        "direct",
        "peer_to_peer",
        "hierarchical",
    ]

    # Task priorities
    TASK_PRIORITIES = ["low", "normal", "high", "critical", "urgent"]

    # Load balancing strategies
    LOAD_BALANCING_STRATEGIES = [
        "round_robin",
        "least_connections",
        "least_response_time",
        "weighted_round_robin",
        "resource_based",
        "capability_based",
        "predictive",
        "consistent_hash",
    ]

    # Default ports
    DEFAULT_PORTS = {
        "agent_coordinator": 8107,
        "agent_registry": 9002,
        "task_distributor": 9003,
        "metrics": 9004,
        "health": 9005,
    }

    # Timeouts (in seconds)
    TIMEOUTS = {"connection": 30, "message": 300, "task": 600, "heartbeat": 120, "cleanup": 3600}

    # Limits
    LIMITS = {
        "max_message_size": 1024 * 1024,  # 1MB
        "max_task_queue_size": 10000,
        "max_concurrent_tasks": 100,
        "max_agent_connections": 1000,
        "max_redis_connections": 10,
    }


# Environment-specific configurations
class EnvironmentConfig:
    """Environment-specific configurations"""

    @staticmethod
    def get_development_config() -> dict[str, Any]:
        """Development environment configuration"""
        return {
            "debug": True,
            "log_level": LogLevel.DEBUG,
            "reload": True,
            "redis_url": "redis://localhost:6379/1",
            "enable_metrics": True,
        }

    @staticmethod
    def get_testing_config() -> dict[str, Any]:
        """Testing environment configuration"""
        return {
            "debug": True,
            "log_level": LogLevel.DEBUG,
            "redis_url": "redis://localhost:6379/15",  # Separate DB for testing
            "enable_metrics": False,
            "heartbeat_interval": 5,  # Faster for testing
            "cleanup_interval": 10,
        }

    @staticmethod
    def get_staging_config() -> dict[str, Any]:
        """Staging environment configuration"""
        return {
            "debug": False,
            "log_level": LogLevel.INFO,
            "redis_url": "redis://localhost:6379/2",
            "enable_metrics": True,
            "cors_origins": "https://staging.aitbc.com",
        }

    @staticmethod
    def get_production_config() -> dict[str, Any]:
        """Production environment configuration"""
        return {
            "debug": False,
            "log_level": LogLevel.WARNING,
            "redis_url": os.getenv("REDIS_URL", "redis://localhost:6379/0"),
            "enable_metrics": True,
            "cors_origins": "https://aitbc.com",
            "secret_key": os.getenv("SECRET_KEY"),
            "allowed_hosts": "aitbc.com,www.aitbc.com",
        }


# Configuration loader
class ConfigLoader:
    """Configuration loader and validator"""

    @staticmethod
    def load_config() -> Settings:
        """Load and validate configuration"""
        # Get environment-specific config
        env_config = {}
        if settings.environment == Environment.DEVELOPMENT:
            env_config = EnvironmentConfig.get_development_config()
        elif settings.environment == Environment.TESTING:
            env_config = EnvironmentConfig.get_testing_config()
        elif settings.environment == Environment.STAGING:
            env_config = EnvironmentConfig.get_staging_config()
        elif settings.environment == Environment.PRODUCTION:
            env_config = EnvironmentConfig.get_production_config()

        # Update settings with environment-specific config
        for key, value in env_config.items():
            if hasattr(settings, key):
                setattr(settings, key, value)

        # Validate configuration
        ConfigLoader.validate_config()

        return settings

    @staticmethod
    def _validate_required(errors: list[str]) -> None:
        """Validate required settings."""
        if not settings.redis_url:
            errors.append("Redis URL is required")

    @staticmethod
    def _validate_ranges(errors: list[str]) -> None:
        """Validate ports, timeouts, and size limits."""
        if settings.port < 1 or settings.port > 65535:
            errors.append("Port must be between 1 and 65535")

        if settings.heartbeat_interval <= 0:
            errors.append("Heartbeat interval must be positive")

        if settings.max_heartbeat_age <= settings.heartbeat_interval:
            errors.append("Max heartbeat age must be greater than heartbeat interval")

        if settings.max_message_size <= 0:
            errors.append("Max message size must be positive")

        if settings.max_task_queue_size <= 0:
            errors.append("Max task queue size must be positive")

    @staticmethod
    def _validate_strategy(errors: list[str]) -> None:
        """Validate the default load balancing strategy."""
        if settings.default_strategy not in ConfigConstants.LOAD_BALANCING_STRATEGIES:
            errors.append(f"Invalid load balancing strategy: {settings.default_strategy}")

    @staticmethod
    def validate_config() -> None:
        """Validate configuration settings"""
        errors: list[str] = []
        ConfigLoader._validate_required(errors)
        ConfigLoader._validate_ranges(errors)
        ConfigLoader._validate_strategy(errors)
        if errors:
            raise ValueError(f"Configuration validation failed: {', '.join(errors)}")

    @staticmethod
    def get_redis_config() -> dict[str, Any]:
        """Get Redis configuration"""
        return {
            "url": settings.redis_url,
            "max_connections": settings.redis_max_connections,
            "timeout": settings.redis_timeout,
            "decode_responses": True,
            "socket_keepalive": True,
            "socket_keepalive_options": {},
            "health_check_interval": 30,
        }

    @staticmethod
    def get_logging_config() -> dict[str, Any]:
        """Get logging configuration"""
        return {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {
                "default": {"format": settings.log_format, "datefmt": "%Y-%m-%d %H:%M:%S"},
                "detailed": {
                    "format": "%(asctime)s - %(name)s - %(levelname)s - %(module)s - %(funcName)s - %(message)s",
                    "datefmt": "%Y-%m-%d %H:%M:%S",
                },
            },
            "handlers": {
                "console": {
                    "class": "logging.StreamHandler",
                    "level": settings.log_level.value,
                    "formatter": "default",
                    "stream": "ext://sys.stdout",
                }
            },
            "loggers": {
                "": {"level": settings.log_level.value, "handlers": ["console"]},
                "uvicorn": {"level": "INFO", "handlers": ["console"], "propagate": False},
                "fastapi": {"level": "INFO", "handlers": ["console"], "propagate": False},
            },
        }


# Configuration utilities
class ConfigUtils:
    """Configuration utilities"""

    @staticmethod
    def get_agent_config(agent_type: str) -> dict[str, Any]:
        """Get configuration for specific agent type"""
        base_config = {
            "heartbeat_interval": settings.heartbeat_interval,
            "max_connections": 100,
            "timeout": settings.connection_timeout,
        }

        # Agent-specific configurations
        agent_configs = {
            "coordinator": {**base_config, "max_connections": 1000, "heartbeat_interval": 15, "enable_coordination": True},
            "worker": {**base_config, "max_connections": 50, "task_timeout": 300, "enable_coordination": False},
            "specialist": {**base_config, "max_connections": 25, "specialization_timeout": 600, "enable_coordination": True},
            "monitor": {**base_config, "heartbeat_interval": 10, "enable_coordination": True, "monitoring_interval": 30},
            "gateway": {**base_config, "max_connections": 2000, "enable_coordination": True, "gateway_timeout": 60},
            "orchestrator": {
                **base_config,
                "max_connections": 500,
                "heartbeat_interval": 5,
                "enable_coordination": True,
                "orchestration_timeout": 120,
            },
        }

        return agent_configs.get(agent_type, base_config)

    @staticmethod
    def get_service_config(service_name: str) -> dict[str, Any]:
        """Get configuration for specific service"""
        base_config = {
            "host": settings.host,
            "port": settings.port,
            "timeout": settings.connection_timeout,
        }

        # Service-specific configurations
        service_configs = {
            "agent_coordinator": {
                **base_config,
                "port": ConfigConstants.DEFAULT_PORTS["agent_coordinator"],
                "enable_metrics": settings.enable_metrics,
            },
            "agent_registry": {
                **base_config,
                "port": ConfigConstants.DEFAULT_PORTS["agent_registry"],
                "enable_metrics": False,
            },
            "task_distributor": {
                **base_config,
                "port": ConfigConstants.DEFAULT_PORTS["task_distributor"],
                "max_queue_size": settings.max_task_queue_size,
            },
            "metrics": {**base_config, "port": ConfigConstants.DEFAULT_PORTS["metrics"], "enable_metrics": True},
            "health": {**base_config, "port": ConfigConstants.DEFAULT_PORTS["health"], "enable_metrics": False},
        }

        return service_configs.get(service_name, base_config)


# Load configuration
config = ConfigLoader.load_config()

# Export settings and utilities
__all__ = ["settings", "config", "ConfigConstants", "EnvironmentConfig", "ConfigLoader", "ConfigUtils"]
