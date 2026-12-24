"""#3219 pins: distribute_rewards must not rescan settled history.

Before the fix every 60-second cycle re-attempted a claim INSERT
(IntegrityError -> rollback -> re-select) for EVERY historical
miner/epoch — per-cycle DB work grew without bound. The payout states
are now prefetched once per cycle and only unpaid or retry-eligible
pairs reach ``_claim_payout``.
"""

from __future__ import annotations

import hashlib
from unittest.mock import AsyncMock, patch

import pytest
from poolhub.clients.blockchain import PoolHubBlockchainClient
from poolhub.models import RewardPayout
from poolhub.services.reward_shares import record_verified_share

SIGNER_ADDRESS = "0x1a642f0E3c3aF545E7AcBD38b07251B3990914F1"
SIGNER_KEY = "0101010101010101010101010101010101010101010101010101010101010101"
PAYOUT_HEIGHT = 1500  # epoch 0 finalized


@pytest.fixture
def client():
    return PoolHubBlockchainClient(signer_address=SIGNER_ADDRESS, signer_private_key=SIGNER_KEY)


@pytest.fixture(autouse=True)
def _empty_mempool():
    # #5095: the fresh-claim path now proves chain-truth absence before the
    # first send — the hermetic harness must answer that lookup too, exactly
    # as it already answers the mempool probe. Empty = absence proven, which
    # is what every pre-existing pin here assumed about the chain.
    with (
        patch(
            "aitbc.market.blockchain_rpc.BlockchainRPCClient.get_mempool",
            new_callable=AsyncMock,
            return_value={"success": True, "transactions": [], "count": 0},
        ),
        patch(
            "aitbc.market.blockchain_rpc.BlockchainRPCClient.query_transactions",
            new_callable=AsyncMock,
            return_value=[],
        ),
    ):
        yield


async def _share(session, miner_id: str, shares: int = 5000, epoch: int = 0) -> None:
    # #3216: one evidence hash attests one payload — derive a unique hash
    # per miner so multi-miner epochs don't trip the conflict guard.
    digest = hashlib.sha256(miner_id.encode()).hexdigest()
    await record_verified_share(
        session,
        miner_id=miner_id,
        chain_id="ait-hub",
        epoch_number=epoch,
        shares=shares,
        evidence_tx_hash="0x" + digest,
    )


def _payout(miner_id: str, epoch: int = 0, status: str = "paid", **kw) -> RewardPayout:
    defaults = {
        "miner_id": miner_id,
        "chain_id": "ait-hub",
        "epoch_number": epoch,
        "amount": 5000,
        "status": status,
        "reconcile_attempts": 0,
    }
    defaults.update(kw)
    return RewardPayout(**defaults)


async def _run(client, session):
    with (
        patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
        patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock, return_value={"tx_hash": "tx"}) as submit,
    ):
        payouts = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)
    return payouts, submit


class TestSettledHistoryIsNotRescanned:
    @pytest.mark.asyncio
    async def test_paid_epoch_reports_already_paid_without_claim_churn(self, client, payout_session):
        """Second cycle over a fully-paid epoch: same 'already_paid' outcome,
        but ZERO claim INSERT attempts (no flush, no rollback, no re-select)."""
        session = payout_session
        await _share(session, "miner-1")
        await _share(session, "miner-2")

        first, _ = await _run(client, session)
        # #5107: successful submits answer 'submitted' — in flight, not paid.
        assert sorted(p["status"] for p in first) == ["submitted", "submitted"]

        rollbacks_before = session.rollbacks
        flushes_before = session._flush_idx
        second, submit = await _run(client, session)

        assert sorted(p["status"] for p in second) == ["already_paid", "already_paid"]
        assert submit.await_count == 0
        assert session.rollbacks == rollbacks_before, "settled pairs must not hit the claim INSERT"
        assert session._flush_idx == flushes_before, "no claim rows may be staged for settled pairs"

    @pytest.mark.asyncio
    async def test_mixed_epoch_only_pays_the_unpaid_miner(self, client, payout_session):
        """miner-1 already paid, miner-2 never claimed: only miner-2 reaches
        the claim path — miner-1 reports already_paid with no write."""
        session = payout_session
        await _share(session, "miner-1")
        await _share(session, "miner-2")
        session.payouts.append(_payout("miner-1", status="paid"))

        payouts, submit = await _run(client, session)

        by_miner = {p["miner_id"]: p["status"] for p in payouts}
        # #5107: miner-2's successful submit answers 'submitted'.
        assert by_miner == {"miner-1": "already_paid", "miner-2": "submitted"}
        assert submit.await_count == 1

    @pytest.mark.asyncio
    async def test_terminal_rows_are_not_resurrected(self, client, payout_session):
        """'failed' (sweep-owned) and attempt-capped 'retry' rows stay put —
        the prefilter must agree with _claim_payout's reuse guard."""
        session = payout_session
        await _share(session, "miner-failed")
        await _share(session, "miner-capped")
        session.payouts.append(_payout("miner-failed", status="failed"))
        session.payouts.append(_payout("miner-capped", status="retry", reconcile_attempts=3))

        payouts, submit = await _run(client, session)

        assert sorted(p["status"] for p in payouts) == ["already_paid", "already_paid"]
        assert submit.await_count == 0
        assert session.rollbacks == 0

    @pytest.mark.asyncio
    async def test_retry_eligible_row_is_still_resubmitted(self, client, payout_session):
        """A 'retry' row under the attempt cap remains payable — the
        prefilter must NOT swallow the resurrection path."""
        session = payout_session
        await _share(session, "miner-1")
        session.payouts.append(_payout("miner-1", status="retry", reconcile_attempts=1))

        payouts, submit = await _run(client, session)

        # #5107: the resurrected retry's successful submit answers 'submitted'.
        assert [p["status"] for p in payouts] == ["submitted"]
        assert submit.await_count == 1
