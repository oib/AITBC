"""Settlement legs are read back from the chain, not guessed from the last txn.

Only the node that serves a release writes ``released_amount``/``refunded_amount``.
Every other node rebuilds the escrow row from the transactions it synced, and the
rebuild used to keep just the most recent ESCROW_RELEASE/ESCROW_REFUND. That is
enough for a full release, which settles one txn, and wrong for a metered one,
which settles two: the provider's payment and the buyer's unbilled change. The
later of the two decided the row's status, so the same escrow read back as
"released" or "refunded" depending on which order the two were mined in, and the
amounts fell back to reporting the whole lock as the settled leg.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session, create_engine

from aitbc_chain.base_models import Escrow, Transaction
from aitbc_chain.contracts.escrow import (
    backfill_settlement_legs,
    promote_settled_row_from_chain,
    settlement_legs_from_chain,
)
from aitbc_chain.metadata import chain_metadata

CHAIN = "test-chain"
JOB = "sw_job_metered"
BUYER = "0xe8b0db006F34bf5b5d2B22553C017431E8e86e4F"
PROVIDER = "0xD4d85501E6cD447972Db19370307F1E3B1510016"

LOCKED = 3_600_000  # 0.1 AIT
PAID = 834_678  # what the provider billed, net of the 2.5% platform fee
CHANGE = 2_743_920  # what went back to the buyer unbilled

T0 = datetime(2026, 9, 2, 21, 16, 5, tzinfo=UTC)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    chain_metadata.create_all(engine)
    with Session(engine) as open_session:
        yield open_session


def _tx(
    session,
    tx_type: str,
    action: str,
    value: int,
    tx_hash: str,
    at: datetime,
    status: str = "confirmed",
    block_height: int | None = 200,
) -> None:
    session.add(
        Transaction(
            chain_id=CHAIN,
            tx_hash=tx_hash,
            sender=BUYER,
            recipient=PROVIDER,
            type=tx_type,
            value=value,
            status=status,
            block_height=block_height,
            created_at=at,
            payload={"action": action, "job_id": JOB},
        )
    )
    session.commit()


def _lock(session) -> None:
    _tx(session, "ESCROW_LOCK", "escrow_lock", LOCKED, "0xlock", T0)


def _release(session, at: datetime | None = None) -> None:
    _tx(session, "ESCROW_RELEASE", "escrow_release", PAID, "0xrelease", at or T0 + timedelta(seconds=2))


def _refund(session, at: datetime | None = None) -> None:
    _tx(session, "ESCROW_REFUND", "escrow_refund", CHANGE, "0xrefund", at or T0 + timedelta(seconds=1))


def _replica_row(session, **overrides) -> Escrow:
    """An escrow row as a non-settling node rebuilds it: settled, but no amounts."""
    fields = {
        "job_id": JOB,
        "chain_id": CHAIN,
        "buyer": BUYER,
        "provider": PROVIDER,
        "amount": LOCKED,
        "status": "released",
        "created_at": T0,
        "released_at": T0 + timedelta(seconds=2),
        "lock_tx_hash": "0xlock",
    }
    fields.update(overrides)
    record = Escrow(**fields)
    session.add(record)
    session.commit()
    return record


class TestSettlementLegsFromChain:
    def test_locked_escrow_has_no_legs(self, session):
        _lock(session)
        assert settlement_legs_from_chain(session, JOB) is None

    def test_metered_release_reports_both_legs(self, session):
        _lock(session)
        _refund(session)
        _release(session)

        legs = settlement_legs_from_chain(session, JOB)

        assert legs["status"] == "released"
        assert legs["released_amount"] == PAID
        assert legs["refunded_amount"] == CHANGE
        assert legs["release_tx_hash"] == "0xrelease"
        assert legs["refund_tx_hash"] == "0xrefund"

    def test_change_mined_last_is_still_a_release(self, session):
        """The regression: mining order must not decide the escrow's outcome."""
        _lock(session)
        _release(session, at=T0 + timedelta(seconds=1))
        _refund(session, at=T0 + timedelta(seconds=2))

        legs = settlement_legs_from_chain(session, JOB)

        assert legs["status"] == "released"
        assert legs["released_amount"] == PAID
        assert legs["refunded_amount"] == CHANGE
        # A release's change is not a refund: refunded_at marks an escrow refunded
        # *instead of* released, which is what the duplicate-release guard tests.
        assert legs["refunded_at"] is None

    def test_full_release_has_no_change_leg(self, session):
        _lock(session)
        _release(session)

        legs = settlement_legs_from_chain(session, JOB)

        assert legs["status"] == "released"
        assert legs["released_amount"] == PAID
        assert legs["refunded_amount"] == 0
        assert legs["refund_tx_hash"] is None

    def test_refund_only_escrow_is_refunded(self, session):
        _lock(session)
        _refund(session)

        legs = settlement_legs_from_chain(session, JOB)

        assert legs["status"] == "refunded"
        assert legs["refunded_amount"] == CHANGE
        assert legs["released_amount"] == 0
        assert legs["released_at"] is None
        assert legs["refunded_at"] is not None

    def test_other_jobs_settlements_are_not_counted(self, session):
        _lock(session)
        _release(session)
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash="0xother",
                sender=BUYER,
                recipient=PROVIDER,
                type="ESCROW_RELEASE",
                status="confirmed",
                value=999,
                created_at=T0,
                payload={"action": "escrow_release", "job_id": "sw_job_someone_else"},
            )
        )
        session.commit()

        assert settlement_legs_from_chain(session, JOB)["released_amount"] == PAID

    def test_floor_sees_non_matched_action_legs(self, session):
        """C18 F-A: the height floor counts every release/refund-TYPE leg —
        like the pass's type-based floor — not only action-matched ones. A
        pre-fork leg with a missing payload action still pins the min."""
        _lock(session)
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash="0xnew",
                sender=BUYER,
                recipient=PROVIDER,
                type="ESCROW_RELEASE",
                status="confirmed",
                value=PAID,
                created_at=T0 + timedelta(seconds=2),
                block_height=36000,
                payload={"action": "escrow_release", "job_id": JOB},
            )
        )
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash="0xold",
                sender=BUYER,
                recipient=PROVIDER,
                type="ESCROW_RELEASE",
                status="confirmed",
                value=1,
                created_at=T0 - timedelta(days=30),
                block_height=100,
                payload={"job_id": JOB},  # right type, missing action
            )
        )
        session.commit()

        legs = settlement_legs_from_chain(session, JOB)

        assert legs is not None
        assert legs["min_settlement_height"] == 100
        assert legs["null_settlement_height"] is False

    def test_floor_fails_closed_on_null_height_leg(self, session):
        """A settlement leg whose block_height is NULL cannot be proven
        post-floor — the poison flag trips even though a matched post-floor
        leg exists."""
        _lock(session)
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash="0xnew",
                sender=BUYER,
                recipient=PROVIDER,
                type="ESCROW_RELEASE",
                status="confirmed",
                value=PAID,
                created_at=T0 + timedelta(seconds=2),
                block_height=36000,
                payload={"action": "escrow_release", "job_id": JOB},
            )
        )
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash="0xnoh",
                sender=BUYER,
                recipient=PROVIDER,
                type="ESCROW_REFUND",
                status="confirmed",
                value=1,
                created_at=T0 - timedelta(days=30),
                block_height=None,
                payload={"job_id": JOB},
            )
        )
        session.commit()

        legs = settlement_legs_from_chain(session, JOB)

        assert legs is not None
        assert legs["null_settlement_height"] is True
        assert legs["min_settlement_height"] == 36000

    def test_failed_release_leg_is_not_a_settlement(self, session):
        """#3156: a failed leg carries a block_height (it sealed and the apply
        reverted) but moved no value — it must not derive settlement state."""
        _lock(session)
        _tx(
            session,
            "ESCROW_RELEASE",
            "escrow_release",
            PAID,
            "0xfailed",
            T0 + timedelta(seconds=2),
            status="failed",
            block_height=201,
        )

        assert settlement_legs_from_chain(session, JOB) is None

    def test_rejected_release_leg_is_not_a_settlement(self, session):
        """#3156: a rejected row is a durable dead letter — same exclusion."""
        _lock(session)
        _tx(
            session,
            "ESCROW_RELEASE",
            "escrow_release",
            PAID,
            "0xrejected",
            T0 + timedelta(seconds=2),
            status="rejected",
            block_height=None,
        )

        assert settlement_legs_from_chain(session, JOB) is None


