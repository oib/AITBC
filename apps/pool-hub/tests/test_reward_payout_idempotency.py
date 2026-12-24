"""Reward distribution pays each miner at most once per epoch (APP-29, #3058).

RewardPayout has existed since v0.6.7 with the docstring "prevent duplicate payouts", but
no migration created its table and nothing ever wrote to it. Duplicate protection lived in
RewardPolicy's in-process dicts, which are lost on restart and not shared between
replicas -- so the same miner could be paid twice for the same epoch.

#3058 changed the payout path: amounts now derive from the persistent,
evidence-backed ``reward_shares`` table (never the in-memory policy), only the
last finalized epoch is payable, and nonces are allocated mempool-aware.

Decision-logic tests run everywhere. They drive distribute_rewards with a
session whose flush raises IntegrityError on a repeated (miner, chain, epoch), and
assert no transaction is submitted for an already-claimed payout. This is the logic
that decides whether money moves.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest
from poolhub.clients.blockchain import PoolHubBlockchainClient
from poolhub.services.reward_shares import record_verified_share


# Deterministic secp256k1 pair; the client verifies the address matches the key.
SIGNER_ADDRESS = "0x1a642f0E3c3aF545E7AcBD38b07251B3990914F1"
SIGNER_KEY = "0101010101010101010101010101010101010101010101010101010101010101"

# Epoch 0 spans blocks 0-999; height 1500 puts us in epoch 1 with epoch 0
# finalized (needs > 999 + 3 finality = 1002).
PAYOUT_HEIGHT = 1500


async def seed_share(session, miner_id: str = "miner-1", shares: int = 5000, epoch_number: int = 0) -> None:
    """Write a verified share row — the only input the payout path reads."""
    await record_verified_share(
        session,
        miner_id=miner_id,
        chain_id="ait-hub",
        epoch_number=epoch_number,
        shares=shares,
        evidence_tx_hash="0x" + "ab" * 32,
    )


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


class TestPayoutClaiming:
    @pytest.mark.asyncio
    async def test_first_claim_succeeds(self, client, payout_session):
        session = payout_session

        claim = await client._claim_payout(session=session, miner_id="miner-1", epoch_number=7, amount=500)

        assert claim is not None
        assert claim.status == "pending"
        assert claim.epoch_number == 7

    @pytest.mark.asyncio
    async def test_second_claim_for_same_epoch_is_refused(self, client, payout_session):
        session = payout_session

        first = await client._claim_payout(session=session, miner_id="miner-1", epoch_number=7, amount=500)
        second = await client._claim_payout(session=session, miner_id="miner-1", epoch_number=7, amount=500)

        assert first is not None
        assert second is None, "a second claim for the same miner+epoch must be refused"
        assert session.rollbacks == 1

    @pytest.mark.asyncio
    async def test_same_miner_different_epoch_is_allowed(self, client, payout_session):
        session = payout_session

        first = await client._claim_payout(session=session, miner_id="miner-1", epoch_number=7, amount=500)
        later = await client._claim_payout(session=session, miner_id="miner-1", epoch_number=8, amount=500)

        assert first is not None
        assert later is not None

    @pytest.mark.asyncio
    async def test_different_miners_same_epoch_are_allowed(self, client, payout_session):
        session = payout_session

        one = await client._claim_payout(session=session, miner_id="miner-1", epoch_number=7, amount=500)
        two = await client._claim_payout(session=session, miner_id="miner-2", epoch_number=7, amount=500)

        assert one is not None
        assert two is not None


class TestDistributionIsIdempotent:
    """The property that matters: a repeated run must not submit a second transaction."""

    @pytest.mark.asyncio
    async def test_rerun_does_not_submit_again(self, client, payout_session):
        session = payout_session
        await seed_share(session)

        with (
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
            patch.object(
                client._rpc, "submit_transaction", new_callable=AsyncMock, return_value={"tx_hash": "tx-1"}
            ) as submit,
        ):
            first = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

            # Simulate the state a restart produces: in-process bookkeeping wiped, the
            # database row still there. This is the exact scenario that paid twice.
            client._reward_policy._epochs.clear()
            client._reward_policy._last_reward_epoch.clear()

            second = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

        # #5107: a successful submit answers 'submitted' now — the payment is
        # in flight, not paid; only reconcile's sealed proof marks paid.
        assert [p["status"] for p in first] == ["submitted"]
        assert [p["status"] for p in second] == ["already_paid"]
        assert submit.await_count == 1, "the reward transaction was submitted more than once"

    @pytest.mark.asyncio
    async def test_a_second_replica_does_not_pay_again(self, client, payout_session):
        """Two clients, separate in-process state, one shared database."""
        other = PoolHubBlockchainClient(signer_address=SIGNER_ADDRESS, signer_private_key=SIGNER_KEY)
        session = payout_session
        await seed_share(session)

        with (
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
            patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock, return_value={"tx_hash": "tx-1"}),
            patch.object(other._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
            patch.object(
                other._rpc, "submit_transaction", new_callable=AsyncMock, return_value={"tx_hash": "tx-2"}
            ) as second_submit,
        ):
            await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)
            replica = await other.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

        assert [p["status"] for p in replica] == ["already_paid"]
        assert second_submit.await_count == 0, "the second replica paid the same miner again"

    @pytest.mark.asyncio
    async def test_claim_is_kept_when_submission_fails(self, client, payout_session):
        """A failed submission must not release the claim.

        The chain may or may not have accepted it; retrying blindly is how double payments
        happen. The row stays as 'failed' for reconciliation.
        """
        session = payout_session
        await seed_share(session)

        with (
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
            patch.object(
                client._rpc, "submit_transaction", new_callable=AsyncMock, side_effect=httpx.ConnectError("Network error")
            ),
        ):
            payouts = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

        assert payouts[0]["status"] == "failed"
        assert "Network error" in payouts[0]["error"]
        assert ("miner-1", client._chain_id, payouts[0]["epoch"]) in session.claimed

    @pytest.mark.asyncio
    async def test_successful_payout_records_tx_hash(self, client, payout_session):
        session = payout_session
        await seed_share(session)

        with (
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
            patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock, return_value={"tx_hash": "tx-abc"}),
        ):
            await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

        row = session.added[-1]
        # #5107: admission is not payment — the row is 'submitted' with the
        # hash recorded, and paid_at stays NULL until a sealed-chain proof.
        assert row.status == "submitted"
        assert row.tx_hash == "tx-abc"
        assert row.paid_at is None

    @pytest.mark.asyncio
    async def test_node_transaction_hash_key_is_accepted(self, client, payout_session):
        """POST /rpc/transaction answers {"success": true, "transaction_hash": ...}.

        Reading only "tx_hash" marked every payout paid with an empty hash —
        the #1570 residual. The real node key must produce a paid row with the
        hash recorded.
        """
        session = payout_session
        await seed_share(session)

        with (
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
            patch.object(
                client._rpc,
                "submit_transaction",
                new_callable=AsyncMock,
                return_value={"success": True, "transaction_hash": "0xabc123", "message": "ok"},
            ),
        ):
            payouts = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

        assert [p["status"] for p in payouts] == ["submitted"]
        assert payouts[0]["tx_hash"] == "0xabc123"
        row = session.added[-1]
        assert row.status == "submitted"
        assert row.tx_hash == "0xabc123"

    @pytest.mark.asyncio
    async def test_empty_tx_hash_is_failure_not_paid(self, client, payout_session):
        """A success-shaped response with no hash must not wedge the epoch slot as 'paid'."""
        session = payout_session
        await seed_share(session)

        with (
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
            patch.object(
                client._rpc,
                "submit_transaction",
                new_callable=AsyncMock,
                return_value={"success": True, "message": "no hash"},
            ),
        ):
            payouts = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

        assert [p["status"] for p in payouts] == ["failed"]
        row = session.added[-1]
        assert row.status == "failed"
        # #3058 respin: tx_hash now holds the deterministic PRE-SUBMIT hash
        # (the reconciliation lookup key), persisted before the chain call —
        # a failed row carrying it is correct; only 'paid' would be wrong.
        assert row.tx_hash

    @pytest.mark.asyncio
    async def test_explicit_rejection_is_failure_not_paid(self, client, payout_session):
        session = payout_session
        await seed_share(session)

        with (
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
            patch.object(
                client._rpc,
                "submit_transaction",
                new_callable=AsyncMock,
                return_value={"success": False, "error": "insufficient funds"},
            ),
        ):
            payouts = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

        assert [p["status"] for p in payouts] == ["failed"]
        assert session.added[-1].status == "failed"


class TestRewardRecipientIsWalletAddress:
    """#1401 — the signed tx's `to` must be the miner's wallet_address, not miner_id."""

    @pytest.mark.asyncio
    async def test_reward_is_paid_to_wallet_address_not_miner_id(self, client, payout_session):
        session = payout_session
        await seed_share(session)

        with (
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
            patch.object(
                client._rpc, "submit_transaction", new_callable=AsyncMock, return_value={"tx_hash": "tx-1"}
            ) as submit,
        ):
            payouts = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

        assert [p["status"] for p in payouts] == ["submitted"]
        tx_data = submit.call_args[0][0]
        assert tx_data["to"] == session.default_wallet
        assert tx_data["to"] != "miner-1"

    @pytest.mark.asyncio
    async def test_miner_without_wallet_address_is_skipped_without_claim(self, client, payout_session):
        session = payout_session
        await seed_share(session)
        session.miner_wallets["miner-1"] = None

        with (
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
            patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock) as submit,
        ):
            payouts = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

        assert [p["status"] for p in payouts] == ["no_wallet_address"]
        assert submit.await_count == 0
        assert session.claimed == set(), "a miner with no wallet must not burn the epoch claim"


