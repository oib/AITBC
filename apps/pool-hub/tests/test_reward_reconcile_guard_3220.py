"""Hermetic pins for #3220 — reconcile in-flight guard measured from first claim.

AUDIT-POOLHUB-RECONCILE-INFLIGHT-GUARD-MEASURED-FROM-FIRST-CLAIM-1: the sweep
filtered on ``RewardPayout.created_at``, which resubmits and reclaims never
reset — a resubmitted payout was re-examined on the next cycle instead of
after ``reward_reconcile_min_age_seconds``.

Fix under test: ``last_submitted_at`` (stamped before every submit in
``_pay_claim``) with the sweep filtering on
``COALESCE(last_submitted_at, created_at) < cutoff``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from poolhub.clients.blockchain import PoolHubBlockchainClient
from poolhub.models import RewardPayout

SIGNER_ADDRESS = "0x1a642f0E3c3aF545E7AcBD38b07251B3990914F1"
SIGNER_KEY = "0101010101010101010101010101010101010101010101010101010101010101"


@pytest.fixture
def client():
    return PoolHubBlockchainClient(signer_address=SIGNER_ADDRESS, signer_private_key=SIGNER_KEY)


def _payout_row(miner_id: str = "miner-1", epoch: int = 0, amount: int = 5000, **kw) -> RewardPayout:
    defaults = {
        "miner_id": miner_id,
        "chain_id": "ait-hub",
        "epoch_number": epoch,
        "amount": amount,
        "status": "failed",
        "created_at": datetime.now(UTC) - timedelta(hours=1),
        "reconcile_attempts": 0,
    }
    defaults.update(kw)
    return RewardPayout(**defaults)


def _mempool(txs: list[dict] | None = None):
    return {"success": True, "transactions": txs or [], "count": len(txs or [])}


def _absent_chain_patches(client):
    """Chain proves nothing landed: no sealed tx, empty mempool."""
    return (
        patch.object(client._rpc, "query_transactions", new_callable=AsyncMock, return_value=[]),
        patch(
            "aitbc.market.blockchain_rpc.BlockchainRPCClient.get_mempool",
            new_callable=AsyncMock,
            return_value=_mempool(),
        ),
    )


class TestReconcileInFlightGuard:
    @pytest.mark.asyncio
    async def test_recent_last_submitted_at_shields_old_row(self, client, payout_session):
        """The audit repro: created_at is ancient but the last submit was
        seconds ago — the row is in-flight and must NOT be re-examined."""
        session = payout_session
        row = _payout_row(
            status="failed",
            created_at=datetime.now(UTC) - timedelta(hours=2),
            last_submitted_at=datetime.now(UTC),
        )
        session.payouts.append(row)

        with patch.object(client._rpc, "query_transactions", new_callable=AsyncMock) as qt:
            summary = await client.reconcile_payouts(session)

        assert summary["checked"] == 0
        qt.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_stale_last_submitted_at_is_swept(self, client, payout_session):
        """Once the window passes the row is examined normally."""
        session = payout_session
        row = _payout_row(
            status="failed",
            created_at=datetime.now(UTC) - timedelta(hours=2),
            last_submitted_at=datetime.now(UTC) - timedelta(hours=1),
        )
        session.payouts.append(row)

        p1, p2 = _absent_chain_patches(client)
        with p1, p2, patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0):
            summary = await client.reconcile_payouts(session)

        assert summary["checked"] == 1

    @pytest.mark.asyncio
    async def test_never_submitted_row_falls_back_to_created_at(self, client, payout_session):
        """last_submitted_at NULL -> created_at still governs (claim that
        crashed before _pay_claim)."""
        session = payout_session
        row = _payout_row(status="pending", created_at=datetime.now(UTC))
        session.payouts.append(row)

        with patch.object(client._rpc, "query_transactions", new_callable=AsyncMock) as qt:
            summary = await client.reconcile_payouts(session)

        assert summary["checked"] == 0
        qt.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_resubmit_stamps_last_submitted_at_and_shields_next_cycle(self, client, payout_session):
        """End-to-end: a proven-absent resubmit stamps last_submitted_at, so
        the NEXT sweep does not re-examine the row (the bug: created_at
        stayed old and the row was re-probed every cycle)."""
        session = payout_session
        row = _payout_row(status="failed", reconcile_attempts=0)
        session.payouts.append(row)
        session.claimed.add((row.miner_id, row.chain_id, row.epoch_number))

        p1, p2 = _absent_chain_patches(client)
        with (
            p1,
            p2,
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
            patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock, side_effect=OSError("down")),
        ):
            summary1 = await client.reconcile_payouts(session)

        assert summary1["retry"] == 1
        assert row.last_submitted_at is not None
        assert (datetime.now(UTC) - row.last_submitted_at).total_seconds() < 60

        # Immediate second sweep: the fresh stamp shields the row.
        with patch.object(client._rpc, "query_transactions", new_callable=AsyncMock) as qt:
            summary2 = await client.reconcile_payouts(session)
        assert summary2["checked"] == 0
        qt.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_stamp_precedes_submit(self, client, payout_session):
        """last_submitted_at is committed BEFORE the chain submit fires —
        a crash between them still leaves the guard armed."""
        session = payout_session
        row = _payout_row(status="failed", reconcile_attempts=0)
        session.payouts.append(row)
        session.claimed.add((row.miner_id, row.chain_id, row.epoch_number))
        seen = {}

        async def fake_submit(tx, **kw):
            seen["stamp_at_submit"] = row.last_submitted_at
            raise OSError("down")

        p1, p2 = _absent_chain_patches(client)
        with (
            p1,
            p2,
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
            patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock, side_effect=fake_submit),
        ):
            await client.reconcile_payouts(session)

        assert seen["stamp_at_submit"] is not None
