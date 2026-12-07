"""#3946: chain-carried billed gross in ESCROW_RELEASE payloads.

The billed gross used to exist only in release-request scope: the route
recorded it row-side (``billed_legs``) after the seal gate, and any failure
in that window — an unsettled early return, a swallowed DB error, a crash —
left the sealed leg unprovable forever (#3942's deferred residue). The
release leg's signed payload now carries ``billed``; the settlement proofs
fall back to it when the row entry is missing, refuse on disagreement, and
ignore malformed values. Payload schema is free-form at admission/apply
(only ``job_id`` is read), so the extra key is inert on older nodes.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlmodel import Session, create_engine
from sqlalchemy.pool import StaticPool

from aitbc_chain.base_models import Transaction
from aitbc_chain.contracts.escrow import recompute_release_proofs, settlement_legs_from_chain
from aitbc_chain.metadata import chain_metadata

CHAIN = "test-chain"
JOB = "chain_proof_job"
BUYER = "0xe8b0db006F34bf5b5d2B22553C017431E8e86e4F"
PROVIDER = "0xD4d85501E6cD447972Db19370307F1E3B1510016"
AUTHORITY = "0x03DF9Ed3788E5BA3991e6788036f9D171f027716"

NOW = datetime(2026, 10, 5, 18, 0, 0, tzinfo=UTC)
OLD = NOW - timedelta(hours=2)

# Same arithmetic as the change-pass suite: lock 36000, billed gross 18000,
# net release 17550 = 18000·(1−250bps), withheld fee 450.
LOCK, RELEASE, BILLED = 36000, 17550, 18000


@pytest.fixture
def session():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    chain_metadata.create_all(engine)
    with Session(engine) as open_session:
        yield open_session


def _tx(session, tx_type, tx_hash, value, *, billed=None):
    payload = {"action": "escrow_release" if tx_type == "ESCROW_RELEASE" else "escrow_lock", "job_id": JOB}
    if billed is not None:
        payload["billed"] = billed
    tx = Transaction(
        chain_id=CHAIN,
        tx_hash=tx_hash,
        sender=AUTHORITY,
        recipient=PROVIDER,
        type=tx_type,
        value=value,
        status="confirmed",
        block_height=35405,
        created_at=OLD,
        payload=payload,
    )
    session.add(tx)
    session.commit()
    return tx


def _legs(session, billed=None):
    _tx(session, "ESCROW_LOCK", "0xlock", LOCK)
    _tx(session, "ESCROW_RELEASE", "0xrel", RELEASE, billed=billed)
    return settlement_legs_from_chain(session, JOB)


def _proof(legs, billed_legs, **kw):
    args = {"fee_bps": 250, "protected": False, "credit_units": None, "net_floor_units": None, "lock_units": LOCK}
    args.update(kw)
    return recompute_release_proofs(legs["release_legs"], billed_legs, **args)


class TestPayloadCarriedProof:
    def test_missing_row_entry_proves_from_payload(self, session):
        """The #3942 shape healed: the row write never landed (billed_legs
        NULL) but the payload-carried gross proves the leg."""
        legs = _legs(session, billed=BILLED)
        proof = _proof(legs, None)
        assert proof == (BILLED, BILLED - RELEASE)

    def test_missing_row_entry_without_payload_stays_unproven(self, session):
        """Pre-#3946 legs carry no payload gross — nothing changes for them."""
        legs = _legs(session)
        assert _proof(legs, None) is None

    def test_agreeing_row_and_payload_proves(self, session):
        legs = _legs(session, billed=BILLED)
        proof = _proof(legs, [{"tx_hash": "0xrel", "billed": BILLED}])
        assert proof == (BILLED, BILLED - RELEASE)

    def test_disagreeing_row_and_payload_refuses(self, session):
        """Row says one gross, chain says another — proof of nothing."""
        legs = _legs(session, billed=BILLED)
        assert _proof(legs, [{"tx_hash": "0xrel", "billed": BILLED + 1}]) is None

    def test_payload_billed_recompute_mismatch_refuses(self, session):
        """A payload gross that does not recompute to the sealed value is
        refused exactly like a tampered row entry."""
        legs = _legs(session, billed=12000)  # net would be 11700 ≠ 17550
        assert _proof(legs, None) is None

    def test_non_int_payload_billed_ignored(self, session):
        for _i, bad in enumerate(("18000", 18000.5, True, -5, 0)):
            for tx in session.query(Transaction).all():
                session.delete(tx)
            session.commit()
            legs = _legs(session, billed=bad)
            assert _proof(legs, None) is None, f"payload billed {bad!r} must not prove"

    def test_payload_billed_above_lock_refuses(self, session):
        legs = _legs(session, billed=LOCK + 1)
        assert _proof(legs, None) is None

    def test_accumulate_drops_malformed_payload_billed(self, session):
        """The leg aggregate itself never carries a non-positive/non-int
        payload gross downstream."""
        legs = _legs(session, billed=-3)
        assert "billed" not in legs["release_legs"][0]


class TestSubmitterPayload:
    @pytest.mark.asyncio
    async def test_submit_payment_tx_embeds_billed(self, monkeypatch):
        """The signed release payload carries the billed gross when the
        route threads it — and omits the key otherwise (retry hashing is
        unchanged for legacy callers)."""

        import aitbc_chain.rpc.escrow_routes as escrow_routes

        # The signing config is snapshotted into module-level constants at
        # import time, so env monkeypatching is too late once any other test
        # file has imported the facade (cross-file pollution). Patch the
        # snapshots directly — same effect as the reload pattern in
        # test_escrow_routes.py without module-identity churn.
        monkeypatch.setattr(
            escrow_routes, "_ESCROW_RELEASE_PRIVATE_KEY", "0x2222222222222222222222222222222222222222222222222222222222222222"
        )
        monkeypatch.setattr(escrow_routes, "_ESCROW_RELEASE_ADDRESS", None, raising=False)

        provider = "0x3333333333333333333333333333333333333333"
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"transaction_hash": "0xabc"}

        with (
            patch.object(escrow_routes, "_find_existing_release", new_callable=AsyncMock, return_value=None),
            patch.object(escrow_routes, "_find_pending_escrow_tx", new_callable=AsyncMock, return_value=None),
            patch.object(escrow_routes, "_resolve_chain_account", new_callable=MagicMock, return_value=provider),
            patch.object(escrow_routes, "_settlement_signing_nonce", new_callable=AsyncMock, return_value=5),
            patch.object(
                escrow_routes.SharedHttpClient, "post", new_callable=AsyncMock, return_value=mock_response
            ) as mock_post,
        ):
            tx_hash = await escrow_routes._submit_payment_tx(
                buyer=BUYER,
                provider=provider,
                amount=Decimal("1.0"),
                job_id="job-billed",
                contract_id="contract-billed",
                billed_units=18000,
            )
            assert tx_hash == "0xabc"
            assert mock_post.call_args.kwargs["json"]["payload"]["billed"] == 18000

            mock_post.reset_mock()
            tx_hash = await escrow_routes._submit_payment_tx(
                buyer=BUYER,
                provider=provider,
                amount=Decimal("1.0"),
                job_id="job-plain",
                contract_id="contract-plain",
            )
            assert tx_hash == "0xabc"
            assert "billed" not in mock_post.call_args.kwargs["json"]["payload"]
