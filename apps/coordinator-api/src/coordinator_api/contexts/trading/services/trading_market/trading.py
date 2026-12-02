"""
Agent-to-Agent Trading Protocol Service
Implements P2P trading, matching, negotiation, and settlement systems
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, TypedDict
from uuid import uuid4

from sqlalchemy import func
from sqlmodel import Session, col, or_, select

from aitbc.aitbc_logging import get_logger
from aitbc.utils.json_utils import to_jsonable

from ...domain.trading import (
    NegotiationStatus,
    SettlementType,
    TradeAgreement,
    TradeMatch,
    TradeNegotiation,
    TradeRequest,
    TradeStatus,
    TradeType,
)
from ....market.domain.gpu_market import GPURegistry
from ....reputation.domain.reputation import AgentReputation
from starlette.concurrency import run_in_threadpool

logger = get_logger(__name__)


def _as_aware_utc(dt: datetime) -> datetime:
    """Normalize ORM datetimes for comparison against ``datetime.now(UTC)``."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _json_safe(value: Any) -> Any:
    """Recursively convert a value into JSON-column-safe types.

    Trade JSON columns (seller_offer/proposed_terms/current_terms/...) must
    not receive datetime/Decimal objects — SQLAlchemy's JSON type raises
    TypeError on commit (#1326). Delegates to the shared encoder
    (``aitbc.utils.json_utils.to_jsonable``, #1585): Decimal serializes as
    str to preserve precision (no-float-money); datetime/date as ISO
    strings; UUID/Enum/bytes/sets handled the same way fleet-wide.
    """
    return to_jsonable(value)


