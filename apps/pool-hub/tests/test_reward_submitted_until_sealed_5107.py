"""Hermetic pins for #5107 — a reward is marked paid on pool admission.

AUDIT-POOLHUB-PAID-ON-ADMISSION-1: ``_pay_claim`` wrote ``status = "paid"``
when the node took the transaction into its pool. A dropped transaction
left the row "paid" forever: no pass re-reads a paid row, and a second
distribution for the epoch answered ``already_paid`` — the reward was lost.

Fix under test: the row stays ``submitted`` until a sealed-chain proof
marks it ``paid``; ``reconcile_payouts`` scans submitted rows through its
existing mempool-first/sealed-read/slot-proof machinery, so a dropped
reward is paid exactly once by reconcile and ``paid`` means sealed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from poolhub.clients.blockchain import PoolHubBlockchainClient
from poolhub.models import RewardPayout, RewardShare

SIGNER_ADDRESS = "0x1a642f0E3c3aF545E7AcBD38b07251B3990914F1"
SIGNER_KEY = "0101010101010101010101010101010101010101010101010101010101010101"
EVIDENCE = "0x" + "ab" * 32
PAYOUT_HEIGHT = 1500  # epoch 1 current, epoch 0 finalized


@pytest.fixture
def client():
    return PoolHubBlockchainClient(signer_address=SIGNER_ADDRESS, signer_private_key=SIGNER_KEY)


async def _share(session, miner_id: str, shares: int = 5000, epoch: int = 0) -> None:
    session.shares.append(
        RewardShare(
            miner_id=miner_id,
            chain_id="ait-hub",
            epoch_number=epoch,
            shares=shares,
            jobs_completed=1,
            source="verified_chain",
            evidence_tx_hash=EVIDENCE,
            verified=True,
        )
    )


def _payout_row(miner_id: str = "miner-1", epoch: int = 0, amount: int = 5000, **kw) -> RewardPayout:
    defaults = {
        "miner_id": miner_id,
        "chain_id": "ait-hub",
        "epoch_number": epoch,
        "amount": amount,
        "status": "submitted",
        "tx_hash": "0x" + "11" * 32,
        "recipient": SIGNER_ADDRESS,
        "submit_nonce": 0,
        "created_at": datetime.now(UTC) - timedelta(hours=2),
        "last_submitted_at": datetime.now(UTC) - timedelta(hours=1),
        "reconcile_attempts": 0,
    }
    defaults.update(kw)
    return RewardPayout(**defaults)


def _mempool(txs: list[dict] | None = None):
    return {"success": True, "transactions": txs or [], "count": len(txs or [])}


def _sealed_reward_tx(tx_hash: str, epoch: int = 0, miner_id: str = "miner-1", amount: int = 5000) -> dict:
    return {
        "tx_hash": tx_hash,
        "from": SIGNER_ADDRESS,
        "to": SIGNER_ADDRESS,
        "value": amount,
        "nonce": 0,
        "payload": {"job_id": f"epoch-{epoch}-{miner_id}", "purpose": "mining_reward"},
        "type": "TRANSFER",
        "chain_id": "ait-hub",
        "status": "confirmed",
        "block_height": 1400,
    }


class TestAdmissionIsNotPaid:
    @pytest.mark.asyncio
    async def test_admitted_reward_row_is_submitted_not_paid(self, client, payout_session):
        """The core abolished contract: a successful pool admission leaves the
        row 'submitted' — never 'paid' — because nothing has sealed yet."""
        session = payout_session
        await _share(session, "miner-1")

        with (
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
            patch.object(
                client._rpc, "submit_transaction", new_callable=AsyncMock, return_value={"tx_hash": "0x" + "22" * 32}
            ),
            patch(
                "aitbc.market.blockchain_rpc.BlockchainRPCClient.get_mempool",
                new_callable=AsyncMock,
                return_value=_mempool(),
            ),
            # #5095 composition: the fresh-claim path now proves chain-truth
            # absence before the first send, so the harness must answer that
            # lookup — empty means absence proven, which is what this pin
            # assumes about the chain (no restore, no prior payment).
            patch.object(client._rpc, "query_transactions", new_callable=AsyncMock, return_value=[]),
        ):
            payouts = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

        assert len(payouts) == 1
        assert payouts[0]["status"] == "submitted", payouts
        rows = list(session.payouts)
        assert rows and rows[0].status == "submitted", f"admission must not write paid, row is {rows[0].status!r}"

    @pytest.mark.asyncio
    async def test_dropped_reward_is_repaid_once_by_reconcile(self, client, payout_session):
        """The audit repro: admitted then dropped. The row reads 'submitted',
        the chain shows nothing anywhere — reconcile resubmits through the
        slot proof and the reward is paid exactly once."""
        session = payout_session
        row = _payout_row(status="submitted", submit_nonce=0)
        session.payouts.append(row)

        async def _no_sealed(*a, **kw):
            return []

        with (
            patch.object(client._rpc, "query_transactions", new_callable=AsyncMock, side_effect=_no_sealed),
            patch.object(client._rpc, "get_transaction", new_callable=AsyncMock, return_value={}),
            patch(
                "aitbc.market.blockchain_rpc.BlockchainRPCClient.get_mempool",
                new_callable=AsyncMock,
                return_value=_mempool(),
            ),
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
            patch.object(
                client._rpc, "submit_transaction", new_callable=AsyncMock, return_value={"tx_hash": "0x" + "33" * 32}
            ) as submit,
        ):
            summary = await client.reconcile_payouts(session)

        assert summary["checked"] == 1, summary
        assert summary["resubmitted"] == 1, summary
        assert submit.await_count == 1, "the dropped reward must be resubmitted exactly once"
        # The resubmit re-enters as submitted/in-flight — never paid without a seal.
        assert row.status in ("submitted", "pending"), row.status

    @pytest.mark.asyncio
    async def test_sealed_reward_marks_the_row_paid(self, client, payout_session):
        """paid means sealed: a submitted row whose tx sits in a block is
        marked paid by reconcile — the only honest path to 'paid'."""
        session = payout_session
        tx_hash = "0x" + "44" * 32
        row = _payout_row(status="submitted", tx_hash=tx_hash)
        session.payouts.append(row)

        with (
            patch.object(client._rpc, "query_transactions", new_callable=AsyncMock, return_value=[_sealed_reward_tx(tx_hash)]),
            patch.object(client._rpc, "get_transaction", new_callable=AsyncMock, return_value=_sealed_reward_tx(tx_hash)),
            patch(
                "aitbc.market.blockchain_rpc.BlockchainRPCClient.get_mempool",
                new_callable=AsyncMock,
                return_value=_mempool(),
            ),
        ):
            summary = await client.reconcile_payouts(session)

        assert summary["paid"] == 1, summary
        assert row.status == "paid"
        assert row.tx_hash == tx_hash

    @pytest.mark.asyncio
    async def test_fresh_submitted_row_is_not_raced(self, client, payout_session):
        """CONTROL (unchanged guard): a submitted row inside the min-age window
        is in-flight — the sweep must not re-examine it."""
        session = payout_session
        row = _payout_row(status="submitted", last_submitted_at=datetime.now(UTC))
        session.payouts.append(row)

        with patch.object(client._rpc, "query_transactions", new_callable=AsyncMock) as qt:
            summary = await client.reconcile_payouts(session)

        assert summary["checked"] == 0
        qt.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_inflight_mempool_reward_stays_pending(self, client, payout_session):
        """CONTROL (unchanged): a submitted row whose tx is still in the pool
        is left alone — no resubmit, no state change."""
        session = payout_session
        tx_hash = "0x" + "55" * 32
        row = _payout_row(status="submitted", tx_hash=tx_hash)
        session.payouts.append(row)
        pending = {
            "from": SIGNER_ADDRESS.lower(),
            "to": SIGNER_ADDRESS.lower(),
            "amount": 5000,
            "nonce": 0,
            "payload": {"job_id": "epoch-0-miner-1", "purpose": "mining_reward"},
        }

        with (
            patch.object(client._rpc, "query_transactions", new_callable=AsyncMock, return_value=[]),
            patch.object(client._rpc, "get_transaction", new_callable=AsyncMock, return_value={}),
            patch(
                "aitbc.market.blockchain_rpc.BlockchainRPCClient.get_mempool",
                new_callable=AsyncMock,
                return_value=_mempool([pending]),
            ),
            patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock) as submit,
        ):
            summary = await client.reconcile_payouts(session)

        assert summary["still_pending"] == 1, summary
        assert submit.await_count == 0
        assert row.status == "submitted"

    @pytest.mark.asyncio
    async def test_submitted_row_blocks_redistribution(self, client, payout_session):
        """CONTROL: a submitted row is not resurrected by a second distribution
        — the in-flight payment must not double-pay."""
        session = payout_session
        await _share(session, "miner-1")
        row = _payout_row(status="submitted")
        session.payouts.append(row)

        with (
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=1),
            patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock) as submit,
            patch(
                "aitbc.market.blockchain_rpc.BlockchainRPCClient.get_mempool",
                new_callable=AsyncMock,
                return_value=_mempool(),
            ),
        ):
            payouts = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

        assert submit.await_count == 0, "an in-flight reward must never be resubmitted by distribute"
        assert any(p["status"] == "already_paid" for p in payouts), payouts
