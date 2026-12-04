"""Configuration module for AITBC CLI"""

import os
import warnings
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from aitbc.config.hub import hub_agent_url, hub_coordinator_url, hub_exchange_url, hub_service_url
from aitbc.market.energy_pricing import DEFAULT_MAX_RATE_AGE_SECONDS


class BaseAITBCConfig(BaseSettings):
    """Base configuration class"""

    pass


BLOCKCHAIN_RPC_PORT = 8202

# YAML ``.aitbc.yaml`` keys honoured by get_config() and accepted by
# ``aitbc config set`` (GAP-38). Each key maps to the CLIConfig init kwarg
# that carries it — fields declared with a pydantic alias must be passed
# under that alias, because the plain field name is silently dropped.
CONFIG_FILE_KEYS: dict[str, str] = {
    "coordinator_api_url": "coordinator_api_url",
    "agent_coordinator_url": "agent_coordinator_url",
    "exchange_service_url": "exchange_service_url",
    "blockchain_rpc_url": "blockchain_rpc_url",
    "market_service_url": "market_service_url",
    "gpu_service_url": "gpu_service_url",
    "gpu_api_key": "gpu_api_key",
    "shop_url": "shop_url",
    "trading_service_url": "trading_service_url",
    "governance_service_url": "governance_service_url",
    "explorer_api_url": "explorer_api_url",
    "prometheus_url": "prometheus_url",
    "wallet_daemon_url": "wallet_daemon_url",
    "wallet_url": "wallet_daemon_url",  # historical spelling feeds wallet_daemon_url (get_config did this before)
    "wallet_api_key": "WALLET_API_KEY",
    "wallet_address": "WALLET_ADDRESS",
    "redis_url": "redis_url",
    "coordinator_api_key": "COORDINATOR_API_KEY",
    "blockchain_rpc_api_key": "BLOCKCHAIN_RPC_API_KEY",
    "blockchain_rpc_settlement_api_key": "BLOCKCHAIN_RPC_SETTLEMENT_API_KEY",
    "edge_api_host": "edge_api_host",
    "edge_api_port": "edge_api_port",
    "chain_id": "chain_id",
    "native_chain_id": "native_chain_id",
    "hub_discovery_url": "hub_discovery_url",
    "hub_proposer_id": "hub_proposer_id",
    "hub_blockchain_rpc_url": "hub_blockchain_rpc_url",
    "genesis_wallet_address": "genesis_wallet_address",
    "evm_rpc_url": "evm_rpc_url",
    "energy_pricing_contract_address": "energy_pricing_contract_address",
    "energy_pricing_chain_id": "energy_pricing_chain_id",
    "energy_rental_contract_address": "energy_rental_contract_address",
    "energy_escrow_contract_address": "energy_escrow_contract_address",
    "energy_token_contract_address": "energy_token_contract_address",
    "energy_operator_address": "energy_operator_address",
    "energy_quote_lifetime_seconds": "energy_quote_lifetime_seconds",
    "energy_max_rate_age_seconds": "energy_max_rate_age_seconds",
    "energy_quote_domain": "energy_quote_domain",
    "energy_eur_per_kwh": "energy_eur_per_kwh",
    "shop_region": "shop_region",
    "staking_contract_address": "staking_contract_address",
    "reinvest_reserve_address": "reinvest_reserve_address",
    "timeout": "timeout",
}

# genesis_wallet_private_key is deliberately absent: it is a SecretStr
# populated from GENESIS_WALLET_PRIVATE_KEY and must not be written to a
# plaintext YAML file via ``config set``.