class MatchingEngine:
    """Advanced agent matching and routing algorithms"""

    def __init__(self) -> None:
        self.weights = {  # not-money: ratio, threshold or configuration default — not an amount of money
            "price": 0.25,
            "specifications": 0.2,
            "timing": 0.15,
            "reputation": 0.15,
            "geography": 0.1,
            "availability": 0.1,
            "service_level": 0.05,
        }
        self.min_match_score = 60.0
        self.max_matches_per_request = 10
        self.match_expiry_hours = 24

    def calculate_price_compatibility(self, buyer_budget: dict[str, Any], seller_price: float | Decimal) -> float:
        """Calculate price compatibility score (0-100)"""
        # not-money: all three are narrowed to score budget fit, not to settle anything.
        # The return is a 0-100 compatibility weighted at 0.25 into a match score, and
        # float("inf") is the unbounded-budget sentinel.
        min_budget = float(buyer_budget.get("min", 0))
        max_budget = float(buyer_budget.get("max", float("inf")))  # not-money: scoring, see above
        seller_price = float(seller_price)  # not-money: scoring, see above
        if seller_price < min_budget:
            return 0.0
        elif seller_price > max_budget:
            return 0.0
        else:
            if max_budget == float("inf"):
                return 100.0
            budget_range = max_budget - min_budget
            if budget_range == 0:
                return 100.0
            price_position = (seller_price - min_budget) / budget_range
            center_preference = 1.0 - abs(price_position - 0.5) * 2
            return center_preference * 100.0

    def calculate_specification_compatibility(self, buyer_specs: dict[str, Any], seller_specs: dict[str, Any]) -> float:
        """Calculate specification compatibility score (0-100)"""
        if not buyer_specs or not seller_specs:
            return 50.0
        compatibility_scores = []
        common_keys = set(buyer_specs.keys()) & set(seller_specs.keys())
        for key in common_keys:
            buyer_value = buyer_specs[key]
            seller_value = seller_specs[key]
            if isinstance(buyer_value, int | float) and isinstance(seller_value, int | float):
                if buyer_value == seller_value:
                    score = 100.0
                elif buyer_value > seller_value:
                    # #1373: buyer_value may be 0 with a negative seller_value —
                    # the ratio is undefined; score the mismatch as 0.
                    score = max(0, 100 - (buyer_value - seller_value) / buyer_value * 100) if buyer_value != 0 else 0.0
                else:
                    score = 100.0
            elif isinstance(buyer_value, str) and isinstance(seller_value, str):
                score = 100.0 if buyer_value.lower() == seller_value.lower() else 0.0
            elif isinstance(buyer_value, list) and isinstance(seller_value, list):
                buyer_set = set(buyer_value)
                seller_set = set(seller_value)
                intersection = buyer_set & seller_set
                if buyer_set:
                    score = len(intersection) / len(buyer_set) * 100.0
                else:
                    score = 0.0
            else:
                score = 100.0 if buyer_value == seller_value else 0.0
            compatibility_scores.append(score)
        if compatibility_scores:
            return sum(compatibility_scores) / len(compatibility_scores)
        else:
            return 50.0

    def calculate_timing_compatibility(self, buyer_timing: dict[str, Any], seller_timing: dict[str, Any]) -> float:
        """Calculate timing compatibility score (0-100)"""
        buyer_start = buyer_timing.get("start_time")
        buyer_end = buyer_timing.get("end_time")
        seller_start = seller_timing.get("start_time")
        seller_end = seller_timing.get("end_time")
        if not buyer_start or not seller_start:
            return 80.0
        if buyer_end and seller_end:
            overlap = max(0, min(buyer_end, seller_end) - max(buyer_start, seller_start))
            total_time = min(buyer_end - buyer_start, seller_end - seller_start)
            if total_time > 0:
                return overlap / total_time * 100.0  # type: ignore[no-any-return]
            else:
                return 0.0
        else:
            time_diff = abs((buyer_start - seller_start).total_seconds())
            hours_diff = time_diff / 3600
            if hours_diff <= 1:
                return 100.0
            elif hours_diff <= 6:
                return 80.0
            elif hours_diff <= 24:
                return 60.0
            else:
                return 40.0

    def calculate_reputation_compatibility(self, buyer_reputation: float, seller_reputation: float) -> float:
        """Calculate reputation compatibility score (0-100)"""
        avg_reputation = (buyer_reputation + seller_reputation) / 2
        normalized_avg = min(100.0, avg_reputation / 10.0)
        return normalized_avg

    def calculate_geographic_compatibility(
        self,
        buyer_regions: list[str],
        seller_regions: list[str],
        buyer_excluded: list[str] | None = None,
        seller_excluded: list[str] | None = None,
    ) -> float:
        """Calculate geographic compatibility score (0-100)"""
        buyer_excluded = buyer_excluded or []
        seller_excluded = seller_excluded or []
        if seller_regions and any(region in buyer_excluded for region in seller_regions):
            return 0.0
        if buyer_regions and any(region in seller_excluded for region in buyer_regions):
            return 0.0
        if buyer_regions and seller_regions:
            buyer_set = set(buyer_regions)
            seller_set = set(seller_regions)
            intersection = buyer_set & seller_set
            if buyer_set:
                return len(intersection) / len(buyer_set) * 100.0
            else:
                return 20.0
        elif buyer_regions or seller_regions:
            return 60.0
        else:
            return 80.0

    def calculate_overall_match_score(
        self, buyer_request: TradeRequest, seller_offer: dict[str, Any], seller_reputation: float
    ) -> dict[str, Any]:
        """Calculate overall match score with detailed breakdown"""
        seller_price = seller_offer.get("price", 0)
        seller_specs = seller_offer.get("specifications", {})
        seller_timing = seller_offer.get("timing", {})
        seller_regions = seller_offer.get("regions", [])
        price_score = self.calculate_price_compatibility(buyer_request.budget_range, seller_price)
        spec_score = self.calculate_specification_compatibility(buyer_request.specifications, seller_specs)
        timing_score = self.calculate_timing_compatibility(buyer_request.requirements.get("timing", {}), seller_timing)
        buyer_reputation = 500.0
        reputation_score = self.calculate_reputation_compatibility(buyer_reputation, seller_reputation)
        geography_score = self.calculate_geographic_compatibility(
            buyer_request.preferred_regions, seller_regions, buyer_request.excluded_regions
        )
        overall_score = (
            price_score * self.weights["price"]
            + spec_score * self.weights["specifications"]
            + timing_score * self.weights["timing"]
            + reputation_score * self.weights["reputation"]
            + geography_score * self.weights["geography"]
        ) * 100
        return {
            "overall_score": min(100.0, max(0.0, overall_score)),
            "price_compatibility": price_score,
            "specification_compatibility": spec_score,
            "timing_compatibility": timing_score,
            "reputation_compatibility": reputation_score,
            "geographic_compatibility": geography_score,
            "confidence_level": min(1.0, overall_score / 100.0),
        }

    def find_matches(
        self, trade_request: TradeRequest, seller_offers: list[dict[str, Any]], seller_reputations: dict[str, float]
    ) -> list[dict[str, Any]]:
        """Find best matching sellers for a trade request"""
        matches = []
        for seller_offer in seller_offers:
            seller_id = seller_offer.get("agent_id")
            seller_reputation = seller_reputations.get(seller_id, 500.0)  # type: ignore[arg-type]
            match_result = self.calculate_overall_match_score(trade_request, seller_offer, seller_reputation)
            if match_result["overall_score"] >= self.min_match_score:
                matches.append(
                    {
                        "seller_agent_id": seller_id,
                        "seller_offer": seller_offer,
                        "match_score": match_result["overall_score"],
                        "confidence_level": match_result["confidence_level"],
                        "compatibility_breakdown": match_result,
                    }
                )
        matches.sort(key=lambda x: x["match_score"], reverse=True)
        return matches[: self.max_matches_per_request]