class TestClaimIsDurableBeforeSubmit:
    """#2863: the 'pending' claim must be committed before the chain submit —
    an uncommitted flush rolls back on crash and the miner+epoch pays twice."""

    @pytest.mark.asyncio
    async def test_claim_payout_commits_the_pending_row(self, client, payout_session):
        session = payout_session

        claim = await client._claim_payout(session=session, miner_id="miner-1", epoch_number=7, amount=500)

        assert claim is not None
        assert session.commits == 1, "the pending claim must be committed, not merely flushed"
        assert ("miner-1", client._chain_id, 7) in session.claimed

    @pytest.mark.asyncio
    async def test_pending_claim_committed_before_chain_submit(self, client, payout_session):
        session = payout_session
        await seed_share(session)
        baseline_commits = session.commits  # the verified-share write commits once
        commits_at_submit: list[int] = []

        async def spy_submit(*args: object, **kwargs: object) -> dict[str, str]:
            commits_at_submit.append(session.commits)
            return {"tx_hash": "tx-durable"}

        with (
            patch.object(client._rpc, "get_nonce", new_callable=AsyncMock, return_value=0),
            patch.object(client._rpc, "submit_transaction", new_callable=AsyncMock, side_effect=spy_submit),
        ):
            payouts = await client.distribute_rewards(block_height=PAYOUT_HEIGHT, session=session)

        assert [p["status"] for p in payouts] == ["submitted"]
        # Two durable commits precede the submit: the 'pending' claim
        # (#2863) and the deterministic tx_hash/recipient write (#3058
        # respin) — both must be durable before money moves.
        assert commits_at_submit == [baseline_commits + 2], (
            "the chain submit ran before the claim/hash commits — a crash here double-pays"
        )