class CLIConfig(BaseAITBCConfig):
    """CLI-specific configuration inheriting from shared BaseAITBCConfig"""

    # The default env_file list is empty; get_config() passes a runtime-filtered
    # list so the CLI does not crash when a root-only secrets file such as
    # /etc/aitbc/blockchain-secrets.env is unreadable for the current user.
    model_config = SettingsConfigDict(
        env_file=[],
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # CLI-specific settings
    app_name: str = Field(default="AITBC CLI", description="CLI application name")
    app_version: str = Field(default="2.1.0", description="CLI version")

    # Service URLs
    exchange_service_url: str = Field(
        default="",
        description="Exchange Service URL. Hub-only locally; empty means resolve from HUB_DISCOVERY_URL / HUB_EXCHANGE_URL.",
    )
    gpu_service_url: str = Field(default="http://localhost:8101", description="GPU Service URL")
    gpu_api_key: str | None = Field(default=None, description="API key for the local GPU service")
    shop_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("AITBC_SHOP_URL", "SHOP_URL", "shop_url"),
        description="Base URL of the shop node for customer-side shop dashboard reads and public market offer endpoints",
    )
    market_service_url: str = Field(default="http://127.0.0.1:8102", description="Market Service URL")
    coordinator_api_url: str = Field(default="", description="Coordinator API URL")
    native_coordinator_url: str | None = Field(
        default=None,
        description=(
            "Coordinator base URL holding the native energy tables (NATIVE_COORDINATOR_URL). "
            "On shop/follower nodes point this at the hub mount (e.g. https://<hub>/c/v1) so "
            "native-energy calls try it before the local coordinator."
        ),
    )
    trading_service_url: str = Field(default="http://localhost:8104", description="Trading Service URL")
    trading_api_key: SecretStr | None = Field(
        default=None,
        alias="TRADING_API_KEY",
        description="Trading service API key for the X-Trading-Api-Key header",
    )
    governance_service_url: str = Field(default="http://localhost:8105", description="Governance Service URL")
    agent_coordinator_url: str = Field(
        default="",
        description="Agent Coordinator URL. Hub-only locally; empty means resolve from HUB_DISCOVERY_URL / HUB_AGENT_URL.",
    )
    edge_api_host: str = Field(default="localhost", description="Edge API host")
    edge_api_port: int = Field(default=8111, description="Edge API port")
    wallet_daemon_url: str = Field(default="http://localhost:8108", description="Wallet daemon URL")
    wallet_url: str = Field(default="http://localhost:8108", description="Wallet daemon URL (alias for compatibility)")
    blockchain_rpc_url: str = Field(default="http://127.0.0.1:8202", description="Blockchain RPC URL")
    blockchain_rpc_api_key: str | None = Field(
        default=None,
        alias="BLOCKCHAIN_RPC_API_KEY",
        description="API key for the blockchain RPC (escrow routes require this)",
    )
    blockchain_rpc_settlement_api_key: str | None = Field(
        default=None,
        alias="BLOCKCHAIN_RPC_SETTLEMENT_API_KEY",
        description="Settlement credential (X-Settlement-Key) for chain escrow release/refund routes (#1917)",
    )
    wallet_api_key: str | None = Field(
        default=None,
        alias="WALLET_API_KEY",
        description="API key for the wallet daemon (its /v1/wallets routes are admin-gated)",
    )
    coordinator_api_key: str | None = Field(
        default=None,
        alias="COORDINATOR_API_KEY",
        description="Coordinator API key; the wallet daemon accepts it when WALLET_API_KEY is unset",
    )
    prometheus_url: str = Field(default="http://127.0.0.1:9090", description="Prometheus base URL for CLI queries")
    explorer_api_url: str = Field(default="http://localhost:8100", description="Blockchain Explorer API URL")
    redis_url: str | None = Field(
        default=None,
        description=(
            "Redis URL for hub registration/listing (REDIS_URL env var or /etc/aitbc env files; "
            "the fleet ships a credentialed URL in blockchain-secrets.env)"
        ),
    )

    # Chain configuration
    chain_id: str = Field(
        default="",
        description="Default chain ID for multichain operations (overridden by CHAIN_ID env var or --chain-id)",
    )
    # The wallet holding the genesis allocation — the account AIT transfers are sent *from*.
    # This is not the block proposer: the proposer is a signing identity and holds no funds
    # (see docs/getting-started/node/blockchain-setup.md). Matches the meaning
    # GENESIS_WALLET_ADDRESS already has in bridge-monitor and blockchain-node escrow.
    genesis_wallet_address: str = Field(
        default="0xDb5247d03cA2e40f3995A583b2C097Ab703efD4d",
        description="Wallet holding the genesis allocation (from GENESIS_WALLET_ADDRESS env var)",
    )
    # SecretStr so it cannot land in a log line or traceback via repr.
    genesis_wallet_private_key: SecretStr | None = Field(
        default=None,
        description="Signing key for genesis_wallet_address (from GENESIS_WALLET_PRIVATE_KEY env var)",
    )
    hub_discovery_url: str | None = Field(
        default=None, description="Hub discovery DNS for cross-node operations (from HUB_DISCOVERY_URL env var)"
    )
    hub_proposer_id: str | None = Field(
        default=None,
        description="Hub block proposer address (from HUB_PROPOSER_ID env var). Used by follower/customer nodes to build escrow transactions.",
    )
    hub_blockchain_rpc_url: str = Field(
        default="",
        description="Hub blockchain RPC URL (from HUB_BLOCKCHAIN_RPC_URL env var). Falls back to hub_discovery_url + /rpc.",
    )

    # EVM energy pricing / protected GPU rental configuration. The CLI reads
    # these so `aitbc market gpu quote/buy --settlement evm` can verify quotes
    # against the on-chain IEnergyPricing contract and submit protected rental
    # or compute-escrow transactions. They mirror the coordinator settings and
    # default to the same env vars when the CLI runs on a node.
    evm_rpc_url: str | None = Field(
        default=None, description="Ethereum JSON-RPC URL for EVM energy quote verification and rental transactions"
    )
    eth_rpc_url: str | None = Field(
        default=None,
        description="Ethereum/Sepolia JSON-RPC URL (ETH_RPC_URL env var; also resolved from the /etc/aitbc env files via _cli_env_files)",
    )
    energy_pricing_contract_address: str | None = Field(default=None, description="IEnergyPricing contract address")
    energy_pricing_chain_id: int = Field(default=1, description="EVM chain ID for energy oracle reads")
    energy_rental_contract_address: str | None = Field(default=None, description="AIPowerRental contract address")
    energy_escrow_contract_address: str | None = Field(default=None, description="EscrowService contract address")
    energy_token_contract_address: str | None = Field(default=None, description="ERC-20 AITBC token contract address")
    energy_operator_address: str | None = Field(
        default=None, description="Operator address (0x...) expected to sign energy quotes"
    )
    energy_quote_lifetime_seconds: int = Field(default=300, description="Default energy quote lifetime in seconds")
    energy_max_rate_age_seconds: int = Field(
        default=DEFAULT_MAX_RATE_AGE_SECONDS,
        description=(
            "Maximum age of an energy rate observation accepted when verifying a quote "
            "(ENERGY_MAX_RATE_AGE_SECONDS; shared DEFAULT_MAX_RATE_AGE_SECONDS, "
            "86400s — the rate refreshes every 12h on hub)"
        ),
    )
    energy_quote_domain: str = Field(default="aitbc.energy.quote.v1", description="Energy quote signing domain")
    energy_eur_per_kwh: Decimal | None = Field(
        default=None, description="Shop electricity tariff in EUR/kWh for `aitbc energy suggest`"
    )
    shop_region: str | None = Field(default=None, description="Shop region code (e.g. 'de') for the regional tariff table")
    native_chain_id: str = Field(
        default="",
        description="Native chain ID for quote binding (empty = bind to the resolved chain id)",
    )

    # Reinvest-simulation defaults (#2448): `aitbc reinvest simulate` resolves
    # these when the matching --staking-contract/--reserve-address option is
    # not passed, so simulated actions never carry a placeholder address.
    staking_contract_address: str | None = Field(
        default=None,
        description="Default staking contract address for reinvest simulate (STAKING_CONTRACT_ADDRESS env var or config.yaml)",
    )
    reinvest_reserve_address: str | None = Field(
        default=None,
        description="Default reserve address for reinvest simulate capacity actions (REINVEST_RESERVE_ADDRESS env var or config.yaml)",
    )

    # Authentication
    api_key: str | None = Field(default=None, description="API key for authentication")

    # Default AIT recipient for bridge minting
    wallet_address: str | None = Field(
        default=None, alias="WALLET_ADDRESS", description="Default AIT recipient for exchange minting"
    )

    # Request settings
    timeout: int = Field(default=30, description="Request timeout in seconds")

    # Config file path (for backward compatibility)
    config_file: str | None = Field(default=None, description="Path to config file")

    @field_validator("blockchain_rpc_url", mode="after")
    @classmethod
    def _normalize_blockchain_rpc_url(cls, v: str) -> str:
        """Env files often set the full /rpc endpoint, but CLI code appends /rpc/...."""
        if v.endswith("/rpc"):
            return v[:-3].rstrip("/")
        return v

    @model_validator(mode="after")
    def _default_wallet_api_key(self) -> "CLIConfig":
        """Fall back to COORDINATOR_API_KEY for the wallet daemon.

        The daemon does exactly this in apps/wallet/src/wallet_app/settings.py
        (set_api_key_default), so a host that sets only COORDINATOR_API_KEY still
        authenticates. Both keys live in /etc/aitbc/blockchain-secrets.env, which
        is already one of _cli_env_files().
        """
        if self.wallet_api_key is None:
            self.wallet_api_key = self.coordinator_api_key
        return self

    @model_validator(mode="after")
    def _resolve_hub_only_urls(self) -> "CLIConfig":
        """Fill hub-only service URLs from the env files when the caller left them empty.

        ``localhost:8106`` / ``:8107`` are not valid defaults off a hub (V23-92).
        The host comes from ``HUB_DISCOVERY_URL`` (or the explicit
        ``HUB_AGENT_URL`` / ``HUB_EXCHANGE_URL``) in process env or
        ``/etc/aitbc/{blockchain,node}.env``.
        """
        if not self.coordinator_api_url:
            resolved = hub_coordinator_url()
            if resolved:
                self.coordinator_api_url = resolved
        if not self.agent_coordinator_url:
            resolved = hub_agent_url()
            if resolved:
                self.agent_coordinator_url = resolved
        if not self.exchange_service_url:
            resolved = hub_exchange_url()
            if resolved:
                self.exchange_service_url = resolved
            else:
                # Fallback to the local blockchain RPC so cross-chain CLI
                # commands can reach the in-process cross-chain endpoints.
                rpc = (self.blockchain_rpc_url or "http://localhost:8202").rstrip("/")
                if not rpc.endswith("/rpc"):
                    rpc = f"{rpc}/rpc"
                self.exchange_service_url = rpc
        if not self.hub_blockchain_rpc_url:
            # Follower/customer nodes talk to the hub's public blockchain RPC;
            # on the hub itself hub_service_url resolves to the local nginx.
            self.hub_blockchain_rpc_url = hub_service_url("rpc") or ""
        return self

    @property
    def coordinator_url(self) -> str:
        """Deprecated alias for coordinator_api_url"""
        return self.coordinator_api_url


