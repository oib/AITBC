"""AUDIT-IPFS-SUB-STORAGE-NOT-ENFORCED-1 (#5189), chain half — renewal must not
accumulate quota blindly.

``_handle_ipfs_subscription`` (sequential apply) and ``_upsert_ipfs_subscription``
(delta flush) both merge a renewal with ``existing.quota_bytes += quota_bytes`` —
the new booking is *added* to whatever the record already holds and never
replaces it. Book 1 PiB for 50 blocks, renew with 1 byte for 5,256,000 blocks:
the record keeps ~1 PiB until the new far-future end — the auditor's exact
matrix row. The same holds when renewing long after expiry: a dead
subscription's quota resurrects into the fresh booking.

A subscription is capacity X for duration T, paid per booking; the single-row
accumulator cannot represent overlapping piecewise bookings, so at the rung
the renewal *replaces* the quota — the record reflects what the member last
paid for — while the expiry merge (the longer end survives) is unchanged.
Below the rung the additive legacy arithmetic must replay byte-identically:
subscription rows are inside the committed aux state root, so the gate is
the block version, threaded into both write paths.

Pin classes:
  defect  — the audit's renewal rows fail against unfixed code
  control — first-booking quota, expiry-merge and legacy replay pass both ways
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from aitbc.utils import DEFAULT_TX_FEE_UNITS
from aitbc_chain.base_models import Account, Block, IPFSSubscription, Transaction  # noqa: F401
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc.utils import sign_transaction_data
from aitbc_chain.state.state_transition import StateTransition
from aitbc.crypto.crypto import derive_ethereum_address
from sqlmodel import Session, create_engine, select

CHAIN = "ipfs-quota-5189"
VERSION_LEGACY = 2
VERSION_RUNG = 44
VERSION_UNION = 47
T0 = datetime(2026, 1, 1, tzinfo=UTC)
ONE_PIB = 2**50
ISLAND = "isl_5189aaaa-5189-4a4a-8a8a-518951895189"

KEY_A = "0x" + "11" * 32
ADDR_A = derive_ethereum_address(KEY_A)
TREASURY = derive_ethereum_address("0x" + "77" * 32)


def _signed_subscription(
    nonce: int,
    tx_hash: str,
    *,
    duration: int,
    quota: int,
) -> dict[str, Any]:
    tx: dict[str, Any] = {
        "from": ADDR_A,
        "to": TREASURY,
        "amount": 1000,
        "fee": DEFAULT_TX_FEE_UNITS,
        "nonce": nonce,
        "payload": {"island_id": ISLAND, "duration_blocks": duration, "quota_bytes": quota},
        "type": "IPFS_SUBSCRIPTION",
        "chain_id": CHAIN,
        "tx_hash": tx_hash,
    }
    tx["signature"] = sign_transaction_data(tx, KEY_A)
    return tx


def _engine(tmp_path, name: str):
    engine = create_engine(f"sqlite:///{tmp_path / name}")
    chain_metadata.create_all(engine)
    return engine


def _seed(engine, *, blocks_up_to: int = 0) -> None:
    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=ADDR_A, balance=10**12, nonce=1))
        for h in range(blocks_up_to + 1):
            session.add(
                Block(
                    chain_id=CHAIN,
                    height=h,
                    hash="0x" + f"{h:064x}",
                    parent_hash="0x00",
                    proposer="genesis",
                    timestamp=T0 + timedelta(seconds=60 * h),
                    tx_count=0,
                    block_metadata=json.dumps({"state_transition_version": VERSION_RUNG}),
                )
            )
        session.commit()


def _row(engine) -> IPFSSubscription | None:
    with Session(engine) as session:
        return session.exec(
            select(IPFSSubscription).where(
                IPFSSubscription.chain_id == CHAIN,
                IPFSSubscription.island_id == ISLAND,
                IPFSSubscription.member_address == ADDR_A,
            )
        ).first()


def _apply(engine, tx: dict[str, Any], *, block_height: int, block_version: int) -> None:
    st = StateTransition()
    with Session(engine) as session:
        data = dict(tx)
        data["value"] = data["amount"]
        ok, err = st.apply_transaction_guarded(
            session, CHAIN, data, data["tx_hash"], block_version=block_version, block_height=block_height
        )
        session.commit()
    assert ok, f"fixture subscription must apply: {err}"


def _grow_blocks(engine, upto: int) -> None:
    with Session(engine) as session:
        existing = {b.height for b in session.exec(select(Block).where(Block.chain_id == CHAIN)).all()}
        for h in range(upto + 1):
            if h in existing:
                continue
            session.add(
                Block(
                    chain_id=CHAIN,
                    height=h,
                    hash="0x" + f"{h:064x}",
                    parent_hash="0x00",
                    proposer="genesis",
                    timestamp=T0 + timedelta(seconds=60 * h),
                    tx_count=0,
                    block_metadata=json.dumps({"state_transition_version": VERSION_RUNG}),
                )
            )
        session.commit()


def _auditor_matrix_row(engine, *, block_version: int, renew_height: int) -> IPFSSubscription:
    """The audit's bold row: 1 PiB for 50 blocks, renewed with 1 byte for
    5,256,000 blocks. Returns the resulting record."""
    _apply(
        engine,
        _signed_subscription(1, "0x" + "51" * 32, duration=50, quota=ONE_PIB),
        block_height=1,
        block_version=block_version,
    )
    _grow_blocks(engine, renew_height)
    _apply(
        engine,
        _signed_subscription(2, "0x" + "52" * 32, duration=5_256_000, quota=1),
        block_height=renew_height,
        block_version=block_version,
    )
    row = _row(engine)
    assert row is not None
    return row


class TestRenewalQuotaReplace:
    def test_p1_early_renewal_replaces_quota_at_rung(self, tmp_path):
        """Defect pin — the audit's exact matrix row, renewed while the first
        booking still runs: the record must show the new booking's 1 byte, not
        the accumulated ~1 PiB."""
        engine = _engine(tmp_path, "p1.db")
        _seed(engine, blocks_up_to=0)
        row = _auditor_matrix_row(engine, block_version=VERSION_RUNG, renew_height=10)
        assert int(row.quota_bytes) == 1
        engine.dispose()

    def test_p2_post_expiry_renewal_replaces_quota_at_rung(self, tmp_path):
        """Defect pin — renewed long after expiry: the dead booking's quota must
        not resurrect into the fresh one."""
        engine = _engine(tmp_path, "p2.db")
        _seed(engine, blocks_up_to=0)
        row = _auditor_matrix_row(engine, block_version=VERSION_RUNG, renew_height=2000)
        assert int(row.quota_bytes) == 1
        engine.dispose()

    def test_p3_first_booking_quota_is_the_declared_quota(self, tmp_path):
        """Control: a first subscription stores exactly the declared quota —
        passes before and after the fix."""
        engine = _engine(tmp_path, "p3.db")
        _seed(engine, blocks_up_to=0)
        _apply(
            engine,
            _signed_subscription(1, "0x" + "53" * 32, duration=50, quota=ONE_PIB),
            block_height=1,
            block_version=VERSION_RUNG,
        )
        row = _row(engine)
        assert row is not None
        assert int(row.quota_bytes) == ONE_PIB
        engine.dispose()

    def test_p4_renewal_never_shortens_the_longer_expiry(self, tmp_path):
        """Time-axis control, re-pinned era-aware per the #5038/#5189 composition
        reconciliation (validator KICKBACK-2 + Director correction on #5038): this
        pin previously asserted the legacy merge arithmetic unconditionally,
        which encoded the pre-composition assumption that the expiry merge is
        never touched. The union the rows compose to — time stacks AND quota
        re-books, gated at v47 — deliberately abolishes the bare merge post-v47
        in favor of stacking, so the never-shortens truth is now era-split:

        - pre-v47 (the post-69650 live era at v44): the legacy merge — a short
          renewal during a long unexpired booking leaves the end unmoved;
        - post-v47: the renewal stacks — even a tiny top-up extends the end by
          exactly its paid duration. Never-shortens holds in both eras; what
          changes is whether the paid time accrues.

        Both eras are pinned here because this suite owns the quota axis whose
        composition with the time axis is exactly what the union defines."""
        # --- pre-v47 era: legacy merge, end unmoved ---
        engine = _engine(tmp_path, "p4pre.db")
        _seed(engine, blocks_up_to=0)
        _apply(
            engine,
            _signed_subscription(1, "0x" + "54" * 32, duration=100000, quota=ONE_PIB),
            block_height=1,
            block_version=VERSION_RUNG,
        )
        first = int(_row(engine).expires_at_block)  # type: ignore[union-attr]
        _grow_blocks(engine, 60)
        _apply(
            engine,
            _signed_subscription(2, "0x" + "55" * 32, duration=10, quota=1),
            block_height=60,
            block_version=VERSION_RUNG,
        )
        row = _row(engine)
        assert row is not None
        assert int(row.expires_at_block) == first, (
            f"pre-v47 the legacy merge must hold byte-identically: got {int(row.expires_at_block)}, want {first}"
        )
        engine.dispose()

        # --- post-v47 era: the union stacks — the tiny renewal extends exactly ---
        engine = _engine(tmp_path, "p4post.db")
        _seed(engine, blocks_up_to=0)
        _apply(
            engine,
            _signed_subscription(1, "0x" + "54" * 32, duration=100000, quota=ONE_PIB),
            block_height=1,
            block_version=VERSION_UNION,
        )
        first = int(_row(engine).expires_at_block)  # type: ignore[union-attr]
        _grow_blocks(engine, 60)
        _apply(
            engine,
            _signed_subscription(2, "0x" + "55" * 32, duration=10, quota=1),
            block_height=60,
            block_version=VERSION_UNION,
        )
        row = _row(engine)
        assert row is not None
        # renewal applies at height 60 → current = 59; union:
        # max(100000, 59) + 10 = 100010 — the end extends by exactly the paid time
        assert int(row.expires_at_block) == first + 10, (
            f"post-v47 the renewal must stack exactly its paid duration: got {int(row.expires_at_block)}, want {first + 10}"
        )
        engine.dispose()

    def test_p5_below_rung_renewal_replays_legacy_additive_quota(self, tmp_path):
        """Consensus control: below the rung the additive arithmetic replays
        byte-identically — stored chain history is built on it."""
        engine = _engine(tmp_path, "p5.db")
        _seed(engine, blocks_up_to=0)
        row = _auditor_matrix_row(engine, block_version=VERSION_LEGACY, renew_height=10)
        assert int(row.quota_bytes) == ONE_PIB + 1
        engine.dispose()

    def test_p6_below_rung_post_expiry_renewal_also_replays_legacy(self, tmp_path):
        """Consensus control: the post-expiry resurrection is the legacy behavior
        below the rung — replay identity covers it too."""
        engine = _engine(tmp_path, "p6.db")
        _seed(engine, blocks_up_to=0)
        row = _auditor_matrix_row(engine, block_version=VERSION_LEGACY, renew_height=2000)
        assert int(row.quota_bytes) == ONE_PIB + 1
        engine.dispose()


class TestDeltaFlushParity:
    """``_upsert_ipfs_subscription`` is the parallel-proposal write path — it
    shares the committed aux state root with the sequential handler, so the
    two must never diverge. These pins drive the flush path directly."""

    def _flush(self, engine, *, duration: int, quota: int, tx_hash: str, block_height: int, block_version: int) -> None:
        import inspect

        from aitbc_chain.state.pure_state_transition import _upsert_ipfs_subscription
        from aitbc_chain.state.pure_state_transition_base import StateDelta

        # Signature tolerance so the pre-fix matrix is semantic, not arity
        # noise: unfixed code has no ``block_version`` parameter — the pins
        # then exercise the legacy arithmetic itself rather than erroring
        # at the call.
        params = inspect.signature(_upsert_ipfs_subscription).parameters
        version_args = (block_version,) if "block_version" in params else ()
        delta = StateDelta(
            sender=ADDR_A,
            recipient=TREASURY,
            sender_balance_change=-361000,
            recipient_balance_change=1000,
            sender_nonce_change=1,
            success=True,
            tx_type="IPFS_SUBSCRIPTION",
            tx_hash=tx_hash,
            ipfs_subscription={"island_id": ISLAND, "duration_blocks": duration, "quota_bytes": quota},
        )
        with Session(engine) as session:
            _upsert_ipfs_subscription(session, delta, CHAIN, block_height, *version_args)
            session.commit()

    def test_p7_delta_flush_renews_with_replacement_at_rung(self, tmp_path):
        """Defect pin: the audit's matrix row through the flush path — the
        renewal must re-book 1 byte, not accumulate the PiB."""
        engine = _engine(tmp_path, "p7.db")
        _seed(engine, blocks_up_to=0)
        self._flush(engine, duration=50, quota=ONE_PIB, tx_hash="0x" + "61" * 32, block_height=1, block_version=VERSION_RUNG)
        _grow_blocks(engine, 10)
        self._flush(engine, duration=5_256_000, quota=1, tx_hash="0x" + "62" * 32, block_height=10, block_version=VERSION_RUNG)
        row = _row(engine)
        assert row is not None
        assert int(row.quota_bytes) == 1
        engine.dispose()

    def test_p8_delta_flush_below_rung_replays_legacy_additive(self, tmp_path):
        """Consensus control: below the rung the flush path replays the additive
        legacy arithmetic byte-identically."""
        engine = _engine(tmp_path, "p8.db")
        _seed(engine, blocks_up_to=0)
        self._flush(engine, duration=50, quota=ONE_PIB, tx_hash="0x" + "63" * 32, block_height=1, block_version=VERSION_LEGACY)
        _grow_blocks(engine, 10)
        self._flush(
            engine, duration=5_256_000, quota=1, tx_hash="0x" + "64" * 32, block_height=10, block_version=VERSION_LEGACY
        )
        row = _row(engine)
        assert row is not None
        assert int(row.quota_bytes) == ONE_PIB + 1
        engine.dispose()


class TestValidationCoherence:
    """The v37 consensus validation projects renewal cost additively
    (``existing + payload`` against the total cap). At v44 the projection
    must follow replacement instead — otherwise legitimate renewals are
    refused exactly when the member renews a large booking."""

    def _seed_row(self, engine, quota: int, expires: int) -> None:
        with Session(engine) as session:
            session.add(
                IPFSSubscription(
                    chain_id=CHAIN,
                    island_id=ISLAND,
                    member_address=ADDR_A,
                    expires_at_block=expires,
                    quota_bytes=quota,
                    used_bytes=0,
                    created_tx_hash="0x" + "70" * 32,
                    updated_tx_hash="0x" + "70" * 32,
                    created_at=T0,
                    updated_at=T0,
                )
            )
            session.commit()

    def test_p9_large_row_renewal_validates_at_rung(self, tmp_path):
        """Implementation-coherence pin: an existing row carrying near-cap
        legacy-accumulated quota renews with 1 PiB at v44. Replacement makes
        the outcome exactly 1 PiB — validation must not refuse it on the
        additive projection."""
        engine = _engine(tmp_path, "p9.db")
        _seed(engine, blocks_up_to=10)
        self._seed_row(engine, 2**62 - 10, expires=10**9)
        tx = _signed_subscription(1, "0x" + "71" * 32, duration=100, quota=2**50)
        st = StateTransition()
        with Session(engine) as session:
            data = dict(tx)
            data["value"] = data["amount"]
            ok, err = st.apply_transaction_guarded(
                session, CHAIN, data, data["tx_hash"], block_version=VERSION_RUNG, block_height=11
            )
            session.commit()
        assert ok, f"v44 renewal over a large legacy row must validate: {err}"
        row = _row(engine)
        assert row is not None and int(row.quota_bytes) == 2**50
        engine.dispose()

    def test_p10_below_rung_additive_projection_still_refuses(self, tmp_path):
        """Consensus control: below the rung the additive projection is the
        consensus truth — the same renewal must refuse on the total cap."""
        engine = _engine(tmp_path, "p10.db")
        _seed(engine, blocks_up_to=10)
        self._seed_row(engine, 2**62 - 10, expires=10**9)
        tx = _signed_subscription(1, "0x" + "72" * 32, duration=100, quota=2**50)
        st = StateTransition()
        with Session(engine) as session:
            data = dict(tx)
            data["value"] = data["amount"]
            ok, err = st.apply_transaction_guarded(session, CHAIN, data, data["tx_hash"], block_version=43, block_height=11)
            session.commit()
        assert not ok, "below-rung additive projection must refuse the over-cap accumulation"
        assert "exceed" in err
        engine.dispose()
