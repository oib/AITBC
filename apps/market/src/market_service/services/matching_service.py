"""Market matching service for matching GPU providers with consumers"""

import math
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from aitbc.aitbc_logging import get_logger
from aitbc.market import OfferStatus
from aitbc.utils.chain_id import resolve_chain_id

from ..config import settings
from ..domain.market import MarketOffer
from ..domain.offer_status import spellings_of
from .market_service import max_page_size, offer_reservation_ttl_seconds
from aitbc_errors import AITBCError

logger = get_logger(__name__)

# Expected failure surface for the task-submission fallback below: HTTP/RPC
# I/O (httpx), response JSON decode (ValueError), sqlalchemy commit errors,
# lazy-import and data-shape errors. RuntimeError covers abort-style raises;
# genuine BaseExceptions still propagate (#1862).
_OPS_ERRORS = (
    ImportError,
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    httpx.HTTPError,
    SQLAlchemyError,
    AITBCError,
)


def _coordinator_submit_url() -> str:
    """The agent-coordinator task-submit endpoint for the configured base.

    #4538: the coordinator mounts every router under ``/v1``
    (``app.include_router(router, prefix="/v1")``), so posting to
    ``{base}/tasks/submit`` always 404s — the match/hire leg never reached
    execution. A base already ending in ``/v1`` (or ``/v1/``) is used
    as-is so a deployment that carries the prefix in the configured URL
    does not get it doubled.
    """
    base = settings.agent_coordinator_url.rstrip("/")
    if not base.endswith("/v1"):
        base = f"{base}/v1"
    return f"{base}/tasks/submit"


def _coordinator_headers() -> dict[str, str]:
    """Service-to-service credential for the coordinator submit call (#4538).

    The coordinator's default ``AGENT_MSG_SIGNATURE_MODE=enforce`` rejects
    anonymous submissions with 401. The shared operator key resolves to the
    hub-coordinator principal — the designed path for hub tooling that
    pre-dates per-agent credentials. When no key is configured the call
    goes out uncredentialed, which still passes on a coordinator running
    the explicit ``disabled`` migration escape hatch.
    """
    if settings.agent_coordinator_api_key:
        return {"X-Api-Key": settings.agent_coordinator_api_key}
    return {}