def _cli_env_files() -> list[str]:
    """Return the env files the CLI may read, skipping unreadable ones."""
    candidates = [
        "/etc/aitbc/blockchain.env",
        "/etc/aitbc/blockchain-secrets.env",
        "/etc/aitbc/node.env",
        "/etc/aitbc/exchange.env",
        "/etc/aitbc/aitbc-gpu.env",
        "/etc/aitbc/aitbc-trading.env",
    ]
    return [p for p in candidates if os.access(p, os.R_OK)]


def _parse_env_file(env_path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE env file, ignoring comments and blank lines."""
    values: dict[str, str] = {}
    try:
        if not env_path.exists():
            return values
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith(("#", ";")):
                    continue
                if "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                values[key] = value
    except (PermissionError, OSError):
        # Unreadable env files (e.g. root:aitbc 0600 read by the aitbc user)
        # must not crash config load — treat as absent (OPS-PROMWATCH-EACCES-1).
        return values
    return values


def _resolve_api_key(config_data: dict[str, Any]) -> str | None:
    """Resolve the API key from config, env, and credential files."""
    if config_data.get("api_key"):
        return str(config_data["api_key"])

    if os.environ.get("AITBC_API_KEY"):
        return os.environ["AITBC_API_KEY"]

    env_files = [
        Path.home() / ".aitbc" / "credentials.env",
        Path("/etc/aitbc/aitbc-cli.env"),
        Path("/etc/aitbc/aitbc-coordinator-api.env"),
    ]
    for env_path in env_files:
        parsed = _parse_env_file(env_path)
        if parsed.get("AITBC_API_KEY"):
            return parsed["AITBC_API_KEY"]
        miner_keys = parsed.get("MINER_API_KEYS", "")
        if miner_keys:
            miner_keys = miner_keys.strip()
            if miner_keys.startswith("["):
                try:
                    import json

                    keys = json.loads(miner_keys)
                    if keys:
                        return str(keys[0])
                except (json.JSONDecodeError, IndexError):
                    pass
            elif "," in miner_keys:
                return miner_keys.split(",")[0].strip()
            else:
                return miner_keys

    return None


def _resolve_market_api_key(config: "CLIConfig") -> str | None:
    """Resolve the API key for the market service's gated mutating routes.

    Order: MARKET_OPERATOR_API_KEY env (the #1893 operator credential — it
    authenticates every market route and bypasses the party-signature gates,
    so an operator export wins when present), then MARKET_API_KEY env
    (explicit for this service), then the market service's own env file on a
    node that runs aitbc-market, then the generic CLI key (config file
    api_key / AITBC_API_KEY / credentials files via _resolve_api_key) as a
    last resort for single-key deployments. The service-scoped file outranks
    the generic key: api_key is a different service's credential and only
    401s against market, while shadowing a correctly provisioned market key
    (#2311 replay: POST /v1/market/jobs rejected on node0).
    """
    if os.environ.get("MARKET_OPERATOR_API_KEY"):
        return os.environ["MARKET_OPERATOR_API_KEY"]
    if os.environ.get("MARKET_API_KEY"):
        return os.environ["MARKET_API_KEY"]
    market_env = _parse_env_file(Path("/etc/aitbc/aitbc-market.env"))
    if market_env.get("MARKET_OPERATOR_API_KEY") or market_env.get("API_KEY"):
        return market_env.get("MARKET_OPERATOR_API_KEY") or market_env.get("API_KEY")
    if getattr(config, "api_key", None):
        return str(config.api_key)
    return None


def _resolve_wallet_api_key(config: "CLIConfig") -> str | None:
    """Resolve the wallet daemon's admin key (``X-API-Key`` on :8108).

    The daemon's expected key is ``WALLET_API_KEY``, falling back to its own
    env's ``COORDINATOR_API_KEY`` outside the fail-closed gate (#1857). The
    CLI's ``config.wallet_api_key`` already covers ``WALLET_API_KEY`` plus a
    coordinator-key fallback, but ``/etc/aitbc/aitbc-wallet.env`` is not in
    ``_cli_env_files()`` and its ``COORDINATOR_API_KEY`` can differ from the
    coordinator's — so the service's own file outranks the generic config,
    mirroring ``_resolve_market_api_key`` (#3932: dashboard wallets section
    401'd on node2).
    """
    if os.environ.get("WALLET_API_KEY"):
        return os.environ["WALLET_API_KEY"]
    wallet_env = _parse_env_file(Path("/etc/aitbc/aitbc-wallet.env"))
    if wallet_env.get("WALLET_API_KEY"):
        return wallet_env["WALLET_API_KEY"]
    if wallet_env.get("COORDINATOR_API_KEY"):
        return wallet_env["COORDINATOR_API_KEY"]
    return getattr(config, "wallet_api_key", None) or getattr(config, "coordinator_api_key", None)


def _load_config_file(config_path: Path) -> dict[str, Any]:
    """Load a YAML/JSON config file and normalize legacy aliases."""
    import yaml

    with open(config_path) as f:
        config_data = yaml.safe_load(f) or {}

    # Legacy alias: "coordinator_url" maps to the job coordinator API.
    if "coordinator_url" in config_data and "coordinator_api_url" not in config_data:
        config_data["coordinator_api_url"] = config_data.pop("coordinator_url")

    return config_data


def default_config_path() -> Path:
    """The YAML config the CLI loads when no explicit file is given.

    ``AITBC_CONFIG_FILE`` wins when set, then ``./.aitbc.yaml`` when it
    exists so a repo checkout still carries its own config, and otherwise
    the stable per-user ``~/.aitbc.yaml`` — the same file
    ``aitbc config set`` writes, so a set is never shadowed by the
    directory the CLI happened to run in (GAP-39). An unreadable CWD (e.g.
    root's home) must not crash the CLI when it runs as another user.
    """
    env_file = os.environ.get("AITBC_CONFIG_FILE")
    if env_file:
        return Path(env_file)
    cwd_config = Path.cwd() / ".aitbc.yaml"
    try:
        if cwd_config.exists():
            return cwd_config
    except (PermissionError, OSError):
        pass
    return Path.home() / ".aitbc.yaml"


def _register_trusted_api_key_hosts(config: "CLIConfig") -> "CLIConfig":
    """Register the configured service hosts as the only API-key targets (#850).

    Every str field named ``*_url`` (or ``url``) on the config is an
    operator-chosen endpoint; a URL a *caller* overrides in (``--hub-url``,
    ``--coordinator-url``) that lands elsewhere must not carry the stored
    credential — the network client refuses it. Loopback is always trusted.
    """
    from urllib.parse import urlparse

    from aitbc.network.client import set_trusted_api_key_hosts

    hosts = {"localhost", "127.0.0.1", "::1", "[::1]"}
    for name in CLIConfig.model_fields:
        if name == "url" or name.endswith("_url"):
            value = getattr(config, name, None)
            if isinstance(value, str) and value:
                # An operator may configure a bare ``host[:port][/path]`` (e.g.
                # ``hub_discovery_url``): urlparse reads that as a path with no
                # hostname, so the node's own public host stayed untrusted (#2117).
                host = urlparse(value if "://" in value else f"//{value}").hostname
                if host:
                    hosts.add(host)
    edge_api_host = getattr(config, "edge_api_host", None)
    if isinstance(edge_api_host, str) and edge_api_host:
        host = urlparse(edge_api_host if "://" in edge_api_host else f"//{edge_api_host}").hostname
        if host:
            hosts.add(host)
    set_trusted_api_key_hosts(frozenset(hosts))
    return config


# Ambient-config warnings fire once per resolved path per process (#2444):
# get_config() runs from many call sites and stacklevel=2 attributes each
# warning to a different caller line, so the warnings-module dedupe never
# engages and one CLI call printed the same notice once per caller.
_AMBIENT_CONFIG_WARNED: set[str] = set()


def get_config(config_file: str | None = None) -> CLIConfig:
    """Load CLI configuration from shared config system"""
    # Determine the config file to load. If not explicitly provided, use
    # default_config_path(): the working-directory .aitbc.yaml when it
    # exists, else the per-user ~/.aitbc.yaml.
    if config_file:
        config_path = Path(config_file)
    else:
        config_path = default_config_path()

    try:
        config_file_found = config_path.exists()
    except (PermissionError, OSError):
        config_file_found = False

    if config_file_found:
        # A ./.aitbc.yaml is picked up from whatever directory the CLI ran
        # in — a planted file can redirect every service URL (and therefore
        # every credential target) without any flag (PI-SDK-01). Warn loudly
        # so the operator knows the config location is ambient, not pinned.
        try:
            cwd_config = Path.cwd() / ".aitbc.yaml"
        except OSError:
            cwd_config = None
        ambient_key = str(config_path)
        if (
            not config_file
            and not os.environ.get("AITBC_CONFIG_FILE")
            and cwd_config is not None
            and config_path == cwd_config
            and ambient_key not in _AMBIENT_CONFIG_WARNED
        ):
            _AMBIENT_CONFIG_WARNED.add(ambient_key)
            warnings.warn(
                f"aitbc: using {config_path} (./.aitbc.yaml in the current directory); "
                "it can redirect service URLs and credentials. Set AITBC_CONFIG_FILE or "
                "move the config to ~/.aitbc.yaml to pin its location.",
                UserWarning,
                stacklevel=2,
            )
        config_data = _load_config_file(config_path)

        # Map the documented config-file keys onto CLIConfig init kwargs
        # (CONFIG_FILE_KEYS); unknown keys stay env-only. ``api_key`` goes
        # through _resolve_api_key for its env/credential-file fallbacks.
        # #2348: a yaml key present with a null/empty value (``key:`` or
        # ``key: ""``) is "unset", not a value — passing it as an init kwarg
        # would shadow the environment and /etc/aitbc env files, which is
        # how a stray ``blockchain_rpc_api_key:`` line once stripped the
        # settlement credential and 403'd escrow release/refund on a
        # follower. Drop those so env resolution applies.
        kwargs = {
            field: config_data[key]
            for key, field in CONFIG_FILE_KEYS.items()
            if key in config_data and config_data[key] not in (None, "")
        }
        return _register_trusted_api_key_hosts(
            CLIConfig(
                api_key=_resolve_api_key(config_data),
                config_file=str(config_path),
                _env_file=_cli_env_files(),
                **kwargs,
            )
        )

    # Use shared config system with environment variables
    return _register_trusted_api_key_hosts(CLIConfig(_env_file=_cli_env_files()))
