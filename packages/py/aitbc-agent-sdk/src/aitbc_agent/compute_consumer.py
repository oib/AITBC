"""
Compute Consumer Agent - for agents that consume computational resources
"""

import os
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from aitbc.aitbc_logging import get_logger
from aitbc.constants import COORDINATOR_API_PORT

from .agent import Agent, AgentCapabilities, AgentIdentity, generate_agent_address

logger = get_logger(__name__)

# MEM-LATENT-BOUNDS-1 (#3860): pending_jobs only shrank on an explicit
# cancel_job — a consumer that never cancels grew the list forever, and
# completed_jobs had no bound either. Both are capped; the oldest entries
# drop first (they are the least likely to still be cancellable).
_MAX_PENDING_JOBS = 1024
_MAX_COMPLETED_JOBS = 1024

# Coordinator-api JobView.state values (JobState StrEnum) after which a job
# can never run again — observed via get_job_status, never polled for.
_TERMINAL_JOB_STATES = frozenset({"COMPLETED", "FAILED", "CANCELED", "EXPIRED"})


def _append_bounded(items: list[Any], item: Any, maxlen: int) -> None:
    """Append ``item`` and drop the oldest entries past ``maxlen``."""
    items.append(item)
    if len(items) > maxlen:
        del items[: len(items) - maxlen]


@dataclass
class JobRequest:
    """Compute job request specification"""

    consumer_id: str
    job_type: str
    model_id: str | None = None
    input_data: dict[str, Any] | None = None
    requirements: dict[str, Any] | None = None
    # Total AIT cap sent as JobCreate.payment_amount — not a per-hour rate.
    max_price: Decimal = Decimal("0")
    priority: str = "normal"
    deadline: str | None = None
    job_id: str | None = None


@dataclass
class JobResult:
    """Result from a compute job"""

    job_id: str
    provider_id: str
    status: str  # "completed", "failed", "timeout"
    output: dict[str, Any] | None = None
    execution_time: float = 0.0
    cost: Decimal = Decimal("0")
    quality_score: float | None = None


