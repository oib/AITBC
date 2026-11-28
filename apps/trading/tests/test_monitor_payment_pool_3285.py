"""#3285 — _monitor_payment must not pin a pooled DB connection while sleeping.

Pre-fix the monitor opened one AsyncSession before its poll loop and held
it across ``asyncio.sleep(30)`` for up to EXCHANGE_PAYMENT_TIMEOUT_SECONDS
(1h): the session's autobegun transaction kept a pool connection checked
out, so ~15 create-payment calls exhausted the default pool (5 + 10
overflow) and every DB-backed trading route 500'd. The identity-map cache
also meant the monitor never observed a status change made elsewhere.

Pin: with N monitors running, ``engine.pool.checkedout()`` returns to 0
while they sleep, and expiry still lands without a status poll.
"""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from uuid import uuid4

import pytest

from trading_service.domain.exchange_payment import ExchangePayment
from trading_service.routers.exchange_compat import _monitor_payment
from trading_service.storage import engine, get_session


async def _seed_payment(**overrides) -> str:
    now = int(time.time())
    kwargs = {
        "payment_id": f"ex_m_{uuid4().hex[:12]}",
        "user_id": "user-monitor",
        "aitbc_amount": Decimal("100"),
        "eth_amount": Decimal("0.001"),
        "payment_address": "0x0000000000000000000000000000000000000000",
        "status": "pending",
        "created_at": now,
        "expires_at": now + 3600,
        "confirmations": 0,
    }
    kwargs.update(overrides)
    async with get_session() as session:
        session.add(ExchangePayment(**kwargs))
        await session.commit()
    return kwargs["payment_id"]


async def _status(payment_id: str) -> str:
    async with get_session() as session:
        payment = await session.get(ExchangePayment, payment_id)
        return payment.status if payment else "missing"


@pytest.mark.asyncio
async def test_monitors_release_pool_connections_while_sleeping():
    payment_id = await _seed_payment()
    tasks = [asyncio.create_task(_monitor_payment(payment_id)) for _ in range(15)]
    try:
        # Let every monitor complete its first poll and enter the sleep.
        await asyncio.sleep(0.5)
        assert engine.sync_engine.pool.checkedout() == 0
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_monitor_still_expires_payment():
    """The per-poll session must still flip pending -> expired at expires_at."""
    now = int(time.time())
    payment_id = await _seed_payment(created_at=now - 7200, expires_at=now - 1)
    task = asyncio.create_task(_monitor_payment(payment_id))
    try:
        for _ in range(50):
            if await _status(payment_id) == "expired":
                break
            await asyncio.sleep(0.1)
        assert await _status(payment_id) == "expired"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
