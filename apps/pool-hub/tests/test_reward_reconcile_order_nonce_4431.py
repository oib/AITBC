"""#4431 pins: reward reconcile order + resubmit nonce pinning.

AUDIT-SWE-POOLHUB-REWARD-RECONCILE-ORDER-DOUBLE-PAY-1: the sweep checked the
SEALED lookup before the mempool lookup, so a payout that sealed between the
two reads was missed by both (gone from mempool, not yet visible sealed) and
resubmitted at a FRESH nonce — paid twice. And a truncated mempool window
read as "absent" for the same reason.

Fix under test:

- ``_reconcile_row`` probes the mempool FIRST (in-flight → still_pending,
  sealed lookup never runs) then the sealed lookup — a tx that seals
  mid-check is found by the sealed read that follows.
- ``_resubmit_absent_payout`` reuses ``row.submit_nonce`` (stamped by
  ``_pay_claim`` in the pre-submit commit) so the retry occupies the SAME
  (sender, nonce) slot — at most one tx per slot can seal, so even a wrong
  "provably absent" verdict cannot pay twice.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from poolhub.clients.blockchain import PoolHubBlockchainClient
from poolhub.models import RewardPayout

SIGNER_ADDRESS = "0x1a642f0E3c3aF545E7AcBD38b07251B3990914F1"
SIGNER_KEY = "0101010101010101010101010101010101010101010101010101010101010101"
WALLET = "0x000000000000000000000000000000000000dEaD"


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
        "last_submitted_at": datetime.now(UTC) - timedelta(hours=1),
        "reconcile_attempts": 0,
    }
    defaults.update(kw)
    return RewardPayout(**defaults)


def _job_payload(miner_id: str = "miner-1", epoch: int = 0) -> dict:
    return {"job_id": f"epoch-{epoch}-{miner_id}", "purpose": "mining_reward"}


def _mempool_tx(row: RewardPayout, **over) -> dict:
    tx = {
        "from": SIGNER_ADDRESS,
        "sender": SIGNER_ADDRESS,
        "to": WALLET,
        "recipient": WALLET,
        "amount": row.amount,
        "value": row.amount,
        "nonce": 3,
        "payload": _job_payload(row.miner_id, row.epoch_number),
    }
    tx.update(over)
    return tx


def _sealed_tx(row: RewardPayout, **over) -> dict:
    tx = {
        "tx_hash": "0xsealedreward",
        "transaction_hash": "0xsealedreward",
        "sender": SIGNER_ADDRESS,
        "recipient": WALLET,
        "value": row.amount,
        "status": "confirmed",
        "block_height": 42,
        "payload": _job_payload(row.miner_id, row.epoch_number),
    }
    tx.update(over)
    return tx


def _mempool(txs: list[dict]) -> dict:
    return {"success": True, "transactions": txs, "count": len(txs)}


def _absent_mempool():
    return patch(
        "aitbc.market.blockchain_rpc.BlockchainRPCClient.get_mempool",
        new_callable=AsyncMock,
        return_value=_mempool([]),
    )


def _absent_sealed(client):
    return patch.object(client._rpc, "query_transactions", new_callable=AsyncMock, return_value=[])


class TestReconcileOrder:
    @pytest.mark.asyncio
    async def test_mempool_in_flight_short_circuits_sealed_lookup(self, client, payout_session):
        """#4431 order pin: an in-flight mempool entry resolves still_pending
        WITHOUT touching the sealed lookup — under the old sealed-first
        order this row paid a sealed-query round-trip first, and a tx that
        sealed between the reads fell through both probes."""
        session = payout_session
        row = _payout_row()
        session.payouts.append(row)

        with (
            patch(
                "aitbc.market.blockchain_rpc.BlockchainRPCClient.get_mempool",
                new_callable=AsyncMock,
                return_value=_mempool([_mempool_tx(row)]),
            ),
            patch.object(client._rpc, "query_transactions", new_callable=AsyncMock) as qt,
        ):
            summary = await client.reconcile_payouts(session)

        assert summary["still_pending"] == 1
        qt.assert_not_awaited()
        assert row.status == "failed"  # untouched — still in flight

    @pytest.mark.asyncio
    async def test_seal_mid_check_is_found_by_sealed_read(self, client, payout_session):
        """The race the reorder closes: mempool already empty (tx sealed and
        left the pool) but the sealed read sees it → paid, never resubmitted."""
        session = payout_session
        row = _payout_row()
        session.payouts.append(row)

        with (
            _absent_mempool(),
            patch.object(client._rpc, "query_transactions", new_callable=AsyncMock, return_value=[_sealed_tx(row)]) as qt,
            patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock) as submit,
        ):
            summary = await client.reconcile_payouts(session)

        assert summary["paid"] == 1
        qt.assert_awaited()
        submit.assert_not_awaited()
        assert row.status == "paid"
        assert row.tx_hash == "0xsealedreward"

    @pytest.mark.asyncio
    async def test_mempool_unknown_never_reaches_sealed_or_submit(self, client, payout_session):
        """A failed mempool probe is 'cannot tell' — unknown, no resubmit."""
        session = payout_session
        row = _payout_row()
        session.payouts.append(row)

        with (
            patch(
                "aitbc.market.blockchain_rpc.BlockchainRPCClient.get_mempool",
                new_callable=AsyncMock,
                side_effect=OSError("mempool down"),
            ),
            patch.object(client._rpc, "query_transactions", new_callable=AsyncMock) as qt,
            patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock) as submit,
        ):
            summary = await client.reconcile_payouts(session)

        assert summary["unknown"] == 1
        qt.assert_not_awaited()
        submit.assert_not_awaited()


class TestResubmitNoncePin:
    @pytest.mark.asyncio
    async def test_resubmit_reuses_original_submit_nonce(self, client, payout_session):
        """#4431 core pin: the resubmit occupies the SAME (sender, nonce)
        slot as the original attempt — same slot admits one sealed tx, so
        a wrong absence verdict dedups instead of double-paying. No fresh
        nonce probe runs."""
        session = payout_session
        row = _payout_row(submit_nonce=7)
        session.payouts.append(row)

        submitted: list[dict] = []

        async def fake_submit(tx, **kw):
            submitted.append(tx)
            # The node assigns the deterministic content hash — echo it back
            # like the real RPC does.
            return {"success": True, "transaction_hash": client._expected_tx_hash(tx)}

        with (
            _absent_mempool(),
            _absent_sealed(client),
            # #4444 slot proof: sealed 0 <= slot 7 and the slot is
            # unoccupied — the pin still applies.
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
            patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock, side_effect=fake_submit),
        ):
            summary = await client.reconcile_payouts(session)

        # #5107: resubmit-success is back in flight — bucket 'resubmitted',
        # never paid before reconcile's sealed proof.
        assert summary["resubmitted"] == 1
        assert len(submitted) == 1
        assert submitted[0]["nonce"] == 7
        # Deterministic hash: the pinned resubmit reproduces the ORIGINAL
        # tx_hash, so the row's exact-hash lookup key never drifts.
        assert row.tx_hash == client._expected_tx_hash(submitted[0])
        assert row.submit_nonce == 7

    @pytest.mark.asyncio
    async def test_resubmit_without_stored_nonce_falls_back_to_probe(self, client, payout_session):
        """Pre-#4431 rows (submit_nonce NULL) keep the old fresh-probe
        behavior — pinning is impossible without the stored nonce."""
        session = payout_session
        row = _payout_row(submit_nonce=None)
        session.payouts.append(row)

        submitted: list[dict] = []

        async def fake_submit(tx, **kw):
            submitted.append(tx)
            return {"success": True, "transaction_hash": "0xresub"}

        with (
            _absent_mempool(),
            _absent_sealed(client),
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0) as get_nonce,
            patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock, side_effect=fake_submit),
        ):
            summary = await client.reconcile_payouts(session)

        # #5107: resubmit-success is back in flight — bucket 'resubmitted'.
        assert summary["resubmitted"] == 1
        get_nonce.assert_awaited()
        assert len(submitted) == 1
        assert submitted[0]["nonce"] == 0  # lowest free above sealed 0, empty mempool
        assert row.submit_nonce == 0  # stamped for the NEXT resubmit
