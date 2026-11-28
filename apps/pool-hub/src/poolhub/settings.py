from __future__ import annotations
import os
from aitbc.config.hub import hub_agent_url
from aitbc.constants import BLOCKCHAIN_RPC_URL

from functools import lru_cache
from typing import Any

from pydantic import AnyHttpUrl, BaseModel, Field, model_validator
from pydantic_settings import SettingsConfigDict

from aitbc_shared import DatabaseConfig, ServiceSettings


class ScoreWeights(BaseModel):
    capability: float = Field(default=0.40, alias="cap")
    # not-money: a ranking weight -- these five sum to 1.00 -- not a price
    price: float = Field(default=0.20)
    latency: float = Field(default=0.20)
    trust: float = Field(default=0.15)
    load: float = Field(default=0.05)

    model_config = SettingsConfigDict(populate_by_name=True)

    def as_vector(self) -> list[float]:
        return [self.capability, self.price, self.latency, self.trust, self.load]


class Settings(ServiceSettings):
    model_config = SettingsConfigDict(env_prefix="poolhub_", env_file=".env", case_sensitive=False, extra="allow")

    app_name: str = "AITBC Pool Hub"
    bind_host: str = Field(default="127.0.0.1")
    # 8210 is the port aitbc-pool-hub.service binds and the one the port table in
    # docs/getting-started/setup-service-selection.md publishes.  This defaulted to
    # 8203, which is coordinator-api's port (V23-96).
    bind_port: int = Field(default=8210)

    coordinator_shared_secret: str = Field(
        default="",
        description="Shared secret for coordinator communication - set via POOLHUB_COORDINATOR_SHARED_SECRET env var",
    )

    # Database — uses shared DatabaseConfig with PostgreSQL adapter
    database: DatabaseConfig = Field(
        default_factory=lambda: DatabaseConfig(
            adapter="postgresql",
            url=os.environ.get(
                "POOLHUB_POSTGRES_DSN",
                "postgresql+asyncpg://poolhub:poolhub@127.0.0.1:5432/aitbc",
            ),
            pool_size=10,
        )
    )
    test_postgres_dsn: str = Field(default="postgresql+asyncpg://poolhub:poolhub@127.0.0.1:5432/aitbc_test")

    @property
    def postgres_dsn(self) -> str:
        """Backward-compatible property: returns the database URL."""
        return self.database.effective_url

    @property
    def postgres_pool_min(self) -> int:
        """Backward-compatible property: returns min pool size (1)."""
        return 1

    @property
    def postgres_pool_max(self) -> int:
        """Backward-compatible property: returns max pool size from DatabaseConfig."""
        return self.database.pool_size

    redis_url: str = Field(default="redis://127.0.0.1:6379/4")
    redis_max_connections: int = Field(default=32)
    test_redis_url: str = Field(default="redis://127.0.0.1:6379/4")

    session_ttl_seconds: int = Field(default=60)
    heartbeat_grace_seconds: int = Field(default=120)

    default_score_weights: ScoreWeights = Field(default_factory=ScoreWeights)

    # #3222: reference points for the match-score factors. Each factor is
    # ref/(ref+x) ∈ (0,1] — 1.0 at x=0, 0.5 at x=ref, →0 as x→∞ — so every
    # realistic input distinguishes instead of saturating. The old
    # min(1, 1/price) scored every price ≤ 1 AIT identically and the
    # latency weight was never applied at all.
    score_reference_vram_gb: float = Field(default=24.0, gt=0)
    score_reference_ram_gb: float = Field(default=64.0, gt=0)
    score_reference_cpu_cores: float = Field(default=16.0, gt=0)
    score_reference_price_ait: float = Field(default=0.01, gt=0)
    score_reference_latency_ms: float = Field(default=500.0, gt=0)

    allowed_origins: list[AnyHttpUrl] = Field(default_factory=list)

    prometheus_namespace: str = Field(default="poolhub")

    # Legacy coordinator URL kept for config compatibility. Service validation
    # uses the pool-hub-local catalogue (#3228); nothing reads this for registry
    # lookups anymore.
    coordinator_billing_url: str = Field(default="http://127.0.0.1:8203")

    # Blockchain integration (v0.6.7)
    blockchain_rpc_url: str = Field(default=BLOCKCHAIN_RPC_URL)
    blockchain_rpc_api_key: str | None = Field(default=None, alias="BLOCKCHAIN_RPC_API_KEY")
    default_chain_id: str = Field(default="ait-hub")

    # Agent coordinator is hub-only (V23-92). Empty means resolve from
    # HUB_AGENT_URL / HUB_DISCOVERY_URL in the node's env files.
    agent_coordinator_url: str = Field(default="")

    @model_validator(mode="after")
    def _resolve_hub_agent_url(self) -> Settings:
        if not self.agent_coordinator_url:
            resolved = hub_agent_url()
            if resolved:
                self.agent_coordinator_url = resolved
        return self

    # Reward distribution (v0.6.7)
    # #3058 (AUDIT-POOLHUB-REWARD-PIPELINE-1): this flag was never read — the
    # pipeline was dead scaffold and flipping it would have shipped nonce
    # collisions, no reconciliation, cross-replica double-pay, memory-only
    # shares, no finality gate and self-reported shares. It is now the real
    # gate: the lifespan starts RewardDistributionScheduler only when this is
    # set AND reward_enablement_blockers() is empty (signer env present,
    # finality sane, node pin honoured). Default stays off.
    enable_reward_distribution: bool = Field(default=False)  # feature-flagged
    reward_sync_interval_blocks: int = Field(default=100)
    # Seconds between reward pipeline cycles (height probe → reconcile →
    # distribute). Named _seconds because that is what it is — the legacy
    # reward_sync_interval_blocks above is blocks, a different unit.
    reward_poll_interval_seconds: int = Field(default=60)
    # Blocks past an epoch's end before it becomes payable (reorg safety).
    reward_finality_blocks: int = Field(default=3)
    # Reconciliation sweep: payout rows younger than this are assumed
    # in-flight and left alone.
    reward_reconcile_min_age_seconds: int = Field(default=300)
    # Max automatic resubmits of a proven-absent payout row before it parks
    # as 'exhausted' for operator attention. Reclaim via distribute_rewards
    # consumes the same budget — the cap cannot be bypassed.
    reward_max_reconcile_attempts: int = Field(default=3)
    # Max chain submissions per scheduler cycle (distribute batch AND
    # reconciliation resubmits share this budget). Must stay below the
    # node's mempool_nonce_lookahead (default 16): admission refuses
    # nonces further ahead of the account nonce, so larger epochs are paid
    # over several cycles.
    reward_max_submissions_per_cycle: int = Field(default=12)
    # Single-writer pin for multi-replica deployments. hub and hub1 both run
    # pool-hub; the DB advisory lock only excludes replicas sharing the
    # payout database. When pool-hub instances use per-node databases, set
    # this to exactly one hostname — every other node then refuses to
    # distribute. Empty = no hostname pin (single-node or shared-DB fleets
    # rely on the advisory lock alone).
    reward_distribution_node: str = Field(default="")

    # SLA Configuration
    sla_thresholds: dict[str, float] = Field(
        default_factory=lambda: {
            "uptime_pct": 95.0,
            "response_time_ms": 1000.0,
            "completion_rate_pct": 90.0,
            "capacity_availability_pct": 80.0,
        }
    )

    # Capacity Planning Configuration
    capacity_forecast_hours: int = Field(default=168)
    capacity_alert_threshold_pct: float = Field(default=80.0)

    # SLA Collection Configuration
    sla_collection_interval_seconds: int = Field(default=300)

    # V23-101: the interval above configures SLACollectorScheduler, and until
    # now nothing constructed it -- so the field was never read and the loop
    # had never run on any deployment.  The scheduler is started from the app
    # lifespan when this flag is set.
    #
    # It defaults off, deliberately.  Enabling SLA collection starts writing
    # sla_metrics and sla_violations rows to the operator's database on a
    # cadence they have never had; that is their call to make, not a default
    # to inherit from an upgrade.
    #
    # (#3077 removed the billing-sync flag and the whole
    # BillingIntegrationScheduler: it POSTed usage to
    # {coordinator_billing_url}/api/billing/* routes that coordinator-api
    # does not serve, so enabling it could only produce hourly failures that
    # looked like billing records.  The endpoints and the integration
    # service were removed with it.)
    enable_sla_collection: bool = Field(
        default=False,
        description="Start SLACollectorScheduler at app startup (POOLHUB_ENABLE_SLA_COLLECTION=true)",
    )

    # #3224: SLA collection used to score every Miner row ever registered.
    # A miner that stopped heartbeating to THIS pool-hub (it may heartbeat
    # another one) decayed to uptime 0% and held a permanent critical
    # violation, and capacity snapshots counted never-seen miners as
    # available. Miners whose most recent contact (registration,
    # last_seen_at, or heartbeat) is older than this window are excluded
    # from SLA scoring and capacity counts, and their open violations are
    # resolved as retired — they reopen if the miner returns and breaches
    # again. 24h is far beyond the 15s heartbeat cadence, so only genuinely
    # gone miners cross it.
    sla_silent_retirement_hours: int = Field(default=24, ge=1)
    # #3225: retention for the SLA tables — without a sweep sla_metrics,
    # sla_violations and capacity_snapshots grow forever (21k+ metric rows on
    # hub). Violations are purged only once resolved; an open violation is
    # live state, never garbage. sla_retention_batch_size bounds each DELETE
    # so a first sweep over a large backlog does not hold one giant
    # transaction.
    sla_metrics_retention_days: int = Field(default=30, ge=1)
    sla_resolved_violations_retention_days: int = Field(default=90, ge=1)
    capacity_snapshots_retention_days: int = Field(default=30, ge=1)
    sla_retention_batch_size: int = Field(default=5000, ge=1)

    # Rate limiting (#1544): per-client-IP limit on mutating endpoints, applied
    # by RateLimitMiddleware in app/main.py. Read methods are not counted.
    # rate_limit_anonymous_requests is the tighter budget for the two write
    # endpoints that need no credential — POST /v1/match and first-time
    # POST /v1/miners/register — which write Postgres+Redis for anyone.
    rate_limit_requests: int = Field(default=120)
    rate_limit_window_seconds: int = Field(default=60)
    rate_limit_anonymous_requests: int = Field(default=30)

    # #3059 (AUDIT-POOLHUB-MINER-SQUAT-1): first-time POST /v1/miners/register
    # binds a miner_id to a caller-chosen api_key credential, and the #1083
    # re-registration check then locks the id to whoever registered first —
    # a squatter of a predictable id (node2-gpu-01) permanently excludes the
    # real operator and controls the payout wallet / match-scoring fields.
    # When set, a first registration must present this shared secret as
    # `registration_key`; when empty the first-registration path fails closed
    # (503) while re-registration of already-registered miners is unaffected.
    # Provisioned per deployment (operator-generated); miners receive it as
    # POOLHUB_MINER_REGISTRATION_KEY in their env.
    miner_registration_key: str = Field(default="")

    def asgi_kwargs(self) -> dict[str, Any]:
        return {
            "title": self.app_name,
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
