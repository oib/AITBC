"""
Compute Provider Agent - for agents that provide computational resources
"""

import asyncio
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from aitbc.aitbc_logging import get_logger
from aitbc.constants import MARKET_PORT
from aitbc.crypto.crypto import derive_ethereum_address, sign_transaction_data
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.exceptions import AITBCError, NetworkError
from aitbc.market.job_request_signature import jobs_request_message
from aitbc.market.offer_registration import offer_body_hash
from aitbc.network import AsyncAITBCHTTPClient

from .agent import Agent, AgentCapabilities, AgentIdentity, generate_agent_address

logger = get_logger(__name__)

# MEM-LATENT-BOUNDS-1 (#3860): current_offers and job_history grew on every
# offer/job with no bound — a long-lived provider leaked heap forever.
# active_jobs is bounded by _finish_job moving terminal jobs out, but the
# same cap guards a job whose executor never returns.
_MAX_CURRENT_OFFERS = 256
_MAX_ACTIVE_JOBS = 1024
_MAX_JOB_HISTORY = 4096


def _append_bounded(items: list[Any], item: Any, maxlen: int) -> None:
    """Append ``item`` and drop the oldest entries past ``maxlen``."""
    items.append(item)
    if len(items) > maxlen:
        del items[: len(items) - maxlen]


_FREQUENCY_UNITS = {
    "s": 1,
    "sec": 1,
    "secs": 1,
    "second": 1,
    "seconds": 1,
    "m": 60,
    "min": 60,
    "mins": 60,
    "minute": 60,
    "minutes": 60,
    "h": 3600,
    "hr": 3600,
    "hrs": 3600,
    "hour": 3600,
    "hours": 3600,
    "d": 86400,
    "day": 86400,
    "days": 86400,
}


@dataclass
class ResourceOffer:
    """Resource offering specification"""

    provider_id: str
    compute_type: str
    gpu_memory: int
    supported_models: list[str]
    price_per_hour: Decimal
    availability_schedule: dict[str, Any]
    max_concurrent_jobs: int
    quality_guarantee: float = 0.95
    offer_id: str | None = None


@dataclass
class JobExecution:
    """Job execution tracking"""

    job_id: str
    consumer_id: str
    start_time: datetime
    expected_duration: timedelta
    actual_duration: timedelta | None = None
    status: str = "running"  # running, completed, failed
    quality_score: float | None = None