class NegotiationSystem:
    """Automated negotiation system for trade agreements"""

    def __init__(self) -> None:
        self.strategies = {
            "aggressive": {
                "price_tolerance": 0.05,
                "concession_rate": 0.02,
                "max_rounds": 3,
            },  # not-money: ratio, threshold or configuration default — not an amount of money
            "balanced": {
                "price_tolerance": 0.1,
                "concession_rate": 0.05,
                "max_rounds": 5,
            },  # not-money: ratio, threshold or configuration default — not an amount of money
            "cooperative": {
                "price_tolerance": 0.15,
                "concession_rate": 0.08,
                "max_rounds": 7,
            },  # not-money: ratio, threshold or configuration default — not an amount of money
        }
        self.response_timeout_minutes = 60
        self.max_negotiation_hours = 24

    def generate_initial_offer(self, buyer_request: TradeRequest, seller_offer: dict[str, Any]) -> dict[str, Any]:
        """Generate initial negotiation offer"""
        # initial_price is an amount that goes out as an offer, unlike the budget-fit score
        # above, so the whole calculation stays in Decimal.
        buyer_min = Decimal(str(buyer_request.budget_range.get("min", 0)))
        buyer_max = Decimal(str(buyer_request.budget_range.get("max", "Infinity")))
        seller_price = Decimal(str(seller_offer.get("price", 0)))
        if buyer_max.is_infinite():
            initial_price = (buyer_min + seller_price) / 2
        else:
            initial_price = (buyer_min + buyer_max + seller_price) / 3
        initial_offer = {  # not-money: ratio, threshold or configuration default — not an amount of money
            "price": initial_price,
            "specifications": self.merge_specifications(buyer_request.specifications, seller_offer.get("specifications", {})),
            "timing": self.negotiate_timing(buyer_request.requirements.get("timing", {}), seller_offer.get("timing", {})),
            "service_level": self.determine_service_level(
                buyer_request.service_level_required, seller_offer.get("service_level", "standard")
            ),
            "payment_terms": {
                "settlement_type": "escrow",
                "payment_schedule": "milestone",
                "advance_payment": 0.2,
            },  # not-money: ratio, threshold or configuration default — not an amount of money
            "delivery_terms": {
                "start_time": self.negotiate_start_time(
                    buyer_request.start_time, seller_offer.get("timing", {}).get("start_time")
                ),
                "duration": self.negotiate_duration(
                    buyer_request.duration_hours, seller_offer.get("timing", {}).get("duration_hours")
                ),
            },
        }
        return initial_offer

    def merge_specifications(self, buyer_specs: dict[str, Any], seller_specs: dict[str, Any]) -> dict[str, Any]:
        """Merge buyer and seller specifications"""
        merged = {}
        for key, value in buyer_specs.items():
            merged[key] = value
        for key, value in seller_specs.items():
            if key not in merged:
                merged[key] = value
            elif isinstance(value, int | float) and isinstance(merged[key], int | float):
                merged[key] = max(merged[key], value)
        return merged

    def negotiate_timing(self, buyer_timing: dict[str, Any], seller_timing: dict[str, Any]) -> dict[str, Any]:
        """Negotiate timing requirements"""
        negotiated = {}
        buyer_start = buyer_timing.get("start_time")
        seller_start = seller_timing.get("start_time")
        if buyer_start and seller_start:
            negotiated["start_time"] = max(buyer_start, seller_start)
        elif buyer_start:
            negotiated["start_time"] = buyer_start
        elif seller_start:
            negotiated["start_time"] = seller_start
        buyer_duration = buyer_timing.get("duration_hours")
        seller_duration = seller_timing.get("duration_hours")
        if buyer_duration and seller_duration:
            negotiated["duration_hours"] = min(buyer_duration, seller_duration)
        elif buyer_duration:
            negotiated["duration_hours"] = buyer_duration
        elif seller_duration:
            negotiated["duration_hours"] = seller_duration
        return negotiated

    def determine_service_level(self, buyer_required: str, seller_offered: str) -> str:
        """Determine appropriate service level"""
        levels = ["basic", "standard", "premium"]
        if levels.index(buyer_required) > levels.index(seller_offered):
            return buyer_required
        else:
            return seller_offered

    def negotiate_start_time(self, buyer_time: datetime | None, seller_time: datetime | str | None) -> datetime | None:
        """Negotiate start time"""
        # seller_offer arrives JSON-round-tripped (ISO strings) on the
        # negotiation path — coerce back before comparing (#1326).
        if isinstance(seller_time, str):
            seller_time = datetime.fromisoformat(seller_time)
        if buyer_time and seller_time:
            return max(buyer_time, seller_time)
        elif buyer_time:
            return buyer_time
        elif seller_time:
            return seller_time
        else:
            return None

    def negotiate_duration(self, buyer_duration: int | None, seller_duration: int | None) -> int | None:
        """Negotiate duration in hours"""
        if buyer_duration and seller_duration:
            return min(buyer_duration, seller_duration)
        elif buyer_duration:
            return buyer_duration
        elif seller_duration:
            return seller_duration
        else:
            return None

    def calculate_concession(
        self, current_offer: dict[str, Any], previous_offer: dict[str, Any], strategy: str, round_number: int
    ) -> dict[str, Any]:
        """Calculate concession based on negotiation strategy"""
        strategy_config = self.strategies.get(strategy, self.strategies["balanced"])
        concession_rate = strategy_config["concession_rate"]
        if "price" in current_offer and "price" in previous_offer:
            price_diff = previous_offer["price"] - current_offer["price"]
            concession = price_diff * concession_rate
            new_offer = current_offer.copy()
            new_offer["price"] = current_offer["price"] + concession
            return new_offer
        return current_offer

    def evaluate_offer(self, offer: dict[str, Any], requirements: dict[str, Any], strategy: str) -> dict[str, Any]:
        """Evaluate if an offer should be accepted"""
        strategy_config = self.strategies.get(strategy, self.strategies["balanced"])
        price_tolerance = strategy_config["price_tolerance"]
        if "price" in offer and "budget_range" in requirements:
            # not-money: a negotiation heuristic producing an accept/reject recommendation
            # rather than an amount, over untyped offer dicts; float("inf") is the
            # unbounded-budget sentinel. It has no callers.
            budget_min = float(requirements["budget_range"].get("min", 0))
            budget_max = float(requirements["budget_range"].get("max", float("inf")))  # not-money: see above
            if offer["price"] < budget_min:
                return {"should_accept": False, "reason": "price_below_minimum"}
            elif budget_max != float("inf") and offer["price"] > budget_max:
                return {"should_accept": False, "reason": "price_above_maximum"}
            if budget_max != float("inf"):
                price_position = (offer["price"] - budget_min) / (budget_max - budget_min)
                if price_position <= 1.0 - price_tolerance:
                    return {"should_accept": True, "reason": "price_within_tolerance"}
        if "specifications" in offer and "specifications" in requirements:
            spec_compatibility = self.calculate_spec_compatibility(requirements["specifications"], offer["specifications"])
            if spec_compatibility < 70.0:
                return {"should_accept": False, "reason": "specifications_incompatible"}
        return {"should_accept": True, "reason": "acceptable_offer"}

    def calculate_spec_compatibility(self, required_specs: dict[str, Any], offered_specs: dict[str, Any]) -> float:
        """Calculate specification compatibility (reused from matching engine)"""
        if not required_specs or not offered_specs:
            return 50.0
        compatibility_scores = []
        common_keys = set(required_specs.keys()) & set(offered_specs.keys())
        for key in common_keys:
            required_value = required_specs[key]
            offered_value = offered_specs[key]
            if isinstance(required_value, int | float) and isinstance(offered_value, int | float):
                if offered_value >= required_value:
                    score = 100.0
                else:
                    score = offered_value / required_value * 100.0
            else:
                score = 100.0 if str(required_value).lower() == str(offered_value).lower() else 0.0
            compatibility_scores.append(score)
        return sum(compatibility_scores) / len(compatibility_scores) if compatibility_scores else 50.0


