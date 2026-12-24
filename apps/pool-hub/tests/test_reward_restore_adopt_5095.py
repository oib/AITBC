"""#5095 pins — a restored store must adopt the sealed reward, never re-pay.

AUDIT-POOLHUB-RESTORED-STORE-PAYS-AGAIN-1: the pool-hub database put back
from a backup loses the payout rows, so `_claim_payout` inserts fresh and
`_pay_claim` sends — while the first payment is already sealed on chain
under the stable job_id `epoch-<n>-<miner>`. Two sealed transactions with
the same job_id, about 27.78 AIT each, no chain lookup made.

Done-when: with an older store and the first payment sealed, the claim is
adopted and nothing is sent.

Harness: the reward-payout fake session + RPC seam patching exactly as the
idempotency/reconcile pins. The restore is modeled faithfully: the share
rows survive (they are the old store's content), the payout rows are gone,
the in-process policy memory is wiped — and the chain still carries the
first payment.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest
from poolhub.clients.blockchain import PoolHubBlockchainClient
from poolhub.services.reward_shares import record_verified_share

SIGNER_ADDRESS = "0x1a642f0E3c3aF545E7AcBD38b07251B3990914F1"
SIGNER_KEY = "0101010101010101010101010101010101010101010101010101010101010101"
WALLET = "0x000000000000000000000000000000000000dEaD"
PAYOUT_HEIGHT = 1500
SEALED_HASH = "0x" + "ab" * 32


async def seed_share(session, miner_id: str = "miner-1", shares: int = 5000, epoch_number: int = 0) -> None:
    await record_verified_share(
        session,
        miner_id=miner_id,
        chain_id="ait-hub",
        epoch_number=epoch_number,
        shares=shares,
        evidence_tx_hash="0x" + "cd" * 32,
    )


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


def _sealed_tx(amount: int, miner_id: str = "miner-1", epoch: int = 0, **over) -> dict:
    tx = {
        "tx_hash": SEALED_HASH,
        "transaction_hash": SEALED_HASH,
        "sender": SIGNER_ADDRESS,
        "recipient": WALLET,
        "value": amount,
        "status": "confirmed",
        "block_height": 42,
        "payload": {"job_id": f"epoch-{epoch}-{miner_id}", "purpose": "mining_reward"},
    }
    tx.update(over)
    return tx


def _restore_wipe(client, session) -> None:
    """The restore shape: payout rows gone (the backup predates them), the
    in-process policy memory wiped, shares intact."""
    session.payouts.clear()
    session.claimed.clear()
    client._reward_policy._epochs.clear()
    client._reward_policy._last_reward_epoch.clear()


def _amount_of(session) -> int:
    """What the distribution computes for the seeded share — needed because
    the share-to-amount conversion is the pool's own arithmetic."""
    return session.payouts[-1].amount if session.payouts else 0


async def _first_payment(client, session) -> int:
    """Run the original distribution: one payment submitted, amount is whatever
    the pool computed for the share. Returns the paid amount."""
    with (
        patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
        patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock, return_value={"tx_hash": SEALED_HASH}),
        patch.object(client._rpc, "query_transactions", new_callable=AsyncMock, return_value=[]),
    ):
        await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)
    return _amount_of(session)


# ---------------------------------------------------------------------------
# Attack pins — the audit's table row and its near neighbors
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restored_store_adopts_sealed_reward(client, payout_session, caplog):
    """ATTACK — the audit's done-when byte-for-byte: older store, first
    payment sealed → the claim is adopted and nothing is sent."""
    session = payout_session
    await seed_share(session)
    amount = await _first_payment(client, session)
    assert amount > 0

    _restore_wipe(client, session)
    sealed = _sealed_tx(amount)

    with (
        patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=1),
        patch.object(
            client._rpc, "submit_transaction", new_callable=AsyncMock, return_value={"tx_hash": "0xsecond"}
        ) as submit,
        patch.object(client._rpc, "query_transactions", new_callable=AsyncMock, return_value=[sealed]),
    ):
        with caplog.at_level(logging.CRITICAL):
            outcomes = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

    assert submit.await_count == 0, "the restore re-paid a reward already sealed on chain"
    row = session.payouts[-1] if session.payouts else None
    assert row is not None and row.status == "paid", "the claim must be adopted as paid, not left pending"
    assert row.tx_hash == SEALED_HASH
    assert [o["status"] for o in outcomes] == ["paid"]
    assert any("ALERT" in m for m in caplog.messages), "the adoption is the restore detector — it must raise the alert"


