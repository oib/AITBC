"""AUDIT-IPFS-SUB-EXPIRY-HEIGHT-SOURCE-1 (#5043) — subscription expiry must come
from the applied block's height, not from the newest stored block row.

``_handle_ipfs_subscription`` (sequential apply) and ``_upsert_ipfs_subscription``
(delta flush) both computed ``current_height = max(Block.height)`` at apply time.
In normal in-order apply the applying block's own row does not exist yet, so the
read deterministically yields ``applying_height - 1`` — that is the value stored
chain history is built on. But ``PoAProposer._reapply_parent_block`` runs with the
parent's row already stored: the same transaction then computes expiry one block
later. ``ipfs_subscription`` is inside the committed aux state root, so a node
repaired this way rejects the very next block and stays out of consensus until
resynced by hand.

The fix threads the applying block's height into both writers and computes
``(block_height - 1) + duration_blocks`` — byte-identical to today's normal
in-order apply (no version rung needed: stored history replays exactly), while
the repair path and any other non-in-order application become deterministic.

Pin classes:
  defect  — the audit's repro shapes fail against unfixed code
  control — legacy in-order values, renewal semantics, and the None fallback
            pass both before and after the fix
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from aitbc.utils import DEFAULT_TX_FEE_UNITS
from aitbc_chain.base_models import Account, Block, IPFSSubscription, Transaction
from aitbc_chain.consensus.poa import PoAProposer, ProposerConfig
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc.utils import sign_transaction_data
from aitbc_chain.state.state_root_utils import compute_state_root_full
from aitbc_chain.state.state_transition import StateTransition
from aitbc.crypto.crypto import derive_ethereum_address
from sqlmodel import Session, create_engine, select

CHAIN = "ipfs-expiry-5043"
VERSION = 14
T0 = datetime(2026, 1, 1, tzinfo=UTC)
DURATION = 100000
QUOTA = 10 * 1024**3
ISLAND = "isl_6f0b9f24-5043-4a4a-8a8a-504350435043"

KEY_A = "0x" + "11" * 32
ADDR_A = derive_ethereum_address(KEY_A)
TREASURY = derive_ethereum_address("0x" + "77" * 32)


def _signed_subscription(nonce: int = 1, tx_hash: str = "0x" + "5e" * 32) -> dict[str, Any]:
    tx: dict[str, Any] = {
        "from": ADDR_A,
        "to": TREASURY,
        "amount": 1000,
        "fee": DEFAULT_TX_FEE_UNITS,
        "nonce": nonce,
        "payload": {"island_id": ISLAND, "duration_blocks": DURATION, "quota_bytes": QUOTA},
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
    """Sender account plus stored block rows 0..blocks_up_to — the stored-tip
    shape the scenario needs."""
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
                    block_metadata=json.dumps({"state_transition_version": VERSION}),
                )
            )
        session.commit()


def _expiry(engine) -> int | None:
    with Session(engine) as session:
        row = session.exec(
            select(IPFSSubscription).where(
                IPFSSubscription.chain_id == CHAIN,
                IPFSSubscription.island_id == ISLAND,
                IPFSSubscription.member_address == ADDR_A,
            )
        ).first()
        return None if row is None else int(row.expires_at_block)


def _apply_subscription(engine, block_height: int) -> tuple[bool, str]:
    st = StateTransition()
    tx = _signed_subscription()
    with Session(engine) as session:
        data = dict(tx)
        data["value"] = data["amount"]
        ok, err = st.apply_transaction_guarded(
            session, CHAIN, data, data["tx_hash"], block_version=VERSION, block_height=block_height
        )
        session.commit()
    return ok, err


class TestNormalApplySemantics:
    def test_inorder_apply_expiry_is_height_minus_one_plus_duration(self, tmp_path):
        """Control: normal in-order apply at height N with stored tip N-1 yields
        (N-1) + duration — the value stored chain history is built on. Passes
        before and after the fix; the fix must not move it."""
        engine = _engine(tmp_path, "inorder.db")
        _seed(engine, blocks_up_to=0)  # stored tip 0; applying height 1
        ok, err = _apply_subscription(engine, 1)
        assert ok, f"fixture subscription must apply: {err}"
        assert _expiry(engine) == 0 + DURATION
        engine.dispose()

    def test_renewal_keeps_the_longer_expiry(self, tmp_path):
        """Control: a renewal never shortens an existing longer expiry."""
        engine = _engine(tmp_path, "renewal.db")
        _seed(engine, blocks_up_to=0)
        ok, err = _apply_subscription(engine, 1)
        assert ok, err
        first = _expiry(engine)
        assert first is not None
        # renew at a much later height with a short duration — the original
        # longer expiry must survive the max() merge either way
        with Session(engine) as session:
            for h in range(1, 60):
                session.add(
                    Block(
                        chain_id=CHAIN,
                        height=h,
                        hash="0x" + f"{h:064x}",
                        parent_hash="0x00",
                        proposer="genesis",
                        timestamp=T0 + timedelta(seconds=60 * h),
                        tx_count=0,
                        block_metadata=json.dumps({"state_transition_version": VERSION}),
                    )
                )
            session.commit()
        st = StateTransition()
        tx = _signed_subscription(nonce=2, tx_hash="0x" + "6f" * 32)
        tx["payload"] = {"island_id": ISLAND, "duration_blocks": 10, "quota_bytes": 1}
        tx["signature"] = sign_transaction_data(tx, KEY_A)
        with Session(engine) as session:
            data = dict(tx)
            data["value"] = data["amount"]
            ok, err = st.apply_transaction_guarded(
                session, CHAIN, data, data["tx_hash"], block_version=VERSION, block_height=60
            )
            session.commit()
        assert ok, err
        assert _expiry(engine) == first
        engine.dispose()


class TestRepairParity:
    """The audit's exact repro: normal apply vs the real ``_reapply_parent_block``."""

    def _proposer(self, engine) -> PoAProposer:
        config = ProposerConfig(
            chain_id=CHAIN,
            proposer_id=ADDR_A,
            interval_seconds=5,
            max_block_size_bytes=1_000_000,
            max_txs_per_block=100,
        )

        @contextmanager
        def factory():
            with Session(engine) as session:
                yield session
                session.commit()

        return PoAProposer(config=config, session_factory=factory)

    def test_repair_writes_the_same_expiry_as_normal_apply(self, tmp_path):
        """Defect pin: canonical apply of the parent at height 1 produces expiry E.
        A lagging proposer that already stores the parent row re-applies it through
        the real repair path — the row must come out identical. Unfixed code reads
        max(Block.height) = 1 during repair and writes E+1."""
        tx = _signed_subscription()

        # canonical: apply at height 1 with only genesis stored
        canon = _engine(tmp_path, "canonical.db")
        _seed(canon, blocks_up_to=0)
        ok, err = _apply_subscription(canon, 1)
        assert ok, f"canonical fixture must apply: {err}"
        canonical_expiry = _expiry(canon)
        assert canonical_expiry == 0 + DURATION
        canon.dispose()

        # repair scenario: the parent block row AND its tx rows are stored
        # (that is what makes it a repair), account state lags behind
        repair_db = _engine(tmp_path, "repair.db")
        _seed(repair_db, blocks_up_to=0)
        # correct account state root for the parent, computed the canonical way
        st = StateTransition()
        root_engine = _engine(tmp_path, "root.db")
        _seed(root_engine, blocks_up_to=0)
        with Session(root_engine) as session:
            data = dict(tx)
            data["value"] = data["amount"]
            ok, err = st.apply_transaction_guarded(
                session, CHAIN, data, data["tx_hash"], block_version=VERSION, block_height=1
            )
            assert ok, err
            session.flush()
            root = compute_state_root_full(session, CHAIN)
        root_engine.dispose()
        assert root is not None

        parent = Block(
            chain_id=CHAIN,
            height=1,
            hash="0x" + "42" * 32,
            parent_hash="0x" + "00" * 32,
            proposer=ADDR_A,
            timestamp=T0 + timedelta(seconds=60),
            tx_count=1,
            state_root=root,
            block_metadata=json.dumps({"state_transition_version": VERSION}),
            signature="",
        )
        with Session(repair_db) as session:
            session.add(parent)
            session.add(
                Transaction(
                    chain_id=CHAIN,
                    tx_hash=tx["tx_hash"],
                    block_height=1,
                    sender=tx["from"],
                    recipient=tx["to"],
                    payload=tx["payload"],
                    envelope=dict(tx),
                    type=tx["type"],
                    value=tx["amount"],
                    fee=tx["fee"],
                    nonce=tx["nonce"],
                    status="confirmed",
                )
            )
            session.commit()

        proposer = self._proposer(repair_db)
        with Session(repair_db) as session:
            parent_row = session.exec(select(Block).where(Block.chain_id == CHAIN, Block.height == 1)).first()
            assert parent_row is not None
            repaired = proposer._reapply_parent_block(session, parent_row)
            session.commit()
        assert repaired, "repair must succeed — the account state root is seeded correct"
        assert _expiry(repair_db) == canonical_expiry, (
            "repair must write the identical row normal apply wrote: "
            f"canonical {canonical_expiry}, repaired {_expiry(repair_db)}"
        )
        repair_db.dispose()