class _SettlementConfig(TypedDict):
    requires_escrow: bool
    processing_time: int
    fee_rate: Decimal


class SettlementLayer:
    """Secure settlement and escrow system"""

    def __init__(self) -> None:
        self.settlement_types: dict[str, _SettlementConfig] = {
            "immediate": {"requires_escrow": False, "processing_time": 0, "fee_rate": Decimal("0.01")},
            "escrow": {"requires_escrow": True, "processing_time": 5, "fee_rate": Decimal("0.02")},
            "milestone": {"requires_escrow": True, "processing_time": 10, "fee_rate": Decimal("0.025")},
            "subscription": {"requires_escrow": False, "processing_time": 2, "fee_rate": Decimal("0.015")},
        }
        self.escrow_release_conditions = {
            "delivery_confirmed": {
                "requires_buyer_confirmation": True,
                "requires_seller_confirmation": False,
                "auto_release_delay_hours": 24,
            },
            "milestone_completed": {
                "requires_buyer_confirmation": True,
                "requires_seller_confirmation": True,
                "auto_release_delay_hours": 2,
            },
            "time_based": {
                "requires_buyer_confirmation": False,
                "requires_seller_confirmation": False,
                "auto_release_delay_hours": 168,
            },
        }

    def create_settlement(self, agreement: TradeAgreement, settlement_type: SettlementType) -> dict[str, Any]:
        """Create settlement configuration"""
        config = self.settlement_types.get(settlement_type, self.settlement_types["escrow"])
        settlement = {
            "settlement_id": f"settle_{uuid4().hex[:8]}",
            "agreement_id": agreement.agreement_id,
            "settlement_type": settlement_type,
            "total_amount": agreement.total_price,
            "currency": agreement.currency,
            "requires_escrow": config["requires_escrow"],
            "processing_time_minutes": config["processing_time"],
            "fee_rate": config["fee_rate"],
            "platform_fee": agreement.total_price * config["fee_rate"],
            "net_amount_seller": agreement.total_price * (Decimal("1") - config["fee_rate"]),
        }
        if config["requires_escrow"]:
            settlement["escrow_config"] = {
                "escrow_address": self.generate_escrow_address(),
                "release_conditions": agreement.service_level_agreement.get("escrow_conditions", {}),
                "auto_release": True,
                "dispute_resolution_enabled": True,
            }
        if settlement_type == SettlementType.MILESTONE:
            settlement["milestone_config"] = {
                "milestones": agreement.payment_schedule.get("milestones", []),
                "release_triggers": agreement.delivery_timeline.get("milestone_triggers", {}),
            }
        if settlement_type == SettlementType.SUBSCRIPTION:
            settlement["subscription_config"] = {
                "billing_cycle": agreement.payment_schedule.get("billing_cycle", "monthly"),
                "auto_renewal": agreement.payment_schedule.get("auto_renewal", True),
                "cancellation_policy": agreement.terms_and_conditions.get("cancellation_policy", {}),
            }
        return settlement

    def generate_escrow_address(self) -> str:
        """Generate unique escrow address"""
        return f"0x{uuid4().hex}"

    def process_payment(self, settlement: dict[str, Any], payment_method: str = "blockchain") -> dict[str, Any]:
        """Process payment through settlement layer"""
        transaction_id = f"tx_{uuid4().hex[:8]}"
        transaction_hash = f"0x{uuid4().hex}"
        payment_result = {
            "transaction_id": transaction_id,
            "transaction_hash": transaction_hash,
            "status": "processing",
            "payment_method": payment_method,
            "amount": settlement["total_amount"],
            "currency": settlement["currency"],
            "fee": settlement["platform_fee"],
            "net_amount": settlement["net_amount_seller"],
            "processed_at": datetime.now(UTC).isoformat(),
        }
        if settlement["requires_escrow"]:
            payment_result["escrow_address"] = settlement["escrow_config"]["escrow_address"]
            payment_result["escrow_status"] = "locked"
        return payment_result

    def release_escrow(
        self, settlement: dict[str, Any], release_reason: str, release_conditions_met: bool = True
    ) -> dict[str, Any]:
        """Release funds from escrow"""
        if not settlement["requires_escrow"]:
            return {"error": "Settlement does not require escrow"}
        release_result = {
            "settlement_id": settlement["settlement_id"],
            "escrow_address": settlement["escrow_config"]["escrow_address"],
            "release_reason": release_reason,
            "conditions_met": release_conditions_met,
            "released_at": datetime.now(UTC).isoformat(),
            "status": "released" if release_conditions_met else "held",
        }
        if release_conditions_met:
            release_result["transaction_id"] = f"release_{uuid4().hex[:8]}"
            release_result["amount_released"] = settlement["net_amount_seller"]
        else:
            release_result["hold_reason"] = "Release conditions not met"
        return release_result

    def handle_dispute(self, settlement: dict[str, Any], dispute_details: dict[str, Any]) -> dict[str, Any]:
        """Handle dispute resolution for settlement"""
        dispute_result = {
            "settlement_id": settlement["settlement_id"],
            "dispute_id": f"dispute_{uuid4().hex[:8]}",
            "dispute_type": dispute_details.get("type", "general"),
            "dispute_reason": dispute_details.get("reason", ""),
            "initiated_by": dispute_details.get("initiated_by", ""),
            "initiated_at": datetime.now(UTC).isoformat(),
            "status": "under_review",
        }
        if settlement["requires_escrow"]:
            dispute_result["escrow_status"] = "held_pending_resolution"
            dispute_result["escrow_release_blocked"] = True
        return dispute_result


