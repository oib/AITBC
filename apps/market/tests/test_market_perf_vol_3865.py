"""#3865 MEM-MARKET-PERF-VOL-1: market performance volatility must be SQL-aggregated.

``get_market_performance`` used to select every completed ``Bid.price`` and
compute the population variance row-by-row in Python — tens of MiB of row
materialization at 100k trades while every other metric already aggregates in
SQL. The pin asserts (a) no un-aggregated ``bids.price`` scan reaches the
database and (b) the reported ``price_volatility`` is identical to the
population-stddev/mean value computed the old way on fixture data.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import delete

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from market_service.domain.market import Bid  # noqa: E402
from market_service.services.market_service import MarketService  # noqa: E402
from market_service.storage import get_session_context  # noqa: E402

pytestmark = pytest.mark.asyncio

_PRICES = ["10.5", "20.25", "30.75", "15.0", "25.5", "18.125"]


class _ExecuteSpy:
    """Delegates to the AsyncSession while recording every statement text."""

    def __init__(self, session):
        self._session = session
        self.statements: list[str] = []

    async def execute(self, stmt, *args, **kwargs):
        self.statements.append(str(stmt))
        return await self._session.execute(stmt, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._session, name)


@pytest.fixture
async def session():
    async with get_session_context() as s:
        yield s


def _expected_volatility(prices: list[str]) -> Decimal:
    """The pre-#3865 computation: population stddev / mean, quantized 0.0001."""
    vals = [Decimal(p) for p in prices]
    mean = sum(vals, Decimal("0")) / Decimal(len(vals))
    variance = sum(((p - mean) ** 2 for p in vals), Decimal("0")) / Decimal(len(vals))
    return (variance.sqrt() / mean).quantize(Decimal("0.0001"))


async def test_market_performance_volatility_is_sql_aggregated(session):
    # #3870: the session-scoped throwaway DB is never cleaned between tests —
    # every earlier completed bid would enter the volatility population and
    # break the exact-value assertion. Empty the table so the population is
    # exactly this test's rows.
    await session.execute(delete(Bid))
    await session.commit()

    now = datetime.now(UTC).replace(tzinfo=None)
    for i, price in enumerate(_PRICES):
        session.add(
            Bid(
                offer_id=f"offer-vol-{i}",
                provider="0x" + "44" * 32,
                buyer="0x" + "33" * 32,
                capacity=1,
                price=Decimal(price),
                status="completed",
                created_at=now,
            )
        )
    # A pending bid must not enter the volatility population.
    session.add(
        Bid(
            offer_id="offer-vol-pending",
            provider="0x" + "44" * 32,
            buyer="0x" + "33" * 32,
            capacity=1,
            price=Decimal("999"),
            status="pending",
            created_at=now,
        )
    )
    await session.commit()

    service = MarketService(session)
    spy = _ExecuteSpy(session)
    service.session = spy

    perf = await service.get_market_performance("daily")

    # No statement may materialize raw bid prices: every query touching the
    # bids table must carry a SQL aggregate.
    bids_queries = [s for s in spy.statements if "bids" in s.lower()]
    assert bids_queries, "expected the performance scan to query the bids table"
    for stmt in bids_queries:
        lowered = stmt.lower()
        if "bids.price" in lowered and "as price" not in lowered:
            # A bare `SELECT bids.price ...` row scan is the regression; an
            # aggregate (avg/sum/count/stddev/var_) over it is the fix.
            assert any(agg in lowered for agg in ("avg(", "sum(", "count(", "stddev", "var_pop", "var_samp")), (
                f"un-aggregated bid-price scan reached the DB: {stmt}"
            )

    # Identical volatility value to the population formula on the fixture.
    assert Decimal(perf["price_volatility"]) == _expected_volatility(_PRICES)
    assert perf["total_trades"] >= len(_PRICES)