class TestBackfillSettlementLegs:
    def test_replica_row_learns_what_the_settlement_moved(self, session):
        _lock(session)
        _refund(session)
        _release(session)
        record = _replica_row(session)

        assert backfill_settlement_legs(session, record) is True
        assert record.released_amount == PAID
        assert record.refunded_amount == CHANGE
        assert record.release_tx_hash == "0xrelease"
        assert record.refund_tx_hash == "0xrefund"

    def test_backfill_is_idempotent(self, session):
        _lock(session)
        _release(session)
        record = _replica_row(session)

        assert backfill_settlement_legs(session, record) is True
        assert backfill_settlement_legs(session, record) is False

    def test_row_that_already_knows_its_amounts_is_left_alone(self, session):
        _lock(session)
        _release(session)
        record = _replica_row(session, released_amount=PAID, refunded_amount=CHANGE)

        assert backfill_settlement_legs(session, record) is False
        assert record.released_amount == PAID

    def test_locked_row_is_left_alone(self, session):
        _lock(session)
        record = _replica_row(session, status="locked", released_at=None)

        assert backfill_settlement_legs(session, record) is False
        assert record.released_amount is None

    def test_release_misrecorded_as_refund_is_repaired(self, session):
        """A row rebuilt from the change leg alone would 409 every later release."""
        _lock(session)
        _release(session)
        _refund(session, at=T0 + timedelta(seconds=3))
        record = _replica_row(
            session,
            status="refunded",
            released_at=None,
            refunded_at=T0 + timedelta(seconds=3),
        )

        assert backfill_settlement_legs(session, record) is True
        assert record.status == "released"
        assert record.released_at is not None
        assert record.refunded_at is None
        assert record.released_amount == PAID
        assert record.refunded_amount == CHANGE

    def test_repair_moves_the_state_column_with_the_legs(self, session):
        _lock(session)
        _release(session)
        _refund(session, at=T0 + timedelta(seconds=3))
        record = _replica_row(
            session,
            status="refunded",
            state="refunded",
            released_at=None,
            refunded_at=T0 + timedelta(seconds=3),
        )

        assert backfill_settlement_legs(session, record) is True
        assert record.state == "released"

    def test_settlement_missing_from_this_nodes_chain_is_not_invented(self, session):
        _lock(session)
        record = _replica_row(session)

        assert backfill_settlement_legs(session, record) is False
        assert record.released_amount is None


