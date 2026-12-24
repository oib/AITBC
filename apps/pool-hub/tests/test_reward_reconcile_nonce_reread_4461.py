"""#4461 pins: stale sealed read in the slot-spent branch + distribute reclaim.

AUDIT-POOLHUB-SLOT-PROOF-STALE-SEALED-READ-AND-RETRY-RECLAIM-1 — two
residual double-pay paths #4444 left open:

1. ``_resubmit_nonce``'s slot-spent branch signed a fresh nonce trusting
   the sweep's sealed lookup — but that lookup ran BEFORE the nonce
   read. A payout tx absent from OUR mempool probe yet alive on another
   validator can seal inside the window; the fresh nonce then pays it
   twice. The branch now re-runs ``_find_sealed_reward_tx`` AFTER the
   nonce read: found → mark paid (no submit); unknown → defer; absent →
   sign fresh.

2. The distribute reclaim of a 'retry' row went ``_claim_payout`` →
   ``_pay_epoch_miners`` → ``_lowest_free_nonce`` — bypassing the pin and
   the proof entirely. Reclaimed claims (``submit_nonce`` set) now route
   through ``_resubmit_nonce``; fresh claims keep the batch nonce cursor.
   ``_claim_payout`` also keeps ``tx_hash``/``recipient`` as the original
   submit's match keys until ``_pay_claim`` re-derives them, so the
   recheck still recognises a payout that landed at the pre-rotation
   recipient.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from poolhub.clients.blockchain import PoolHubBlockchainClient
from poolhub.models import RewardPayout

SIGNER_ADDRESS = "0x1a642f0E3c3aF545E7AcBD38b07251B3990914F1"
SIGNER_KEY = "0101010101010101010101010101010101010101010101010101010101010101"
WALLET = "0x000000000000000000000000000000000000dEaD"
OLD_RECIPIENT = "0x" + "cc" * 20
SEALED_HASH = "0x" + "5e" * 32
PAYOUT_HEIGHT = 1500


@pytest.fixture
def client():
    return PoolHubBlockchainClient(signer_address=SIGNER_ADDRESS, signer_private_key=SIGNER_KEY)


@pytest.fixture(autouse=True)
def _empty_mempool():
    """Keep nonce/mempool probes hermetic — no real HTTP to :8202."""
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


def _payout_row(miner_id: str = "miner-1", epoch: int = 0, amount: int = 5000, **kw) -> RewardPayout:
    defaults = {
        "miner_id": miner_id,
        "chain_id": "ait-hub",
        "epoch_number": epoch,
        "amount": amount,
        "status": "failed",
        "created_at": datetime.now(UTC) - timedelta(hours=1),
        "last_submitted_at": datetime.now(UTC) - timedelta(hours=1),
        "reconcile_attempts": 0,
    }
    defaults.update(kw)
    return RewardPayout(**defaults)


def _sealed_own_tx(recipient: str = WALLET, nonce: int = 3) -> dict:
    """A confirmed, block-sealed tx that IS this payout — matches
    ``_tx_matches_payout`` on job_id + purpose + amount + signer +
    recipient."""
    return {
        "tx_hash": SEALED_HASH,
        "status": "confirmed",
        "block_height": 1200,
        "sender": SIGNER_ADDRESS,
        "recipient": recipient,
        "value": 5000,
        "nonce": nonce,
        "payload": {"job_id": "epoch-0-miner-1", "purpose": "mining_reward"},
    }


def _fake_submit(submitted: list[dict], client):
    async def fake(tx, **kw):
        submitted.append(tx)
        return {"success": True, "transaction_hash": client._expected_tx_hash(tx)}

    return fake


class TestSlotSpentSealedReread:
    """Pin (b): the payout's own tx seals between the sweep's sealed read
    and the nonce read — the post-nonce-read recheck must find it."""

    @pytest.mark.asyncio
    async def test_own_tx_sealed_in_window_marks_paid_no_submit(self, client, payout_session):
        session = payout_session
        row = _payout_row(submit_nonce=3)
        session.payouts.append(row)
        submitted: list[dict] = []

        # First sealed lookup (sweep): absent. Recheck after the nonce
        # read: the payout's own tx has sealed in between.
        query = AsyncMock(side_effect=[[], [_sealed_own_tx()]])
        with (
            patch(
                "aitbc.market.blockchain_rpc.BlockchainRPCClient.get_mempool",
                new_callable=AsyncMock,
                return_value={"success": True, "transactions": [], "count": 0},
            ),
            patch.object(client._rpc, "query_transactions", query),
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=5),
            patch.object(
                client._rpc, "submit_transaction", new_callable=AsyncMock, side_effect=_fake_submit(submitted, client)
            ) as submit,
        ):
            summary = await client.reconcile_payouts(session)

        assert summary["paid"] == 1
        submit.assert_not_awaited()
        assert submitted == []
        assert row.status == "paid"
        assert row.tx_hash == SEALED_HASH
        assert row.reconcile_attempts == 0  # a found payment is not a resubmit attempt

    @pytest.mark.asyncio
    async def test_recheck_unknown_defers(self, client, payout_session):
        """Sealed recheck cannot classify → defer, never sign blind."""
        session = payout_session
        row = _payout_row(submit_nonce=3)
        session.payouts.append(row)

        # query_transactions raising httpx.ConnectError inside
        # _find_sealed_reward_tx maps to _LOOKUP_UNKNOWN.
        query = AsyncMock(side_effect=[[], httpx.ConnectError("sealed rpc down")])
        with (
            patch(
                "aitbc.market.blockchain_rpc.BlockchainRPCClient.get_mempool",
                new_callable=AsyncMock,
                return_value={"success": True, "transactions": [], "count": 0},
            ),
            patch.object(client._rpc, "query_transactions", query),
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=5),
            patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock) as submit,
        ):
            summary = await client.reconcile_payouts(session)

        assert summary["deferred"] == 1
        submit.assert_not_awaited()
        assert row.reconcile_attempts == 0
        assert row.status == "failed"

    @pytest.mark.asyncio
    async def test_recheck_absent_still_signs_fresh(self, client, payout_session):
        """Guard: absent on BOTH reads → the #4444 fresh-nonce path holds."""
        session = payout_session
        row = _payout_row(submit_nonce=3)
        session.payouts.append(row)
        submitted: list[dict] = []

        query = AsyncMock(return_value=[])
        with (
            patch(
                "aitbc.market.blockchain_rpc.BlockchainRPCClient.get_mempool",
                new_callable=AsyncMock,
                return_value={"success": True, "transactions": [], "count": 0},
            ),
            patch.object(client._rpc, "query_transactions", query),
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=5),
            patch.object(
                client._rpc, "submit_transaction", new_callable=AsyncMock, side_effect=_fake_submit(submitted, client)
            ),
        ):
            summary = await client.reconcile_payouts(session)

        # #5107: the resubmit is back in flight, not paid — the bucket is
        # 'resubmitted' and only reconcile's sealed proof may mark the row paid.
        assert summary["resubmitted"] == 1
        assert submitted[0]["nonce"] == 5
        assert query.await_count == 2  # sweep read + post-nonce-read recheck