class ComputeProvider(Agent):
    """Agent that provides computational resources"""

    def __init__(
        self,
        identity: AgentIdentity,
        capabilities: AgentCapabilities,
        coordinator_url: str | None = None,
        api_key: str | None = None,
        job_executor: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]] | None = None,
        market_url: str | None = None,
        provider_private_key: str | None = None,
        chain_id: str | None = None,
    ) -> None:
        super().__init__(identity, capabilities, coordinator_url, api_key=api_key)
        market_key = api_key or os.getenv("MARKET_API_KEY") or os.getenv("AITBC_API_KEY")
        self.market_client = AsyncAITBCHTTPClient(
            base_url=market_url or os.getenv("MARKET_SERVICE_URL") or f"http://127.0.0.1:{MARKET_PORT}",
            api_key=market_key,
        )
        # #4540: the market's offer-create/cancel gates require a provider
        # wallet signature (#2611/#1893) — the agent's RSA envelope key and
        # uuid identity cannot satisfy them. The provider's secp256k1 wallet
        # key signs every market write; without it offer submission fails
        # loudly instead of posting a shape the gate can only 403.
        self.provider_private_key = provider_private_key or os.getenv("AITBC_PROVIDER_PRIVATE_KEY")
        self.chain_id = chain_id or os.getenv("AITBC_CHAIN_ID") or os.getenv("CHAIN_ID") or ""
        self.current_offers: list[ResourceOffer] = []
        self.active_jobs: list[JobExecution] = []
        self.job_history: list[JobExecution] = []
        self._max_current_offers = _MAX_CURRENT_OFFERS
        self._max_active_jobs = _MAX_ACTIVE_JOBS
        self._max_job_history = _MAX_JOB_HISTORY
        self._job_executor = job_executor
        self.earnings: Decimal = Decimal("0")
        self.utilization_rate: float = 0.0
        self.pricing_model: dict[str, Any] = {}
        self.dynamic_pricing: dict[str, Any] = {}
        self._pricing_task: asyncio.Task[None] | None = None

    @classmethod
    def create_provider(
        cls,
        name: str,
        capabilities: dict[str, Any],
        pricing_model: dict[str, Any],
        job_executor: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]] | None = None,
        market_url: str | None = None,
        provider_private_key: str | None = None,
        chain_id: str | None = None,
    ) -> "ComputeProvider":
        """Create and register a compute provider"""
        # Generate cryptographic keys
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_key = private_key.public_key()

        private_key_pem = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()

        public_key_pem = public_key.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()

        # Create identity
        identity = AgentIdentity(
            id=str(uuid.uuid4()),
            name=name,
            address=generate_agent_address(),
            public_key=public_key_pem,
            private_key=private_key_pem,
        )

        # Create capabilities
        agent_capabilities = AgentCapabilities(
            compute_type=capabilities.get("compute_type", "general"),
            gpu_memory=capabilities.get("gpu_memory"),
            supported_models=capabilities.get("supported_models"),
            performance_score=capabilities.get("performance_score", 0.0),
            max_concurrent_jobs=capabilities.get("max_concurrent_jobs", 1),
            specialization=capabilities.get("specialization"),
        )

        provider = cls(
            identity,
            agent_capabilities,
            job_executor=job_executor,
            market_url=market_url,
            provider_private_key=provider_private_key,
            chain_id=chain_id,
        )
        provider.pricing_model = pricing_model
        return provider

    def _provider_wallet(self) -> tuple[str, str]:
        """The canonical provider wallet address and its signing key.

        #4540: the market's write gates recover a secp256k1 signer and
        require it to equal the offer's provider — the agent uuid/RSA
        identity cannot write offers at all. Raises NetworkError when no
        key is configured so ``offer_resources`` fails loudly instead of
        posting a shape that can only ever 403.
        """
        key = self.provider_private_key
        if not key:
            raise NetworkError(
                "market offer writes require the provider wallet key — pass "
                "provider_private_key= to ComputeProvider/create_provider (or set "
                "AITBC_PROVIDER_PRIVATE_KEY); the market signs every create/cancel "
                "with the provider wallet since #2611/#1893"
            )
        return canonical_address(derive_ethereum_address(key)), key

    def _wallet_chain_id(self) -> str:
        if not self.chain_id:
            raise NetworkError(
                "market offer writes require the chain id — pass chain_id= to "
                "ComputeProvider/create_provider (or set AITBC_CHAIN_ID/CHAIN_ID)"
            )
        return self.chain_id

    async def offer_resources(
        self,
        price_per_hour: Decimal,
        availability_schedule: dict[str, Any],
        max_concurrent_jobs: int = 3,
    ) -> bool:
        """Offer computational resources on the market"""
        try:
            offer = ResourceOffer(
                provider_id=self.identity.id,
                compute_type=self.capabilities.compute_type,
                gpu_memory=self.capabilities.gpu_memory or 0,
                supported_models=self.capabilities.supported_models or [],
                price_per_hour=price_per_hour,
                availability_schedule=availability_schedule,
                max_concurrent_jobs=max_concurrent_jobs,
            )

            # Submit to market and keep the id the market assigned — updates
            # and cancels address the offer by it, not by provider identity.
            offer.offer_id = await self._submit_to_market(offer)
            _append_bounded(self.current_offers, offer, self._max_current_offers)

            logger.info("Resource offer submitted: %s AITBC/hour", price_per_hour)
            return True

        except (AITBCError, InvalidOperation, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as e:
            logger.error("Failed to offer resources: %s", e)
            return False

    async def set_availability(self, schedule: dict[str, Any]) -> bool:
        """Set availability schedule for resource offerings"""
        try:
            # Update all current offers with new schedule
            for offer in self.current_offers:
                offer.availability_schedule = schedule
                await self._update_market_offer(offer)

            logger.info("Availability schedule updated")
            return True

        except (AITBCError, InvalidOperation, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as e:
            logger.error("Failed to update availability: %s", e)
            return False

    async def enable_dynamic_pricing(
        self,
        base_rate: Decimal,
        demand_threshold: float = 0.8,
        max_multiplier: float = 2.0,
        adjustment_frequency: str = "15min",
    ) -> bool:
        """Enable dynamic pricing based on market demand"""
        try:
            adjustment_seconds = self._frequency_seconds(adjustment_frequency)
            self.dynamic_pricing = {
                "base_rate": base_rate,
                "demand_threshold": demand_threshold,
                "max_multiplier": max_multiplier,
                "adjustment_frequency": adjustment_frequency,
                "adjustment_seconds": adjustment_seconds,
                "enabled": True,
            }

            # Start dynamic pricing task — a second enable only updates the
            # configuration; it must not spawn a duplicate loop.
            if self._pricing_task is None or self._pricing_task.done():
                self._pricing_task = self._track_task(self._dynamic_pricing_loop())
            else:
                logger.info("Dynamic pricing already running; configuration updated")

            logger.info("Dynamic pricing enabled")
            return True

        except (AITBCError, InvalidOperation, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as e:
            logger.error("Failed to enable dynamic pricing: %s", e)
            return False

    async def _dynamic_pricing_loop(self) -> None:
        """Background task for dynamic price adjustments"""
        while getattr(self, "dynamic_pricing", {}).get("enabled", False):
            try:
                # Get current utilization
                current_utilization = len(self.active_jobs) / self.capabilities.max_concurrent_jobs

                # Adjust pricing based on demand
                if current_utilization > self.dynamic_pricing["demand_threshold"]:
                    # High demand - increase price
                    multiplier = min(
                        1.0 + (current_utilization - self.dynamic_pricing["demand_threshold"]) * 2,
                        self.dynamic_pricing["max_multiplier"],
                    )
                else:
                    # Low demand - decrease price
                    multiplier = max(
                        0.5,
                        current_utilization / self.dynamic_pricing["demand_threshold"],
                    )

                new_price = self.dynamic_pricing["base_rate"] * Decimal(str(multiplier))

                # Update market offers
                for offer in self.current_offers:
                    offer.price_per_hour = new_price
                    await self._update_market_offer(offer)

                logger.debug("Dynamic pricing: utilization=%.2f, price=%s AITBC/h", current_utilization, new_price)

            except (AITBCError, InvalidOperation, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as e:
                logger.error("Dynamic pricing error: %s", e)

            # Wait for next adjustment
            await asyncio.sleep(self.dynamic_pricing.get("adjustment_seconds", 900))

    async def accept_job(self, job_request: dict[str, Any]) -> bool:
        """Accept and execute a computational job"""
        try:
            # Check capacity — only running jobs occupy a slot; finished
            # jobs are moved to job_history by _finish_job.
            running = sum(1 for j in self.active_jobs if j.status == "running")
            if running >= self.capabilities.max_concurrent_jobs:
                return False

            # Create job execution record
            job = JobExecution(
                job_id=job_request["job_id"],
                consumer_id=job_request["consumer_id"],
                start_time=datetime.now(UTC),
                expected_duration=timedelta(hours=job_request["estimated_hours"]),
            )

            _append_bounded(self.active_jobs, job, self._max_active_jobs)
            self._update_utilization()

            # Execute job through the configured executor hook
            self._track_task(self._execute_job(job, job_request))

            logger.info("Job accepted: %s from %s", job.job_id, job.consumer_id)
            return True

        except (AITBCError, InvalidOperation, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as e:
            logger.error("Failed to accept job: %s", e)
            return False

    async def _execute_job(self, job: JobExecution, job_request: dict[str, Any]) -> None:
        """Execute a computational job via the configured ``job_executor`` hook.

        The executor is an async callable ``(job_request) -> dict | None``
        supplied at construction. Its result may carry ``duration_seconds``
        and ``quality_score``; anything else is ignored. Without an executor
        the job fails honestly — no simulated success, no fabricated
        earnings (#3263).
        """
        started = datetime.now(UTC)
        try:
            if self._job_executor is None:
                raise RuntimeError("no job executor configured — pass job_executor= to ComputeProvider/create_provider")
            result = await self._job_executor(job_request) or {}
        except (AITBCError, InvalidOperation, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as e:
            job.status = "failed"
            job.actual_duration = datetime.now(UTC) - started
            logger.error("Job execution failed: %s - %s", job.job_id, e)
            self._finish_job(job)
            await self._notify_job_completion(job, Decimal("0"))
            return

        try:
            duration_seconds = result.get("duration_seconds")
            job.actual_duration = (
                timedelta(seconds=float(duration_seconds)) if duration_seconds is not None else datetime.now(UTC) - started
            )
            job.status = "completed"
            quality = result.get("quality_score")
            job.quality_score = float(quality) if quality is not None else None

            # Calculate earnings from the agreed price over the actual
            # duration (estimated_hours as fallback). job_request is an
            # untyped dict off the wire, so both operands are converted
            # here — and self.earnings is Decimal, which will not add a float.
            hours = job.actual_duration.total_seconds() / 3600
            if hours <= 0:
                hours = float(job_request["estimated_hours"])
            earnings = Decimal(str(job_request["agreed_price"])) * Decimal(str(hours))
            self.earnings += earnings

            self._finish_job(job)

            # Notify consumer
            await self._notify_job_completion(job, earnings)

            logger.info("Job completed: %s, earned %s AITBC", job.job_id, earnings)

        except (AITBCError, InvalidOperation, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as e:
            job.status = "failed"
            logger.error("Job execution failed: %s - %s", job.job_id, e)
            self._finish_job(job)
            await self._notify_job_completion(job, Decimal("0"))

    def _finish_job(self, job: JobExecution) -> None:
        """Move a finished job out of active_jobs into job_history."""
        if job in self.active_jobs:
            self.active_jobs.remove(job)
        if job not in self.job_history:
            _append_bounded(self.job_history, job, self._max_job_history)
        self._update_utilization()

    async def _notify_job_completion(self, job: JobExecution, earnings: Decimal) -> None:
        """Notify consumer about job completion"""
        notification = {
            "job_id": job.job_id,
            "status": job.status,
            "completion_time": datetime.now(UTC).isoformat(),
            "duration_hours": (job.actual_duration.total_seconds() / 3600 if job.actual_duration else None),
            "quality_score": job.quality_score,
            "cost": str(earnings),
        }

        await self.send_message(job.consumer_id, "job_completion", notification)

    def _update_utilization(self) -> None:
        """Update current utilization rate (running jobs only)"""
        running = sum(1 for j in self.active_jobs if j.status == "running")
        self.utilization_rate = running / self.capabilities.max_concurrent_jobs

    async def get_performance_metrics(self) -> dict[str, Any]:
        """Get provider performance metrics"""
        completed_jobs = [j for j in self.job_history if j.status == "completed"]
        failed_jobs = [j for j in self.job_history if j.status == "failed"]

        return {
            "utilization_rate": self.utilization_rate,
            "active_jobs": sum(1 for j in self.active_jobs if j.status == "running"),
            "completed_jobs": len(completed_jobs),
            "failed_jobs": len(failed_jobs),
            "total_earnings": str(self.earnings),
            "average_job_duration": (
                sum(j.actual_duration.total_seconds() for j in completed_jobs if j.actual_duration) / len(completed_jobs)
                if completed_jobs
                else 0
            ),
            "quality_score": (
                sum(j.quality_score for j in completed_jobs if j.quality_score is not None) / len(completed_jobs)
                if completed_jobs
                else 0
            ),
            "current_offers": len(self.current_offers),
        }

    @staticmethod
    def _frequency_seconds(value: str) -> int:
        """Parse an adjustment frequency like ``"15min"``/``"2h"`` into seconds.

        A bare number is seconds. Raises ValueError on anything unparseable.
        """
        match = re.fullmatch(r"\s*(\d+)\s*([A-Za-z]+)?\s*", str(value))
        if match is None:
            raise ValueError(f"Unparseable adjustment_frequency: {value!r}")
        amount = int(match.group(1))
        unit = (match.group(2) or "s").lower()
        if unit not in _FREQUENCY_UNITS:
            raise ValueError(f"Unknown adjustment_frequency unit in {value!r}")
        return amount * _FREQUENCY_UNITS[unit]

    @staticmethod
    def _offer_payload(offer: ResourceOffer, provider: str) -> dict[str, Any]:
        """Map a ResourceOffer onto the market service's MarketOffer schema.

        The market model has no compute_type/gpu_memory columns — those ride
        in ``attributes``; ``provider``/``capacity``/``price`` are the fields
        booking and payment actually read. ``provider`` is the provider's
        wallet address — the create gate requires the recovered signer to
        equal it, so the agent uuid that used to fill this field could never
        pass (#4540); the uuid stays correlated in ``attributes.provider_id``.
        """
        return {
            "provider": provider,
            "capacity": offer.max_concurrent_jobs,
            "price": str(offer.price_per_hour),
            "price_per_hour": str(offer.price_per_hour),
            "attributes": {
                "provider_id": offer.provider_id,
                "compute_type": offer.compute_type,
                "gpu_memory": offer.gpu_memory,
                "supported_models": offer.supported_models,
                "availability_schedule": offer.availability_schedule,
                "max_concurrent_jobs": offer.max_concurrent_jobs,
                "quality_guarantee": offer.quality_guarantee,
            },
        }

    def _signed_offer_body(self, offer: ResourceOffer) -> dict[str, Any]:
        """The provider-signed create body the market gate verifies (#4540).

        Mirrors ``_offer_create_gate``: ``signer_address``/``chain_id``/
        ``issued_at``/``signature`` over the jobs-request message for route
        ``/v1/market/offers`` with binding ``{offer_id, provider,
        offer_hash}``. ``offer_body_hash`` covers the full request minus only
        ``signature`` — including the signer fields — so those are fixed in
        the body before hashing and the signature attaches last.
        """
        address, key = self._provider_wallet()
        chain = self._wallet_chain_id()
        payload = self._offer_payload(offer, address)
        # No caller-chosen ``id``: the market assigns offer ids (the update
        # path re-lists after cancel and must not collide with the cancelled
        # row), so the binding's offer_id is the empty string the gate uses
        # for id-less creates.
        issued = int(time.time())
        body = dict(payload)
        body.update({"signer_address": address, "chain_id": chain, "issued_at": issued})
        binding = {
            "offer_id": "",
            "provider": address,
            "offer_hash": offer_body_hash(body),
        }
        body["signature"] = sign_transaction_data(
            jobs_request_message(address, chain, issued, "/v1/market/offers", binding=binding), key
        )
        return body

    def _signed_cancel_body(self, offer_id: str) -> dict[str, Any]:
        """The provider-signed cancel body the party gate verifies (#4540).

        ``POST /v1/market/offers/{id}/cancel`` runs the #1893 party gate:
        signer fields over the jobs-request message for the concrete cancel
        route, recovered signer must be the offer's provider. No binding.
        """
        address, key = self._provider_wallet()
        chain = self._wallet_chain_id()
        route = f"/v1/market/offers/{offer_id}/cancel"
        issued = int(time.time())
        return {
            "signer_address": address,
            "chain_id": chain,
            "issued_at": issued,
            "signature": sign_transaction_data(jobs_request_message(address, chain, issued, route), key),
        }

    async def _submit_to_market(self, offer: ResourceOffer) -> str:
        """Submit resource offer to the market service; return its offer id."""
        try:
            result = await self.market_client.post("/v1/market/offers", json=self._signed_offer_body(offer))

            offer_id = (result.get("id") or result.get("offer_id")) if result else None
            if offer_id:
                logger.info("Offer submitted successfully: %s", offer_id)
                return offer_id
            logger.error("Failed to submit offer: %s", result)
            raise NetworkError(f"Market submission failed: {result}")
        except NetworkError:
            raise
        except (AITBCError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.error("Error submitting to market: %s", e)
            raise

    async def _update_market_offer(self, offer: ResourceOffer) -> None:
        """Update an offer. The market has no PUT route, so this cancels the
        existing offer and re-lists it, keeping the new id on the offer."""
        try:
            if offer.offer_id:
                cancel_body = self._signed_cancel_body(offer.offer_id)
                try:
                    await self.market_client.post(
                        f"/v1/market/offers/{offer.offer_id}/cancel",
                        json=cancel_body,
                    )
                except NetworkError as e:
                    # A booked/in-use offer refuses cancellation; do not list a
                    # duplicate alongside it.
                    logger.warning("Could not cancel offer %s for update: %s", offer.offer_id, e)
                    return
            offer.offer_id = await self._submit_to_market(offer)
            logger.info("Offer updated successfully: %s", offer.offer_id)
        except NetworkError:
            raise
        except (AITBCError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.error("Error updating market offer: %s", e)
            raise

    @staticmethod
    def _query_gpu_lines() -> list[str] | None:
        """Return nvidia-smi GPU lines, or None when the probe reports failure."""
        import subprocess

        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total,name,compute_cap", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            return None
        return result.stdout.strip().split("\n")

    @staticmethod
    def _gpu_tier(total_memory: int) -> tuple[float, list[str]]:
        """Map total GPU memory (MiB) to a performance score and supported models."""
        if total_memory >= 24000:
            return 0.95, ["llama3.2", "mistral", "deepseek", "gpt-j", "bloom"]
        if total_memory >= 16000:
            return 0.85, ["llama3.2", "mistral", "deepseek"]
        if total_memory >= 8000:
            return 0.75, ["llama3.2", "mistral"]
        return 0.65, ["llama3.2"]

    @classmethod
    def _apply_gpu_capabilities(cls, capabilities: dict[str, Any], gpu_lines: list[str]) -> None:
        total_memory = 0
        for line in gpu_lines:
            parts = line.split(", ")
            if len(parts) >= 3:
                # Parse memory (e.g., "8192 MiB")
                memory_match = re.search(r"(\d+)", parts[0].strip())
                if memory_match:
                    total_memory += int(memory_match.group(1))

                # Get compute capability
                capabilities["compute_capability"] = parts[2].strip()

        capabilities["gpu_count"] = len(gpu_lines)
        capabilities["gpu_memory"] = total_memory
        capabilities["max_concurrent_jobs"] = min(len(gpu_lines), 4)
        capabilities["performance_score"], capabilities["supported_models"] = cls._gpu_tier(total_memory)

    @staticmethod
    def _apply_cpu_fallback(capabilities: dict[str, Any]) -> None:
        capabilities["supported_models"] = ["llama3.2-quantized"]
        capabilities["performance_score"] = 0.3
        capabilities["max_concurrent_jobs"] = 1

    @classmethod
    def assess_capabilities(cls) -> dict[str, Any]:
        """Assess available computational capabilities"""
        import subprocess

        capabilities = {
            "gpu_memory": 0,
            "supported_models": [],
            "performance_score": 0.0,
            "max_concurrent_jobs": 1,
            "gpu_count": 0,
            "compute_capability": "unknown",
        }

        try:
            # Try to detect GPU using nvidia-smi
            gpu_lines = cls._query_gpu_lines()
            if gpu_lines is None:
                logger.warning("nvidia-smi not available, using CPU-only capabilities")
                cls._apply_cpu_fallback(capabilities)
            else:
                cls._apply_gpu_capabilities(capabilities, gpu_lines)
                logger.info("GPU capabilities detected: %s", capabilities)

        except (subprocess.TimeoutExpired, FileNotFoundError) as e:
            logger.warning("GPU detection failed: %s, using CPU-only capabilities", e)
            cls._apply_cpu_fallback(capabilities)
        except (subprocess.SubprocessError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as e:
            logger.error("Error assessing capabilities: %s", e)
            cls._apply_cpu_fallback(capabilities)

        return capabilities

    def disable_dynamic_pricing(self) -> None:
        """Stop the dynamic-pricing loop without tearing down the provider.

        MEM-LATENT-BOUNDS-1 (#3860): previously the loop could only be
        stopped by flipping ``dynamic_pricing["enabled"]`` by hand or by
        ``__aexit__`` — a long-lived provider had no public off switch.
        Idempotent and safe to call without a running event loop.
        """
        if hasattr(self, "dynamic_pricing") and isinstance(self.dynamic_pricing, dict):
            self.dynamic_pricing["enabled"] = False
        task = self._pricing_task
        self._pricing_task = None
        if task is not None and not task.done():
            task.cancel()

    async def shutdown(self) -> None:
        """Release provider resources: stop pricing, close the market client,
        and fail still-running jobs into ``job_history``.

        Idempotent — ``__aexit__`` delegates here, and callers embedding the
        provider without a context manager can await it directly (#3860).
        """
        self.disable_dynamic_pricing()
        await self.market_client.close()

        # Fail any remaining running jobs and record them in history
        for job in list(self.active_jobs):
            if job.status == "running":
                job.status = "failed"
                logger.warning("Job %s marked as failed due to provider shutdown", job.job_id)
                self._finish_job(job)

    async def __aenter__(self) -> "ComputeProvider":
        """Async context manager entry - register provider and start services"""
        await super().__aenter__() if hasattr(super(), "__aenter__") else self.register()
        # Start dynamic pricing if enabled and no loop is already running
        if self.dynamic_pricing.get("enabled", False) and (self._pricing_task is None or self._pricing_task.done()):
            self._pricing_task = self._track_task(self._dynamic_pricing_loop())
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        """Async context manager exit - cleanup provider resources"""
        await self.shutdown()

        # Call parent cleanup
        if hasattr(super(), "__aexit__"):
            await super().__aexit__(exc_type, exc_val, exc_tb)

        if exc_type is not None:
            logger.error("Provider %s exiting with exception: %s", self.identity.id, exc_val)
        else:
            logger.info("Provider %s exiting normally. Total earnings: %s AITBC", self.identity.id, self.earnings)