class MatchingService:
    """Service for matching GPU offers with consumer bids"""

    def __init__(self, session: AsyncSession):
        self.session = session
        self._http_client: httpx.AsyncClient | None = None

    def _ensure_client(self) -> httpx.AsyncClient:
        """Lazily create a shared HTTP client for coordinator calls."""
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(timeout=10)
        return self._http_client

    async def aclose(self) -> None:
        """Close the shared HTTP client."""
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None

    async def find_best_match(
        self,
        bid_requirements: dict[str, Any],
        max_price: Decimal | None = None,
        preferred_region: str | None = None,
        min_gpu_memory: int | None = None,
        required_gpu_model: str | None = None,
    ) -> dict[str, Any] | None:
        """
        Find the best matching offer for a bid based on requirements

        Args:
            bid_requirements: Bid requirements (capacity, duration, etc.)
            max_price: Maximum price per hour willing to pay
            preferred_region: Preferred region for GPU location
            min_gpu_memory: Minimum GPU memory in GB
            required_gpu_model: Specific GPU model required

        Returns:
            Best matching offer as dict, or None if no match found
        """
        try:
            logger.info("Finding best match for bid requirements: %s", bid_requirements.keys())
            # Match every stored spelling that means AVAILABLE ("available",
            # "open", ...) — filtering on the canonical word alone hides
            # legacy-spelled offers (#1442). Bounded like every other list
            # read: the matcher only ever needs the head of the ordering
            # (#1445).
            stmt = select(MarketOffer).where(col(MarketOffer.status).in_(spellings_of(OfferStatus.AVAILABLE)))
            # #1566: a NULL price_per_hour can never be priced — exclude it
            # unconditionally. Gating this on max_price let priceless offers
            # sort first under ORDER BY price ASC (SQLite sorts NULLs ahead of
            # every value) and win "best match" whenever no max_price was given.
            stmt = stmt.where(MarketOffer.price_per_hour.isnot(None))  # type: ignore
            if max_price is not None:
                stmt = stmt.where(MarketOffer.price_per_hour <= max_price)  # type: ignore
            if preferred_region:
                stmt = stmt.where(MarketOffer.region == preferred_region)
            if min_gpu_memory is not None:
                stmt = stmt.where(MarketOffer.gpu_memory_gb.isnot(None))  # type: ignore
                stmt = stmt.where(MarketOffer.gpu_memory_gb >= min_gpu_memory)  # type: ignore
            if required_gpu_model:
                stmt = stmt.where(MarketOffer.gpu_model == required_gpu_model)
            stmt = stmt.order_by(MarketOffer.price_per_hour.asc(), MarketOffer.capacity.desc())  # type: ignore[union-attr,attr-defined]
            stmt = stmt.limit(max_page_size())
            result = await self.session.execute(stmt)
            offers = result.scalars().all()
            if not offers:
                logger.info("No matching offers found")
                return None
            best_offer = offers[0]
            logger.info("Found best match: offer_id=%s, price=%s", best_offer.id, best_offer.price_per_hour)
            return {
                "id": best_offer.id,
                "provider": best_offer.provider,
                "capacity": best_offer.capacity,
                "price": best_offer.price,
                "price_per_hour": best_offer.price_per_hour,
                "gpu_model": best_offer.gpu_model,
                "gpu_memory_gb": best_offer.gpu_memory_gb,
                "gpu_count": best_offer.gpu_count,
                "region": best_offer.region,
                "match_score": self._calculate_match_score(best_offer, bid_requirements),
            }
        except Exception as e:
            logger.error("Error in find_best_match: %s: %s", type(e).__name__, str(e))
            raise

    @staticmethod
    def _validate_match_requirements(requirements: dict[str, Any]) -> None:
        """#2619: parse-check the numerics _calculate_match_score consumes —
        run before the offer claim so bad input leaves no reservation."""
        raw_max = requirements.get("max_price")
        if raw_max is not None:
            try:
                parsed = Decimal(str(raw_max))
            except Exception as exc:
                raise ValueError("requirements.max_price must be a finite number") from exc
            if not parsed.is_finite() or parsed < 0:
                raise ValueError("requirements.max_price must be a non-negative finite number")
        raw_cap = requirements.get("capacity")
        if raw_cap is not None:
            try:
                cap = Decimal(str(raw_cap))
            except Exception as exc:
                raise ValueError("requirements.capacity must be a finite number") from exc
            if not cap.is_finite() or cap <= 0:
                raise ValueError("requirements.capacity must be a positive finite number")
            # #2849: validation used to parse a COPY — a string capacity
            # ('4') passed here then TypeError'd in _calculate_match_score
            # (offer.capacity / '4') AFTER the offer CAS commit and the
            # coordinator submit. Coerce in place so every downstream
            # consumer sees a number; float is JSON-safe for the task
            # payload (capacity is a GPU count, not money). A Decimal that
            # overflows float ('1e999') would serialize as Infinity —
            # reject it here instead.
            cap_f = float(cap)
            if not math.isfinite(cap_f):
                raise ValueError("requirements.capacity must be a positive finite number")
            requirements["capacity"] = cap_f

    def _calculate_match_score(self, offer: MarketOffer, requirements: dict[str, Any]) -> float:
        """
        Calculate a match score for an offer based on requirements

        Args:
            offer: Market offer
            requirements: Bid requirements

        Returns:
            Match score between 0.0 and 1.0
        """
        score = 1.0
        if requirements.get("max_price"):
            max_price_val = Decimal(str(requirements["max_price"]))
            offer_price = offer.price_per_hour or Decimal("0")
            price_ratio = float(offer_price / max_price_val) if max_price_val > 0 else 0.0
            score *= 1.0 - price_ratio * 0.3
        if requirements.get("capacity"):
            capacity_ratio = min(offer.capacity / requirements["capacity"], 2.0)
            score *= 0.7 + capacity_ratio * 0.15
        if requirements.get("preferred_region") and offer.region == requirements["preferred_region"]:
            score *= 1.1
        return min(max(score, 0.0), 1.0)

    async def _claim_available_offer(
        self, offers: Sequence[MarketOffer], reservation_ttl_seconds: int | None = None
    ) -> MarketOffer | None:
        """CAS-claim the first still-AVAILABLE candidate (#1424 item 6).

        The conditional UPDATE ... WHERE status IN (available spellings) is
        the compare-and-swap: rowcount != 1 means another matcher (or a
        booking/cancel) won the row, so fall through to the next candidate.
        The #1554 reservation deadline rides in the same write so the claim
        and the sweeper TTL land atomically. ``reservation_ttl_seconds``
        overrides the shared offer TTL — match reservations get their own,
        shorter horizon (#2612).
        """
        ttl = offer_reservation_ttl_seconds() if reservation_ttl_seconds is None else reservation_ttl_seconds
        reserved_until = (datetime.now(UTC) + timedelta(seconds=ttl)).isoformat()
        for candidate in offers:
            claim_attrs = dict(candidate.attributes or {})
            claim_attrs["_reserved_until"] = reserved_until
            claim = await self.session.execute(
                update(MarketOffer)
                .where(
                    col(MarketOffer.id) == candidate.id,
                    col(MarketOffer.status).in_(spellings_of(OfferStatus.AVAILABLE)),
                )
                .values(status=OfferStatus.RESERVED.value, attributes=claim_attrs)
            )
            if getattr(claim, "rowcount", 0) == 1:
                return candidate
        return None

    async def match_and_assign(
        self,
        requirements: dict[str, Any],
        max_price: Decimal | None = None,
        preferred_region: str | None = None,
        chain_id: str | None = None,
        buyer_address: str | None = None,
        reservation_ttl_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Match a compute request to the best available GPU offer (v0.6.6).

        Implements price-time priority: offers are sorted by price (ascending)
        then by registration time (oldest first). The best match is reserved
        via OfferFSM and a task is submitted to the agent-coordinator.

        Returns a dict with the match details, task_id, and escrow_id.
        """
        try:
            # #2619: validate the requirement numerics BEFORE any offer is
            # claimed — _calculate_match_score parses them after the CAS
            # commit, so garbage used to 500 with the offer already
            # reserved and the coordinator task submitted.
            self._validate_match_requirements(requirements)
            # Price-time priority: order by price asc, then created_at asc (oldest first)
            # Same alias-aware status filter as find_best_match (#1442), same
            # bound (#1445) — the matcher only consumes offers[0].
            stmt = select(MarketOffer).where(col(MarketOffer.status).in_(spellings_of(OfferStatus.AVAILABLE)))
            # #1566: NULL price_per_hour offers are unpriceable — exclude them
            # unconditionally (see find_best_match); NULLs sort first in SQLite.
            stmt = stmt.where(MarketOffer.price_per_hour.isnot(None))  # type: ignore
            if max_price is not None:
                stmt = stmt.where(MarketOffer.price_per_hour <= max_price)  # type: ignore
            if preferred_region:
                stmt = stmt.where(MarketOffer.region == preferred_region)
            if chain_id:
                stmt = stmt.where(MarketOffer.chain_id == chain_id)
            stmt = stmt.order_by(
                MarketOffer.price_per_hour.asc(),  # type: ignore[union-attr]
                MarketOffer.created_at.asc(),  # type: ignore[attr-defined]
            )
            stmt = stmt.limit(max_page_size())
            result = await self.session.execute(stmt)
            offers = result.scalars().all()
            if not offers:
                logger.info("No matching offers found for requirements (chain_id=%s)", chain_id)
                return {"status": "no_match", "chain_id": chain_id}

            # Reserve via compare-and-swap (#1424 item 6): the SELECT above
            # only found AVAILABLE candidates — two concurrent matches could
            # both pick the same offer and both reserve it. Committed before
            # the coordinator call, matching the previous semantics.
            best_offer = await self._claim_available_offer(offers, reservation_ttl_seconds)
            if best_offer is None:
                logger.info("No matching offers left to reserve (chain_id=%s)", chain_id)
                return {"status": "no_match", "chain_id": chain_id}
            await self.session.commit()
            # The CAS bypassed the ORM — refresh so the in-memory row (and
            # same-session readers) sees 'reserved', not the stale spelling.
            await self.session.refresh(best_offer)

            # Submit task to agent-coordinator
            task_id = None
            escrow_id = None
            job_id = None
            try:
                task_payload: dict[str, Any] = {
                    "task_data": {
                        "chain_id": chain_id or best_offer.chain_id or settings.default_chain_id or resolve_chain_id(),
                        "offer_id": best_offer.id,
                        "provider": best_offer.provider,
                        # #2612: the signed buyer the match is bound to —
                        # the coordinator/escrow leg can bill this identity.
                        "buyer_address": buyer_address,
                        "price_per_hour": str(best_offer.price_per_hour) if best_offer.price_per_hour is not None else None,
                        "requirements": requirements,
                    },
                    "priority": "normal",
                    "requirements": requirements,
                    "chain_id": chain_id or best_offer.chain_id or settings.default_chain_id or resolve_chain_id(),
                    "payment": None,
                }
                if max_price is not None:
                    task_payload["task_data"]["max_price"] = str(max_price)
                client = self._ensure_client()
                resp = await client.post(
                    _coordinator_submit_url(),
                    json=task_payload,
                    headers=_coordinator_headers(),
                )
                resp.raise_for_status()
                task_data = resp.json()
                task_id = task_data.get("task_id")
                escrow_id = task_data.get("escrow_id")
                # v0.10.1: job_id is the preferred identifier for escrow verification
                job_id = task_data.get("job_id") or escrow_id
            except _OPS_ERRORS as e:
                logger.warning("Failed to submit task to agent-coordinator: %s", e)
                # Release the reservation so the offer does not stay stuck.
                # The CAS wrote 'reserved'; the in-memory row still holds the
                # pre-claim spelling, so write the canonical AVAILABLE word.
                best_offer.status = OfferStatus.AVAILABLE.value
                released_attrs = dict(best_offer.attributes or {})
                released_attrs.pop("_reserved_until", None)
                best_offer.attributes = released_attrs
                await self.session.commit()
                # #2620: a failed task submit is a failed match — never
                # report "matched" with null task/escrow/job ids.
                return {
                    "status": "no_match",
                    "chain_id": chain_id,
                    "offer_id": best_offer.id,
                    "error": f"coordinator task submission failed: {e}",
                }

            logger.info(
                "Matched offer %s (price=%s) for chain_id=%s, task_id=%s",
                best_offer.id,
                best_offer.price_per_hour,
                chain_id,
                task_id,
            )
            return {
                "status": "matched",
                "offer_id": best_offer.id,
                "provider": best_offer.provider,
                "buyer_address": buyer_address,
                "price_per_hour": best_offer.price_per_hour,
                "gpu_model": best_offer.gpu_model,
                "region": best_offer.region,
                "chain_id": best_offer.chain_id,
                "task_id": task_id,
                "escrow_id": escrow_id,
                "job_id": job_id,
                "match_score": self._calculate_match_score(best_offer, requirements),
            }
        except Exception as e:
            logger.error("Error in match_and_assign: %s: %s", type(e).__name__, str(e))
            raise