class TestPromoteSettledRowFromChain:
    """#2287: a follower row built before settlement sealed must not read stale.

    Only the node that serves the release/refund writes the settlement
    columns; every other host keeps ``locked``/``funded`` even though the
    settlement txns are on the shared chain. The promote heal derives the
    terminal state from those canonical txns, same as the row reconstruction.
    """

    def _stale_row(self, session, **overrides):
        fields = {
            "job_id": JOB,
            "chain_id": CHAIN,
            "buyer": BUYER,
            "provider": PROVIDER,
            "amount": LOCKED,
            "status": "locked",
            "created_at": T0,
            "released_at": None,
            "refunded_at": None,
            "lock_tx_hash": "0xlock",
        }
        fields.update(overrides)
        record = Escrow(**fields)
        session.add(record)
        session.commit()
        return record

    def test_locked_row_promotes_to_release(self, session):
        _lock(session)
        _refund(session)  # change leg
        _release(session)
        record = self._stale_row(session)

        assert promote_settled_row_from_chain(session, record) is True
        session.refresh(record)
        assert record.status == "released"
        assert record.released_at == (T0 + timedelta(seconds=2)).replace(tzinfo=None)
        assert record.released_amount == PAID
        assert record.refunded_amount == CHANGE
        assert record.release_tx_hash == "0xrelease"
        assert record.refund_tx_hash == "0xrefund"

    def test_locked_row_promotes_to_refund(self, session):
        _lock(session)
        _refund(session)
        record = self._stale_row(session)

        assert promote_settled_row_from_chain(session, record) is True
        session.refresh(record)
        assert record.status == "refunded"
        assert record.refunded_at == (T0 + timedelta(seconds=1)).replace(tzinfo=None)
        assert record.refunded_amount == CHANGE

    def test_genuinely_locked_row_is_untouched(self, session):
        _lock(session)
        record = self._stale_row(session)

        assert promote_settled_row_from_chain(session, record) is False
        session.refresh(record)
        assert record.status == "locked"
        assert record.released_at is None

    def test_failed_release_leg_does_not_promote(self, session):
        """#3156: promote derives terminal state from confirmed legs only —
        a failed release moved no value, so the row stays locked."""
        _lock(session)
        _tx(
            session,
            "ESCROW_RELEASE",
            "escrow_release",
            PAID,
            "0xfailed",
            T0 + timedelta(seconds=2),
            status="failed",
        )
        record = self._stale_row(session)

        assert promote_settled_row_from_chain(session, record) is False
        session.refresh(record)
        assert record.status == "locked"
        assert record.released_at is None

    def test_terminal_row_is_left_to_backfill(self, session):
        _lock(session)
        _release(session)
        record = _replica_row(session)  # already has released_at set

        assert promote_settled_row_from_chain(session, record) is False