class TestHandlerDeterminism:
    """Direct handler/flush pins: the stored tip must not influence the write."""

    def test_sequential_handler_deterministic_under_ahead_tip(self, tmp_path):
        """Defect pin (real drive): apply at height 10 with stored tip 50 —
        expiry must be 9 + duration, not 50 + duration."""
        engine = _engine(tmp_path, "handler2.db")
        _seed(engine, blocks_up_to=50)
        ok, err = _apply_subscription(engine, 10)
        assert ok, err
        assert _expiry(engine) == 9 + DURATION, (
            f"expiry must derive from the applying height alone: got {_expiry(engine)}, want {9 + DURATION}"
        )
        engine.dispose()

    def test_flush_path_ignores_stored_tip(self, tmp_path):
        """Defect pin for the delta write path: ``apply_deltas_to_db`` with an
        explicit block_height must produce the same deterministic expiry even
        when the stored tip is ahead."""
        from aitbc_chain.state.pure_state_transition import apply_deltas_to_db
        from aitbc_chain.state.pure_state_transition_base import StateDelta

        engine = _engine(tmp_path, "flush.db")
        _seed(engine, blocks_up_to=50)
        delta = StateDelta(
            sender=ADDR_A,
            recipient=TREASURY,
            sender_balance_change=-(1000 + DEFAULT_TX_FEE_UNITS),
            recipient_balance_change=1000,
            sender_nonce_change=1,
            success=True,
            tx_type="IPFS_SUBSCRIPTION",
            tx_hash="0x" + "5e" * 32,
        )
        delta.ipfs_subscription = {"island_id": ISLAND, "duration_blocks": DURATION, "quota_bytes": QUOTA}
        with Session(engine) as session:
            apply_deltas_to_db(session, [delta], CHAIN, VERSION, block_height=10)
            session.commit()
        assert _expiry(engine) == 9 + DURATION, (
            f"flush path must derive expiry from the applying height: got {_expiry(engine)}"
        )
        engine.dispose()

    def test_flush_path_none_height_keeps_legacy_read(self, tmp_path):
        """Control: callers that genuinely do not know the height (simulation,
        tests) keep the legacy max-read fallback — in-order shapes unchanged."""
        from aitbc_chain.state.pure_state_transition import apply_deltas_to_db
        from aitbc_chain.state.pure_state_transition_base import StateDelta

        engine = _engine(tmp_path, "flushnone.db")
        _seed(engine, blocks_up_to=7)
        delta = StateDelta(
            sender=ADDR_A,
            recipient=TREASURY,
            sender_balance_change=-(1000 + DEFAULT_TX_FEE_UNITS),
            recipient_balance_change=1000,
            sender_nonce_change=1,
            success=True,
            tx_type="IPFS_SUBSCRIPTION",
            tx_hash="0x" + "5e" * 32,
        )
        delta.ipfs_subscription = {"island_id": ISLAND, "duration_blocks": DURATION, "quota_bytes": QUOTA}
        with Session(engine) as session:
            apply_deltas_to_db(session, [delta], CHAIN, VERSION)
            session.commit()
        assert _expiry(engine) == 7 + DURATION
        engine.dispose()