class TestDistributeReclaimSlotProof:
    """Pin (c): a reclaimed 'retry' row routes through ``_resubmit_nonce``."""

    async def _seed_retry_row(self, session, **kw):
        from poolhub.services.reward_shares import record_verified_share

        await record_verified_share(
            session,
            miner_id="miner-1",
            chain_id="ait-hub",
            epoch_number=0,
            shares=5000,
            evidence_tx_hash="0x" + "ab" * 32,
        )
        row = _payout_row(status="retry", reconcile_attempts=1, **kw)
        session.payouts.append(row)
        # The unique-constraint arbitration needs the key registered —
        # direct appends bypass flush(), so claim it explicitly.
        session.claimed.add((row.miner_id, row.chain_id, row.epoch_number))
        return row

    @pytest.mark.asyncio
    async def test_reclaimed_retry_reuses_open_slot_nonce(self, client, payout_session):
        """Open slot → the #4431 pin is reused, NOT the batch cursor's
        lowest-free nonce. sealed=2 < submit_nonce=3 makes the two
        diverge: pin → 3, fresh probe → 2."""
        session = payout_session
        row = await self._seed_retry_row(session, submit_nonce=3)
        submitted: list[dict] = []

        with (
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=2),
            patch.object(
                client._rpc, "submit_transaction", new_callable=AsyncMock, side_effect=_fake_submit(submitted, client)
            ),
        ):
            payouts = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

        # #5107: a successful (re)submit answers 'submitted' — in flight,
        # never paid before the sealed-chain proof.
        assert [p["status"] for p in payouts] == ["submitted"]
        assert submitted[0]["nonce"] == 3  # the pin, not lowest_free(2, {}) = 2
        assert row.status == "submitted"

    @pytest.mark.asyncio
    async def test_reclaimed_retry_finds_own_sealed_tx_no_submit(self, client, payout_session):
        """The strongest double-pay pin: reclaimed row, slot spent, and
        the ORIGINAL tx (paid to the pre-rotation recipient — recipient
        was preserved as a match key) sealed in the window. Mark paid,
        submit nothing."""
        session = payout_session
        row = await self._seed_retry_row(session, submit_nonce=3, recipient=OLD_RECIPIENT, tx_hash="0x" + "77" * 32)

        with (
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=5),
            patch.object(
                client._rpc,
                "get_transaction",
                new_callable=AsyncMock,
                return_value=_sealed_own_tx(recipient=OLD_RECIPIENT),
            ),
            patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock) as submit,
        ):
            payouts = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

        assert [p["status"] for p in payouts] == ["paid"]
        assert payouts[0]["tx_hash"] == SEALED_HASH
        submit.assert_not_awaited()
        assert row.status == "paid"
        assert row.tx_hash == SEALED_HASH

    @pytest.mark.asyncio
    async def test_reclaimed_retry_foreign_held_slot_defers(self, client, payout_session):
        """Slot open but occupied by a foreign pending tx → defer: no
        submit, row stays 'pending' for the sweep to resolve."""
        session = payout_session
        row = await self._seed_retry_row(session, submit_nonce=3)

        foreign = {
            "from": SIGNER_ADDRESS,
            "sender": SIGNER_ADDRESS,
            "to": "0x" + "ee" * 20,
            "amount": 1,
            "value": 1,
            "nonce": 3,
            "payload": {"job_id": "epoch-9-other", "purpose": "mining_reward"},
        }
        with (
            patch(
                "aitbc.market.blockchain_rpc.BlockchainRPCClient.get_mempool",
                new_callable=AsyncMock,
                return_value={"success": True, "transactions": [foreign], "count": 1},
            ),
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=3),
            patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock) as submit,
        ):
            payouts = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

        assert [p["status"] for p in payouts] == ["deferred"]
        submit.assert_not_awaited()
        assert row.status == "pending"  # claimed but unresolved — sweep picks it up