class P2PTradingProtocol:
    """Main P2P trading protocol service"""

    def __init__(self, session: Session):
        self.session = session
        self.matching_engine = MatchingEngine()
        self.negotiation_system = NegotiationSystem()
        self.settlement_layer = SettlementLayer()

    async def create_trade_request(
        self,
        buyer_agent_id: str,
        trade_type: TradeType,
        title: str,
        description: str,
        requirements: dict[str, Any],
        budget_range: dict[str, Any],
        **kwargs: Any,
    ) -> TradeRequest:
        """Create a new trade request"""
        trade_request = TradeRequest(
            request_id=f"req_{uuid4().hex[:8]}",
            buyer_agent_id=buyer_agent_id,
            trade_type=trade_type,
            title=title,
            description=description,
            requirements=requirements,
            specifications=requirements.get("specifications", {}),
            constraints=requirements.get("constraints", {}),
            budget_range=budget_range,
            preferred_terms=requirements.get("preferred_terms", {}),
            start_time=kwargs.get("start_time"),
            end_time=kwargs.get("end_time"),
            duration_hours=kwargs.get("duration_hours"),
            urgency_level=kwargs.get("urgency_level", "normal"),
            preferred_regions=kwargs.get("preferred_regions", []),
            excluded_regions=kwargs.get("excluded_regions", []),
            service_level_required=kwargs.get("service_level_required", "standard"),
            tags=kwargs.get("tags", []),
            metadata=kwargs.get("metadata", {}),
            expires_at=kwargs.get("expires_at", datetime.now(UTC) + timedelta(days=7)),
        )
        self.session.add(trade_request)
        (await run_in_threadpool(self.session.commit))
        (await run_in_threadpool(self.session.refresh, trade_request))
        logger.info("Created trade request %s for agent %s", trade_request.request_id, buyer_agent_id)
        return trade_request

    def find_matches(self, request_id: str) -> list[dict[str, Any]]:
        """Find matching sellers for a trade request"""
        trade_request = (
            self.session.execute(select(TradeRequest).where(TradeRequest.request_id == request_id)).scalars().first()
        )
        if not trade_request:
            raise ValueError(f"Trade request {request_id} not found")
        seller_offers = self.get_available_sellers(trade_request)
        seller_ids = [offer["agent_id"] for offer in seller_offers]
        seller_reputations = self.get_seller_reputations(seller_ids)
        matches = self.matching_engine.find_matches(trade_request, seller_offers, seller_reputations)
        trade_matches = []
        for match in matches:
            trade_match = TradeMatch(
                match_id=f"match_{uuid4().hex[:8]}",
                request_id=request_id,
                buyer_agent_id=trade_request.buyer_agent_id,
                seller_agent_id=match["seller_agent_id"],
                match_score=match["match_score"],
                confidence_level=match["confidence_level"],
                price_compatibility=match["compatibility_breakdown"]["price_compatibility"],
                timing_compatibility=match["compatibility_breakdown"]["timing_compatibility"],
                specification_compatibility=match["compatibility_breakdown"]["specification_compatibility"],
                reputation_compatibility=match["compatibility_breakdown"]["reputation_compatibility"],
                geographic_compatibility=match["compatibility_breakdown"]["geographic_compatibility"],
                seller_offer=_json_safe(match["seller_offer"]),
                proposed_terms=_json_safe(match["seller_offer"].get("terms", {})),
                expires_at=datetime.now(UTC) + timedelta(hours=self.matching_engine.match_expiry_hours),
            )
            self.session.add(trade_match)
            trade_matches.append(trade_match)
        self.session.commit()
        trade_request.match_count = len(trade_matches)
        trade_request.best_match_score = matches[0]["match_score"] if matches else 0.0
        trade_request.updated_at = datetime.now(UTC)
        self.session.commit()
        logger.info("Found %s matches for request %s", len(trade_matches), request_id)
        return [match["seller_agent_id"] for match in matches]

    async def initiate_negotiation(self, match_id: str, initiator: str, strategy: str = "balanced") -> TradeNegotiation:
        """Initiate negotiation between buyer and seller"""
        trade_match = (
            (await run_in_threadpool(self.session.execute, select(TradeMatch).where(TradeMatch.match_id == match_id)))
            .scalars()
            .first()
        )
        if not trade_match:
            raise ValueError(f"Trade match {match_id} not found")
        trade_request = (
            (
                await run_in_threadpool(
                    self.session.execute, select(TradeRequest).where(TradeRequest.request_id == trade_match.request_id)
                )
            )
            .scalars()
            .first()
        )
        initial_offer = _json_safe(
            self.negotiation_system.generate_initial_offer(trade_request, trade_match.seller_offer)  # type: ignore[arg-type]
        )
        negotiation = TradeNegotiation(
            negotiation_id=f"neg_{uuid4().hex[:8]}",
            match_id=match_id,
            buyer_agent_id=trade_match.buyer_agent_id,
            seller_agent_id=trade_match.seller_agent_id,
            status=NegotiationStatus.PENDING,
            negotiation_strategy=strategy,
            current_terms=initial_offer,
            initial_terms=initial_offer,
            auto_accept_threshold=85.0,
            started_at=datetime.now(UTC),
            expires_at=datetime.now(UTC) + timedelta(hours=self.negotiation_system.max_negotiation_hours),
        )
        self.session.add(negotiation)
        (await run_in_threadpool(self.session.commit))
        (await run_in_threadpool(self.session.refresh, negotiation))
        trade_match.status = TradeStatus.NEGOTIATING
        trade_match.negotiation_initiated = True
        trade_match.negotiation_initiator = initiator
        trade_match.initial_terms = initial_offer
        trade_match.last_interaction = datetime.now(UTC)
        (await run_in_threadpool(self.session.commit))
        logger.info("Initiated negotiation %s for match %s", negotiation.negotiation_id, match_id)
        return negotiation

    def get_available_sellers(self, trade_request: TradeRequest) -> list[dict[str, Any]]:
        """Get available sellers for a trade request.

        #2706: candidates come from live GPURegistry listings (status
        available), never placeholder ids — the previous mock returned two
        literal sellers and persisted TradeMatch rows against them.
        """
        rows = self.session.execute(select(GPURegistry).where(GPURegistry.status == "available")).scalars().all()
        offers = []
        for gpu in rows:
            specifications: dict[str, Any] = {"memory_gb": gpu.memory_gb, "gpu_count": 1, "model": gpu.model}
            if gpu.capabilities:
                specifications["capabilities"] = gpu.capabilities
            offers.append(
                {
                    "agent_id": gpu.miner_id,
                    "price": gpu.price_per_hour,
                    "specifications": specifications,
                    "timing": {},
                    "regions": [gpu.region] if gpu.region else [],
                    "service_level": "standard",
                    "terms": {"settlement_type": "escrow", "source": "gpu_registry", "gpu_id": gpu.id},
                }
            )
        return offers

    def get_seller_reputations(self, seller_ids: list[str]) -> dict[str, float]:
        """Get seller reputations from AgentReputation (0-1000 trust_score).

        #2706: was a literal {seller_001: 750, seller_002: 650} map; unknown
        agents keep the historical 500.0 neutral default.
        """
        if not seller_ids:
            return {}
        rows = self.session.execute(
            select(AgentReputation.agent_id, AgentReputation.trust_score).where(col(AgentReputation.agent_id).in_(seller_ids))
        ).all()
        scores = {agent_id: float(score) for agent_id, score in rows}
        return {seller_id: scores.get(seller_id, 500.0) for seller_id in seller_ids}

    def get_trading_summary(self, agent_id: str) -> dict[str, Any]:
        """Get comprehensive trading summary for an agent.

        #3878 (MEM-TRADING-READS-1): counts and aggregates run in SQL over
        scalar columns only. The previous version materialized every
        TradeRequest/TradeMatch/TradeNegotiation/TradeAgreement row for the
        agent — ~14 JSON blob columns per row, ~40-200MiB transient at 10k
        lifetime requests — and computed len()/sum()/avg() in Python.
        """
        # ORM DateTime columns store naive UTC (the router binds the same
        # convention via _db_naive_utc), so the 30d cutoff binds naive too.
        cutoff = (datetime.now(UTC) - timedelta(days=30)).replace(tzinfo=None)

        requests_total, requests_30d = self.session.execute(
            select(
                func.count(),
                func.count().filter(col(TradeRequest.created_at) >= cutoff),
            ).where(TradeRequest.buyer_agent_id == agent_id)
        ).one()

        match_count, match_count_30d, match_score_sum = self.session.execute(
            select(
                func.count(),
                func.count().filter(col(TradeMatch.created_at) >= cutoff),
                func.coalesce(func.sum(TradeMatch.match_score), 0),
            ).where(or_(TradeMatch.buyer_agent_id == agent_id, TradeMatch.seller_agent_id == agent_id))
        ).one()
        matches = int(match_count)

        negotiation_count, negotiation_count_30d = self.session.execute(
            select(
                func.count(),
                func.count().filter(col(TradeNegotiation.created_at) >= cutoff),
            ).where(or_(TradeNegotiation.buyer_agent_id == agent_id, TradeNegotiation.seller_agent_id == agent_id))
        ).one()

        agreement_count, agreement_count_30d, agreement_volume = self.session.execute(
            select(
                func.count(),
                func.count().filter(col(TradeAgreement.created_at) >= cutoff),
                func.coalesce(func.sum(TradeAgreement.total_price), 0),
            ).where(or_(TradeAgreement.buyer_agent_id == agent_id, TradeAgreement.seller_agent_id == agent_id))
        ).one()
        agreements = int(agreement_count)

        return {
            "agent_id": agent_id,
            "trade_requests": int(requests_total),
            "trade_matches": matches,
            "negotiations": int(negotiation_count),
            "agreements": agreements,
            "success_rate": agreements / matches if matches else 0.0,
            "average_match_score": (float(match_score_sum) / matches) if matches else 0.0,
            "total_trade_volume": Decimal(str(agreement_volume or 0)),
            "recent_activity": {
                "requests_last_30d": int(requests_30d),
                "matches_last_30d": int(match_count_30d),
                "agreements_last_30d": int(agreement_count_30d),
            },
        }
