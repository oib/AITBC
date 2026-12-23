"""Governance service configuration (v0.7.3 §B1, v0.10.7 §B5).

Subclasses ``aitbc_shared.core.config.ServiceSettings`` to inherit common
service fields (service_name, app_env, debug, log_level, database, api_prefix,
enable_metrics, enable_health_check) while adding blockchain integration fields
and governance voting parameters.

All fields are env-var overridable with the ``GOVERNANCE_`` prefix.
"""

from __future__ import annotations

import os

from aitbc.constants import BLOCKCHAIN_RPC_URL

from functools import lru_cache

from aitbc_shared.core.config import ServiceSettings

from pydantic import Field, model_validator
from pydantic_settings import SettingsConfigDict


class Settings(ServiceSettings):
    """Configuration for the AITBC Governance Service."""

    model_config = SettingsConfigDict(env_prefix="governance_", env_file=None, case_sensitive=False, extra="allow")

    # Service bind (kept for backward compat with GOVERNANCE_BIND_HOST/PORT env vars;
    # ServiceSettings also provides app_host/app_port)
    # code default only; the effective bind is pinned per host in the systemd unit. loopback like every other internal service (#1873) — the api-gateway and local CLI are the only legitimate callers.
    bind_host: str = Field(default="127.0.0.1")
    bind_port: int = Field(default=8105)

    # Write-surface perimeter (#1873): mutating routes require X-Api-Key.
    # auth_enabled=true with no api_key fails closed (501) — provision
    # GOVERNANCE_API_KEY in the service env file; read routes stay open.
    api_key: str | None = Field(default=None)
    auth_enabled: bool = Field(default=True)

    @model_validator(mode="after")
    def _guard_auth_disabled(self) -> Settings:
        """#4060: ``GOVERNANCE_AUTH_ENABLED=false`` drops the write-surface
        API-key barrier — it must be a deliberate two-line decision (plus
        ``GOVERNANCE_ALLOW_AUTH_DISABLED``), never a single stray env var.
        Same guard as ``WALLET_ALLOW_AUTH_DISABLED`` (#3305)."""
        if not self.auth_enabled and os.getenv("GOVERNANCE_ALLOW_AUTH_DISABLED", "").strip().lower() not in (
            "1",
            "true",
            "yes",
            "on",
        ):
            raise ValueError(
                "GOVERNANCE_AUTH_ENABLED=false requires GOVERNANCE_ALLOW_AUTH_DISABLED=1 — "
                "auth-off is refused by default so one env line cannot open the write-surface barrier (#4060)"
            )
        return self

    # #3257: the fleet ran five unrelated governance DBs — one per host —
    # so a vote cast on a follower landed in a database the canonical
    # executor (hub) never reads. read_only=true turns every mutating route
    # into a 503 while reads stay live, letting standby instances serve
    # explorers/monitoring without forking DAO state. The canonical
    # instance leaves it False.
    read_only: bool = Field(default=False)

    # Blockchain integration (v0.7.3) — port 8202 is the canonical blockchain RPC port
    blockchain_rpc_url: str = Field(default=BLOCKCHAIN_RPC_URL)
    default_chain_id: str = Field(default="ait-hub")

    # Governance voting parameters (block-based; wall-clock depends on the
    # fleet's real cadence — ~67s/block on bc-2, so read the estimates below
    # as defaults-only. Live bc-2 overrides voting via env; timelock default
    # matches the live value (#758).
    # #3248: seconds-per-block used to convert voting_period_blocks into the
    # wall-clock voting_ends. Was hardcoded 2 s ("~2s block time"), which made
    # a default proposal accept votes for ~4 h while the sealed block window
    # (and the CLI's voting_ends_block) spans ~6.8 days at bc-2's ~81 s/block.
    # Size this to the fleet's measured cadence; GOVERNANCE_BLOCK_TIME_SECONDS
    # overrides per deployment.
    block_time_seconds: float = Field(default=81.0)

    voting_period_blocks: int = Field(default=7200)  # ~6.8 days at bc-2's ~81s/block (#3248)
    # #3246: caller-supplied voting windows are bounded. A seconds-long
    # window lets a quorum-sized holder close a proposal before opponents
    # can vote; an unbounded one keeps it ACTIVE forever. The minimum
    # derives from the configured period's wall-clock equivalent
    # (voting_period_blocks * block_time_seconds); set
    # min_voting_window_seconds > 0 to override, 0 derives. The maximum is a
    # hard ceiling in seconds.
    min_voting_window_seconds: int = Field(default=0)
    max_voting_window_seconds: int = Field(default=2592000)  # 30 days
    voting_window_start_skew_seconds: int = Field(default=3600)
    quorum_percent: float = Field(default=30.0)
    approval_percent: float = Field(default=50.0)
    timelock_blocks: int = Field(
        default=1290
    )  # ~24h at bc-2's ~67s/block cadence (#758); was 43200, sized "~24h" for a hypothetical 2s cadence (~30 days live)
    snapshot_delay_blocks: int = Field(default=100)  # blocks before voting starts

    # v0.7.4: Emergency proposal parameters
    emergency_timelock_blocks: int = Field(
        default=215
    )  # ~4h at bc-2's ~67s/block cadence (#758); was 7200 ("~4h" sized for a hypothetical 2s cadence, ~5.7 days live — already longer than the live 1290 normal timelock)
    emergency_quorum_percent: float = Field(default=80.0)  # 80% quorum for emergency
    emergency_voting_period_blocks: int = Field(default=3600)  # ~2h voting (vs 4h normal)
    emergency_approval_percent: float = Field(default=66.67)  # 2/3 supermajority

    # On-chain submission feature flag (disabled until blockchain integration is tested)
    enable_onchain_submission: bool = Field(default=False)

    # V23-18: the execution timelock is a safety control, so it fails closed. A proposal
    # is refused execution unless the service can prove the timelock elapsed — which needs
    # the proposal's on-chain block height and a reachable chain to compare against.
    #
    # Setting this False disables that proof and lets proposals execute immediately. It
    # exists for local development, where there is no chain to record a height on; every
    # bypass is logged at WARNING with the proposal id. Do not set it False in an
    # environment where governance decisions have effect.
    require_execution_timelock: bool = Field(default=True)

    # Proposer signing key for on-chain tx submission (hex-encoded secp256k1 private key)
    # When empty, on-chain submission is skipped (local-only mode).
    proposer_private_key: str = Field(default="")

    # #4767: after relaying GOVERNANCE_EXECUTE the service polls the tx
    # until the chain confirms or rejects it instead of stamping EXECUTED
    # on mempool admission alone. The wait must stay under the ~30 s client
    # timeout the CLI/MCP callers use, so chains with longer block
    # intervals simply defer: an unconfirmed EXECUTE reverts the proposal
    # to SUCCEEDED (retryable) and the reconcile probe stamps EXECUTED when
    # the tx seals. 0 disables the wait entirely (legacy admit-and-stamp).
    execute_confirm_timeout_seconds: float = Field(default=25.0)
    execute_confirm_poll_seconds: float = Field(default=1.0)

    # v0.10.1: Target service URLs for parameter automation (applying governance-approved
    # parameter changes to the target service's parameter API after execution).
    poolhub_url: str = Field(default="http://127.0.0.1:8210")
    market_url: str = Field(
        default="http://localhost:8102",
        validation_alias="MARKET_URL",
    )

    # API keys for target services (set via environment; never committed).
    # These are sent as X-Api-Key when calling /v1/{service}/parameters/apply.
    market_api_key: str = Field(
        default="",
        validation_alias="MARKET_API_KEY",
    )
    # #2605: market's /v1/market/parameters/apply is operator-tier — the
    # user key no longer reaches it. Preferred over market_api_key when set.
    market_operator_api_key: str = Field(
        default="",
        validation_alias="MARKET_OPERATOR_API_KEY",
    )
    poolhub_api_key: str = Field(default="")

    # #1646: how often the background sweep marks window-ended ACTIVE
    # proposals EXPIRED. Tallies are frozen at voting_ends regardless, so a
    # longer interval only delays the status label, never a result.
    proposal_expiry_sweep_interval_seconds: int = Field(default=300)
    # #5126: how old an EXECUTING claim must be before the recovery sweep may
    # probe the chain and release the row. The bound is the mempool: a
    # relayed-but-never-sealed EXECUTE can sit pooled up to the node's
    # mempool_entry_ttl (3600 s) — longer with defer-requeue refreshes — so
    # the default is 2x that. Rows carrying the relayed hash probe precisely
    # and are never rolled back while still pending, whatever the limit.
    execution_claim_recovery_seconds: int = Field(default=7200)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()


settings = get_settings()
