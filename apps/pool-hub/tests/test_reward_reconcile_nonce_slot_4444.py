"""#4444 pins: reward resubmit nonce-slot proof + exhausted gauge.

AUDIT-POOLHUB-PINNED-RESUBMIT-NONCE-STALE-EXHAUSTS-1: #4431 pinned every
resubmit to ``row.submit_nonce`` unconditionally. As soon as a later
payout reused that slot, the pin signed a guaranteed-stale nonce — the
node refused it, the row burned its 3 reconcile attempts and parked
'exhausted' with the miner unpaid and nothing alerting.

Fix under test (``_resubmit_nonce``):

- slot open (``submit_nonce`` >= sealed and unoccupied) → keep the pin;
- slot spent (``submit_nonce <`` sealed; the sealed lookup already proved
  this payout absent) → sign at the lowest free nonce;
- slot held by a foreign pending tx, or slot state unprovable → defer
  WITHOUT consuming a reconcile attempt;
- ``submit_nonce`` NULL (pre-#4431 rows) → fresh probe, unchanged.

Plus ``poolhub_reward_payouts_exhausted`` is published by the sweep so a
parked row alerts instead of sitting silent.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from poolhub.app.prometheus import reward_payouts_exhausted_gauge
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


def _foreign_tx(nonce: int) -> dict:
    """A pending signer tx that is NOT this payout — occupies the slot."""
    return {
        "from": SIGNER_ADDRESS,
        "sender": SIGNER_ADDRESS,
        "to": "0x000000000000000000000000000000000000bEEF",
        "recipient": "0x000000000000000000000000000000000000bEEF",
        "amount": 1,
        "value": 1,
        "nonce": nonce,
        "payload": {"job_id": "epoch-9-other-miner", "purpose": "mining_reward"},
    }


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


def _fake_submit(submitted: list[dict], client):
    async def fake(tx, **kw):
        submitted.append(tx)
        return {"success": True, "transaction_hash": client._expected_tx_hash(tx)}

    return fake


class TestNonceSlotProof:
    @pytest.mark.asyncio
    async def test_open_slot_keeps_pin(self, client, payout_session):
        """sealed == slot and unoccupied → the #4431 pin still applies."""
        session = payout_session
        row = _payout_row(submit_nonce=3)
        session.payouts.append(row)
        submitted: list[dict] = []

        with (
            _absent_mempool(),
            _absent_sealed(client),
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=3),
            patch.object(
                client._rpc, "submit_transaction", new_callable=AsyncMock, side_effect=_fake_submit(submitted, client)
            ),
        ):
            summary = await client.reconcile_payouts(session)

        # #5107: resubmit-success is back in flight, not paid — the row
        # is 'submitted' until reconcile's sealed proof.
        assert summary["resubmitted"] == 1
        assert submitted[0]["nonce"] == 3

    @pytest.mark.asyncio
    async def test_spent_slot_signs_fresh_nonce(self, client, payout_session):
        """The audit's bug: a later payout sealed at the pinned slot, so
        the account nonce moved past it. The pin is dead — sign at the
        lowest free nonce instead of burning attempts on stale refusals."""
        session = payout_session
        row = _payout_row(submit_nonce=3)
        session.payouts.append(row)
        submitted: list[dict] = []

        with (
            _absent_mempool(),
            _absent_sealed(client),
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=5),
            patch.object(
                client._rpc, "submit_transaction", new_callable=AsyncMock, side_effect=_fake_submit(submitted, client)
            ),
        ):
            summary = await client.reconcile_payouts(session)

        # #5107: resubmit-success is back in flight, not paid — the row
        # is 'submitted' until reconcile's sealed proof.
        assert summary["resubmitted"] == 1
        assert submitted[0]["nonce"] == 5  # lowest free at/above sealed 5
        assert row.submit_nonce == 5  # re-pinned for the next resubmit

    @pytest.mark.asyncio
    async def test_spent_slot_gap_fills_above_occupied(self, client, payout_session):
        """Spent slot + pending foreign tx at sealed → fresh nonce skips it."""
        session = payout_session
        row = _payout_row(submit_nonce=3)
        session.payouts.append(row)
        submitted: list[dict] = []

        with (
            patch(
                "aitbc.market.blockchain_rpc.BlockchainRPCClient.get_mempool",
                new_callable=AsyncMock,
                return_value=_mempool([_foreign_tx(5)]),
            ),
            _absent_sealed(client),
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=5),
            patch.object(
                client._rpc, "submit_transaction", new_callable=AsyncMock, side_effect=_fake_submit(submitted, client)
            ),
        ):
            summary = await client.reconcile_payouts(session)

        # #5107: resubmit-success is back in flight, not paid — the row
        # is 'submitted' until reconcile's sealed proof.
        assert summary["resubmitted"] == 1
        assert submitted[0]["nonce"] == 6

    @pytest.mark.asyncio
    async def test_foreign_held_slot_defers_without_attempt(self, client, payout_session):
        """Slot still open but held by ANOTHER pending tx — signing the
        pin is a guaranteed refusal. Defer: no submit, no attempt burned."""
        session = payout_session
        row = _payout_row(submit_nonce=3)
        session.payouts.append(row)

        with (
            patch(
                "aitbc.market.blockchain_rpc.BlockchainRPCClient.get_mempool",
                new_callable=AsyncMock,
                return_value=_mempool([_foreign_tx(3)]),
            ),
            _absent_sealed(client),
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=3),
            patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock) as submit,
        ):
            summary = await client.reconcile_payouts(session)

        assert summary["deferred"] == 1
        submit.assert_not_awaited()
        assert row.reconcile_attempts == 0  # deferral must not burn the budget
        assert row.status == "failed"  # untouched — not even flipped to pending

    @pytest.mark.asyncio
    async def test_unprovable_slot_defers_without_attempt(self, client, payout_session):
        """Nonce probe failure → cannot prove the slot — defer, don't sign
        blind and don't burn an attempt."""
        session = payout_session
        row = _payout_row(submit_nonce=3)
        session.payouts.append(row)

        with (
            _absent_mempool(),
            _absent_sealed(client),
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, side_effect=OSError("nonce rpc down")),
            patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock) as submit,
        ):
            summary = await client.reconcile_payouts(session)

        assert summary["deferred"] == 1
        submit.assert_not_awaited()
        assert row.reconcile_attempts == 0
        assert row.status == "failed"


class TestExhaustedGauge:
    @pytest.mark.asyncio
    async def test_sweep_publishes_exhausted_row_count(self, client, payout_session):
        """An 'exhausted' row is terminal and unpaid — the sweep publishes
        the live count so an alert can fire instead of it parking silent."""
        session = payout_session
        session.payouts.append(_payout_row(status="exhausted", reconcile_attempts=3))
        reward_payouts_exhausted_gauge.set(0)
        try:
            with _absent_mempool(), _absent_sealed(client):
                await client.reconcile_payouts(session)
            assert reward_payouts_exhausted_gauge._value.get() == 1
        finally:
            reward_payouts_exhausted_gauge.set(0)
