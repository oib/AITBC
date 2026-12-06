"""Infrastructure domain models.

Core platform models (Job, JobReceipt, Miner, User, Wallet, Transaction)
migrated from flat app/domain/ in v0.5.14.
"""

from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.infrastructure.domain.job_receipt import JobReceipt
from coordinator_api.contexts.infrastructure.domain.miner import (
    PROVIDER_KINDS,
    Miner,
    derive_provider_kind,
    effective_concurrency,
    resolve_provider_kind,
)
from coordinator_api.contexts.infrastructure.domain.miner_uptime_sample import MinerUptimeSample
from coordinator_api.contexts.infrastructure.domain.user import Transaction, User, Wallet

__all__ = [
    "Job",
    "JobReceipt",
    "Miner",
    "MinerUptimeSample",
    "PROVIDER_KINDS",
    "Transaction",
    "User",
    "Wallet",
    "derive_provider_kind",
    "effective_concurrency",
    "resolve_provider_kind",
]
