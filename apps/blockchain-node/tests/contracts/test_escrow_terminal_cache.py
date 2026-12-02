"""Pins for the bounded terminal escrow cache (#3821)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from aitbc_chain.contracts.escrow import EscrowManager

BUYER = "0xe8b0db006F34bf5b5d2B22553C017431E8e86e4F"
PROVIDER = "0xD4d85501E6cD447972Db19370307F1E3B1510016"


async def _make_refunded(manager: EscrowManager, job_id: str) -> str:
    ok, _, contract_id = await manager.create_contract(job_id, BUYER, PROVIDER, Decimal("1.0"))
    assert ok
    assert contract_id is not None
    ok, _ = await manager.fund_contract(contract_id, "0xhash", {"tx_hash": "0xhash"})
    assert ok
    ok, message = await manager.refund_contract(contract_id, "buyer_requested")
    assert ok, message
    return contract_id


@pytest.mark.asyncio
async def test_terminal_cache_is_bounded_without_touching_active_contracts() -> None:
    """Terminal entries may be cached for idempotency, but never without a bound."""
    manager = EscrowManager(terminal_cache_limit=2)
    ok, _, active_id = await manager.create_contract("active-job", BUYER, PROVIDER, Decimal("1.0"))
    assert ok
    assert active_id is not None
    ok, _ = await manager.fund_contract(active_id, "0xhash", {"tx_hash": "0xhash"})
    assert ok

    terminal_ids = [await _make_refunded(manager, f"terminal-{idx}") for idx in range(3)]

    assert terminal_ids[0] not in manager.escrow_contracts
    assert terminal_ids[1] in manager.escrow_contracts
    assert terminal_ids[2] in manager.escrow_contracts
    assert active_id in manager.escrow_contracts
    assert len(manager.escrow_contracts) == 3


@pytest.mark.asyncio
async def test_terminal_cache_eviction_is_least_recently_read() -> None:
    """A terminal entry read for status/idempotency is newer than one that was not."""
    manager = EscrowManager(terminal_cache_limit=2)
    first = await _make_refunded(manager, "terminal-read-0")
    second = await _make_refunded(manager, "terminal-read-1")

    assert await manager.get_contract_info(first) is not None
    third = await _make_refunded(manager, "terminal-read-2")

    assert first in manager.escrow_contracts
    assert second not in manager.escrow_contracts
    assert third in manager.escrow_contracts