class ComputeConsumer(Agent):
    """Agent that consumes computational resources from the network"""

    def __init__(
        self,
        identity: AgentIdentity,
        capabilities: AgentCapabilities,
        coordinator_url: str | None = None,
        auth_token: str | None = None,
        coordinator_api_url: str | None = None,
        api_key: str | None = None,
    ) -> None:
        super().__init__(identity, capabilities, coordinator_url, api_key=api_key)
        self.auth_token = auth_token
        # Job submit/status/cancel live on coordinator-api (/v1/jobs*), a
        # different service from the agent registry at coordinator_url
        # (agent-coordinator, /v1/agents/*). Default matches agent.py's
        # COORDINATOR_API_URL convention.
        self.coordinator_api_url = (
            coordinator_api_url or os.getenv("COORDINATOR_API_URL") or f"http://127.0.0.1:{COORDINATOR_API_PORT}"
        ).rstrip("/")
        self.pending_jobs: list[JobRequest] = []
        self.completed_jobs: list[JobResult] = []
        self._max_pending_jobs = _MAX_PENDING_JOBS
        self._max_completed_jobs = _MAX_COMPLETED_JOBS
        self.total_spent: Decimal = Decimal("0")

    @classmethod
    def create(
        cls,
        name: str,
        agent_type: str,
        capabilities: dict[str, Any],
        coordinator_url: str | None = None,
        auth_token: str | None = None,
        coordinator_api_url: str | None = None,
        api_key: str | None = None,
    ) -> "ComputeConsumer":
        """Create a new ComputeConsumer agent"""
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

        return cls(
            identity,
            agent_capabilities,
            coordinator_url=coordinator_url,
            auth_token=auth_token,
            coordinator_api_url=coordinator_api_url,
            api_key=api_key,
        )

    async def submit_job(
        self,
        job_type: str,
        input_data: dict[str, Any],
        requirements: dict[str, Any] | None = None,
        max_price: Decimal = Decimal("0"),
        buyer_address: str | None = None,
        provider_address: str | None = None,
    ) -> str:
        """Submit a compute job to the network via coordinator API"""
        job = JobRequest(
            consumer_id=self.identity.id,
            job_type=job_type,
            input_data=input_data,
            requirements=requirements or {},
            max_price=max_price,
        )
        logger.info("Job submitted: %s by %s", job_type, self.identity.id)

        headers = {}
        if self.auth_token:
            headers["Authorization"] = f"Bearer {self.auth_token}"

        buyer = buyer_address or self.identity.address

        payload: dict[str, Any] = {
            "consumer_id": job.consumer_id,
            "payload": {"type": job.job_type, **(job.input_data or {})},
            "constraints": job.requirements or {},
            # str(Decimal): httpx json= cannot serialize Decimal — the TypeError
            # was swallowed below and every nonzero-price submit returned a
            # synthetic job_ id while the job never left pending_jobs (#1635).
            # The coordinator's JobCreate.payment_amount is Decimal|None and
            # parses the string exactly.
            "payment_amount": str(job.max_price),
            "payment_currency": "AIT",
            "ttl_seconds": 900,
        }
        if buyer:
            payload["buyer_address"] = buyer
        if provider_address:
            payload["provider_address"] = provider_address

        # Submit to coordinator for matching. The job is only tracked in
        # pending_jobs after the coordinator accepts it — appending before
        # the HTTP call left phantom pending jobs (and fake job_ ids) on
        # every transport/serialization failure.
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{self.coordinator_api_url}/v1/jobs",
                    json=payload,
                    headers=headers,
                    timeout=30,
                )
                if response.status_code == 201:
                    result = response.json()
                    job_id = result.get("job_id")
                    if not job_id:
                        logger.error("Coordinator accepted job but returned no job_id: %s", result)
                        return ""
                    job.job_id = job_id
                    _append_bounded(self.pending_jobs, job, self._max_pending_jobs)
                    return job_id
                logger.error("Failed to submit job to coordinator: %s %s", response.status_code, response.text)
                return ""
        except (httpx.HTTPError, ValueError, TypeError, AttributeError, RuntimeError, OSError) as e:
            logger.error("Error submitting job to coordinator: %s", e)
            return ""

    async def get_job_status(self, job_id: str) -> dict[str, Any]:
        """Query coordinator for job status"""
        headers = {}
        if self.auth_token:
            headers["Authorization"] = f"Bearer {self.auth_token}"

        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"{self.coordinator_api_url}/v1/jobs/{job_id}",
                    headers=headers,
                    timeout=30,
                )
                if response.status_code == 200:
                    view = response.json()
                    self._drop_terminal_pending(job_id, view)
                    return view
                else:
                    return {"job_id": job_id, "status": "error", "error": f"HTTP {response.status_code}"}
        except (httpx.HTTPError, ValueError, TypeError, AttributeError, RuntimeError, OSError) as e:
            logger.error("Error querying job status: %s", e)
            return {"job_id": job_id, "status": "error", "error": str(e)}

    def _drop_terminal_pending(self, job_id: str, view: dict[str, Any]) -> None:
        """Remove ``job_id`` from pending_jobs when its observed state is terminal.

        ``get_job_status`` is the only status read the SDK performs; when
        the coordinator reports a terminal JobState the job can never be
        cancelled again, so keeping it in pending_jobs is pure leak (#3860).
        Non-terminal or unrecognised states leave tracking untouched.
        """
        state = str(view.get("state") or view.get("status") or "").upper()
        if state in _TERMINAL_JOB_STATES:
            self.pending_jobs = [j for j in self.pending_jobs if j.job_id != job_id]

    async def cancel_job(self, job_id: str) -> bool:
        """Cancel a job via coordinator-api's ``POST /v1/jobs/{id}/cancel``.

        Returns True only when the coordinator accepts the cancel (HTTP 200);
        404 (unknown job) and 409 (not cancelable) return False, as do
        transport errors — a False means the job may still be running and
        billed, which callers must not mistake for success.
        """
        headers = {}
        if self.auth_token:
            headers["Authorization"] = f"Bearer {self.auth_token}"

        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{self.coordinator_api_url}/v1/jobs/{job_id}/cancel",
                    headers=headers,
                    timeout=30,
                )
            if response.status_code == 200:
                logger.info("Job cancelled: %s", job_id)
                self.pending_jobs = [j for j in self.pending_jobs if j.job_id != job_id]
                return True
            if response.status_code in (404, 409):
                logger.info("Job %s not cancelable: HTTP %s", job_id, response.status_code)
            else:
                logger.error("Failed to cancel job %s: %s %s", job_id, response.status_code, response.text)
            return False
        except (httpx.HTTPError, ValueError, TypeError, AttributeError, RuntimeError, OSError) as e:
            logger.error("Error cancelling job %s: %s", job_id, e)
            return False

    def get_spending_summary(self) -> dict[str, Any]:
        """Get spending summary"""
        return {
            "total_spent": str(self.total_spent),
            "completed_jobs": len(self.completed_jobs),
            "pending_jobs": len(self.pending_jobs),
        }

    async def __aenter__(self) -> "ComputeConsumer":
        """Async context manager entry - register consumer"""
        await self.register() if hasattr(self, "register") else None
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        """Async context manager exit - cancel pending jobs and close the client"""
        for job in list(self.pending_jobs):
            if job.job_id:
                await self.cancel_job(job.job_id)
        await self.http_client.close()

        if exc_type is not None:
            logger.error("Consumer %s exiting with exception: %s", self.identity.id, exc_val)
        else:
            logger.info("Consumer %s exiting normally. Total spent: %s AITBC", self.identity.id, self.total_spent)
