"""Pins for #3287: legacy P2P creates enforced the FK chain.

The schema chains request→match→negotiation→agreement→settlement, but the
service only type-checked payloads — on SQLite (``PRAGMA foreign_keys``
off on every host) orphans were accepted, and on PostgreSQL every
agreement insert 500'd on the FK. Now:

- creates reject dangling references with ``ValueError`` (HTTP 422),
- ``POST/GET /v1/trading/negotiations`` (+ ``/{id}/accept``) exist so the
  chain's middle link can actually be created,
- ``GET /v1/trading/requests/{id}`` 404s on a miss,
- list endpoints order deterministically for offset paging,
- analytics honours ``period_type`` and counts trades as agreements.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine


@pytest.fixture
async def db_session():
    """In-memory SQLite async session with all trading tables."""
    from trading_service.domain.base import trading_metadata

    # register tables
    from trading_service.domain.inter_chain import (  # noqa: F401
        InterChainTrade,
        IslandRegistryEntry,
    )

    # register tables
    from trading_service.domain.trading import (  # noqa: F401
        TradeAgreement,
        TradeMatch,
        TradeNegotiation,
        TradeRequest,
        TradeSettlement,
    )

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(trading_metadata.create_all)

    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield session

    await engine.dispose()


def _svc(session: AsyncSession):
    from trading_service.services.trading_service import TradingService

    return TradingService(session)


def _request(**overrides):
    data = {"buyer_agent_id": "b", "trade_type": "ai_power", "title": "t"}
    data.update(overrides)
    return data


def _match(request_id: str, match_id: str, **overrides):
    data = {
        "request_id": request_id,
        "buyer_agent_id": "b",
        "seller_agent_id": "s",
        "match_score": 90.0,
        "confidence_level": 0.9,
        "price_compatibility": 80.0,
        "timing_compatibility": 80.0,
        "specification_compatibility": 80.0,
        "reputation_compatibility": 80.0,
        "geographic_compatibility": 80.0,
        "match_id": match_id,
    }
    data.update(overrides)
    return data


async def _seed_through_match(svc, request_id="req_1", match_id="match_1"):
    await svc.create_request(_request(request_id=request_id))
    await svc.create_match(_match(request_id, match_id))


class TestOrphanRejection:
    @pytest.mark.asyncio
    async def test_match_rejects_missing_request(self, db_session: AsyncSession):
        svc = _svc(db_session)
        with pytest.raises(ValueError, match="request_id"):
            await svc.create_match(_match("req_missing", "match_1"))

    @pytest.mark.asyncio
    async def test_agreement_rejects_missing_negotiation(self, db_session: AsyncSession):
        from trading_service.domain.trading import SettlementType, TradeType

        svc = _svc(db_session)
        with pytest.raises(ValueError, match="negotiation_id"):
            await svc.create_agreement(
                {
                    "negotiation_id": "neg_missing",
                    "buyer_agent_id": "b",
                    "seller_agent_id": "s",
                    "trade_type": TradeType.AI_POWER,
                    "settlement_type": SettlementType.IMMEDIATE,
                    "title": "t",
                }
            )

    @pytest.mark.asyncio
    async def test_settlement_rejects_missing_agreement(self, db_session: AsyncSession):
        from trading_service.domain.trading import SettlementType

        svc = _svc(db_session)
        with pytest.raises(ValueError, match="agreement_id"):
            await svc.create_settlement(
                {
                    "agreement_id": "agree_missing",
                    "buyer_agent_id": "b",
                    "seller_agent_id": "s",
                    "settlement_type": SettlementType.IMMEDIATE,
                }
            )


class TestNegotiationLifecycle:
    @pytest.mark.asyncio
    async def test_full_chain_completes(self, db_session: AsyncSession):
        """request → match → negotiation → agreement → settlement all land."""
        from trading_service.domain.trading import SettlementType, TradeType

        svc = _svc(db_session)
        await _seed_through_match(svc)

        negotiation = await svc.create_negotiation({"match_id": "match_1", "negotiation_id": "neg_1"})
        assert negotiation.negotiation_id == "neg_1"
        assert negotiation.buyer_agent_id == "b"
        assert negotiation.seller_agent_id == "s"

        match = await svc.list_matches()
        assert match[0].negotiation_initiated is True
        request = await svc.get_request("req_1")
        assert request.negotiation_count == 1

        agreement = await svc.create_agreement(
            {
                "negotiation_id": "neg_1",
                "buyer_agent_id": "b",
                "seller_agent_id": "s",
                "trade_type": TradeType.AI_POWER,
                "settlement_type": SettlementType.IMMEDIATE,
                "title": "t",
            }
        )
        settlement = await svc.create_settlement(
            {
                "agreement_id": agreement.agreement_id,
                "buyer_agent_id": "b",
                "seller_agent_id": "s",
                "settlement_type": SettlementType.IMMEDIATE,
            }
        )
        assert settlement.agreement_id == agreement.agreement_id

    @pytest.mark.asyncio
    async def test_negotiation_requires_existing_match(self, db_session: AsyncSession):
        svc = _svc(db_session)
        with pytest.raises(ValueError, match="match_id"):
            await svc.create_negotiation({"match_id": "match_missing"})

    @pytest.mark.asyncio
    async def test_negotiation_parties_must_match_the_match(self, db_session: AsyncSession):
        svc = _svc(db_session)
        await _seed_through_match(svc)
        with pytest.raises(ValueError, match="parties"):
            await svc.create_negotiation({"match_id": "match_1", "buyer_agent_id": "impostor"})

    @pytest.mark.asyncio
    async def test_accept_negotiation(self, db_session: AsyncSession):
        from trading_service.domain.trading import NegotiationStatus

        svc = _svc(db_session)
        await _seed_through_match(svc)
        await svc.create_negotiation({"match_id": "match_1", "negotiation_id": "neg_1"})

        accepted = await svc.accept_negotiation("neg_1")
        assert accepted.status == NegotiationStatus.ACCEPTED
        assert accepted.completed_at is not None
        # Terminal rows are not re-accepted.
        again = await svc.accept_negotiation("neg_1")
        assert again.status == NegotiationStatus.ACCEPTED
        assert await svc.accept_negotiation("neg_missing") is None

    @pytest.mark.asyncio
    async def test_list_negotiations_filters_and_orders(self, db_session: AsyncSession):
        svc = _svc(db_session)
        await _seed_through_match(svc)
        await _seed_through_match(svc, request_id="req_2", match_id="match_2")
        await svc.create_negotiation({"match_id": "match_1", "negotiation_id": "neg_a"})
        await svc.create_negotiation({"match_id": "match_2", "negotiation_id": "neg_b"})

        all_negs = await svc.list_negotiations()
        assert [n.negotiation_id for n in all_negs] == ["neg_b", "neg_a"]  # newest first
        by_match = await svc.list_negotiations(match_id="match_1")
        assert [n.negotiation_id for n in by_match] == ["neg_a"]


class TestReadsAndAnalytics:
    @pytest.mark.asyncio
    async def test_get_request_returns_none_on_miss(self, db_session: AsyncSession):
        svc = _svc(db_session)
        assert await svc.get_request("req_missing") is None

    def test_get_request_404s_via_route(self, client):
        resp = client.get("/v1/trading/requests/req_3287_missing")
        assert resp.status_code == 404

    def test_negotiation_routes_round_trip(self, client):
        """POST negotiation → GET list/get → accept, through the real app."""
        import uuid

        suffix = uuid.uuid4().hex[:8]
        req = client.post(
            "/v1/trading/requests",
            json={"buyer_agent_id": "b", "trade_type": "ai_power", "title": "t", "request_id": f"req_{suffix}"},
        )
        assert req.status_code == 200
        match = client.post(
            "/v1/trading/matches",
            json={
                "request_id": f"req_{suffix}",
                "buyer_agent_id": "b",
                "seller_agent_id": "s",
                "match_score": 90.0,
                "confidence_level": 0.9,
                "price_compatibility": 80.0,
                "timing_compatibility": 80.0,
                "specification_compatibility": 80.0,
                "reputation_compatibility": 80.0,
                "geographic_compatibility": 80.0,
                "match_id": f"match_{suffix}",
            },
        )
        assert match.status_code == 200

        neg = client.post(
            "/v1/trading/negotiations",
            json={"match_id": f"match_{suffix}", "negotiation_id": f"neg_{suffix}"},
        )
        assert neg.status_code == 200, neg.text
        assert neg.json()["negotiation_id"] == f"neg_{suffix}"

        got = client.get(f"/v1/trading/negotiations/neg_{suffix}")
        assert got.status_code == 200
        listed = client.get("/v1/trading/negotiations", params={"match_id": f"match_{suffix}"})
        assert listed.status_code == 200
        assert any(n["negotiation_id"] == f"neg_{suffix}" for n in listed.json())

        accepted = client.post(f"/v1/trading/negotiations/neg_{suffix}/accept")
        assert accepted.status_code == 200
        assert accepted.json()["status"] == "accepted"
        assert client.get("/v1/trading/negotiations/neg_missing").status_code == 404

    def test_orphan_create_returns_422_via_route(self, client):
        resp = client.post(
            "/v1/trading/matches",
            json={
                "request_id": "req_missing_3287",
                "buyer_agent_id": "b",
                "seller_agent_id": "s",
                "match_score": 90.0,
                "confidence_level": 0.9,
                "price_compatibility": 80.0,
                "timing_compatibility": 80.0,
                "specification_compatibility": 80.0,
                "reputation_compatibility": 80.0,
                "geographic_compatibility": 80.0,
            },
        )
        assert resp.status_code == 422
        assert "request_id" in resp.json()["detail"]

    @pytest.mark.asyncio
    async def test_analytics_honours_period_and_counts_agreements(self, db_session: AsyncSession):
        from datetime import UTC, datetime, timedelta

        from trading_service.domain.trading import (
            TradeAgreement,
            TradeRequest,
            TradeStatus,
            TradeType,
            SettlementType,
        )

        svc = _svc(db_session)
        old = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=40)
        # A 40-day-old request is outside every window except "all".
        db_session.add(
            TradeRequest(
                request_id="req_old",
                buyer_agent_id="b",
                trade_type=TradeType.AI_POWER,
                title="old",
                created_at=old,
                updated_at=old,
                last_activity=old,
            )
        )
        db_session.add(
            TradeAgreement(
                agreement_id="agree_old",
                negotiation_id="neg_x",
                buyer_agent_id="b",
                seller_agent_id="s",
                trade_type=TradeType.AI_POWER,
                title="t",
                settlement_type=SettlementType.IMMEDIATE,
                status=TradeStatus.COMPLETED,
                created_at=old,
                updated_at=old,
            )
        )
        await db_session.commit()

        daily = await svc.get_analytics("daily")
        assert daily["total_requests"] == 0
        assert daily["total_trades"] == 0
        assert daily["period_type"] == "daily"

        all_time = await svc.get_analytics("all")
        assert all_time["total_requests"] == 1
        assert all_time["total_trades"] == 1  # agreements, not matches
        assert all_time["completed_trades"] == 1

        with pytest.raises(ValueError, match="period_type"):
            await svc.get_analytics("fortnightly")