@pytest.mark.asyncio
async def test_inflight_first_payment_defers_the_resend(client, payout_session):
    """ATTACK — the narrower window of the same hole: the first payment is
    still in the mempool (submitted after the backup, not yet sealed).
    Re-paying now double-pays as soon as both land."""
    session = payout_session
    await seed_share(session)
    amount = await _first_payment(client, session)

    _restore_wipe(client, session)
    inflight = {
        "from": SIGNER_ADDRESS,
        "sender": SIGNER_ADDRESS,
        "to": WALLET,
        "recipient": WALLET,
        "amount": amount,
        "value": amount,
        "nonce": 0,
        "payload": {"job_id": "epoch-0-miner-1", "purpose": "mining_reward"},
    }

    with (
        patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=1),
        patch.object(
            client._rpc, "submit_transaction", new_callable=AsyncMock, return_value={"tx_hash": "0xsecond"}
        ) as submit,
        patch.object(client._rpc, "query_transactions", new_callable=AsyncMock, return_value=[]),
        patch(
            "aitbc.market.blockchain_rpc.BlockchainRPCClient.get_mempool",
            new_callable=AsyncMock,
            return_value={"success": True, "transactions": [inflight], "count": 1},
        ),
    ):
        outcomes = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

    assert submit.await_count == 0, "the first payment is in flight — re-paying double-pays when both land"
    assert [o["status"] for o in outcomes] != ["paid"]


@pytest.mark.asyncio
async def test_scan_failure_defers_fail_closed(client, payout_session):
    """ATTACK — the lookup itself cannot answer: nothing may move. Paying
    on an unproven absence is the same double-pay with extra steps."""
    import httpx

    session = payout_session
    await seed_share(session)
    await _first_payment(client, session)
    _restore_wipe(client, session)

    with (
        patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=1),
        patch.object(
            client._rpc, "submit_transaction", new_callable=AsyncMock, return_value={"tx_hash": "0xsecond"}
        ) as submit,
        patch.object(client._rpc, "query_transactions", new_callable=AsyncMock, side_effect=httpx.ConnectError("rpc down")),
    ):
        outcomes = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

    assert submit.await_count == 0, "an unproven absence must never send — fail closed"
    assert [o["status"] for o in outcomes] != ["paid"]


# ---------------------------------------------------------------------------
# Controls — the normal path must not change
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_absence_proven_pays_normally(client, payout_session):
    """CONTROL — the chain provably knows nothing about this reward (the
    normal first-distribution shape): pay exactly as before."""
    session = payout_session
    await seed_share(session)

    with (
        patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
        patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock, return_value={"tx_hash": "tx-1"}) as submit,
        patch.object(client._rpc, "query_transactions", new_callable=AsyncMock, return_value=[]),
    ):
        outcomes = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

    # #5107 doctrine composed: admission writes 'submitted' — 'paid' belongs
    # to reconcile's sealed proof alone. The control's intent is unchanged:
    # absence-proven pays exactly once, no deferral, no adoption.
    assert [o["status"] for o in outcomes] == ["submitted"]
    assert submit.await_count == 1


@pytest.mark.asyncio
async def test_amount_mismatch_is_not_adopted(client, payout_session):
    """CONTROL — a sealed tx carrying the job_id but a different amount is
    not this payout's payment: the obligation differs, so no adoption."""
    session = payout_session
    await seed_share(session)
    amount = await _first_payment(client, session)
    _restore_wipe(client, session)
    foreign = _sealed_tx(amount + 1)  # same job_id, different value

    with (
        patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=1),
        patch.object(
            client._rpc, "submit_transaction", new_callable=AsyncMock, return_value={"tx_hash": "0xsecond"}
        ) as submit,
        patch.object(client._rpc, "query_transactions", new_callable=AsyncMock, return_value=[foreign]),
    ):
        await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

    assert submit.await_count == 1, "a different amount is not this obligation's payment — the reward is still owed"
