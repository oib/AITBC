"""AUDIT-IPFS-SUB-RENEWAL-LOSES-TIME-1 (#5038) — renewing before expiry must not
lose the remaining paid time — the v47 union respin.

The composed consensus truth (validator KICKBACK-2 + Director correction, both
on-row): at v47 the renewal arithmetic is the UNION — **time stacks AND quota
re-books**:

- expiry extends from ``max(old_expiry, current)`` by exactly the paid
  duration — renewing early never throws time away, dead time never
  resurrects, a renewal can never shorten;
- quota re-books to the new payment's declaration — unchanged by this rung,
  because #5189's replacement semantics already activated at v44 (live since
  69650). The pre-v47 era this row must preserve byte-identically is the
  *post-69650 present*: non-stacking expiry merge AND re-booked quota.

v44 was impossible in the safe direction (#5246): v45/v46 armed at 69650
cumulatively carry v44 live, so a v44-keyed change would rewrite validation
of already-sealed heights. The gate keys on v47.

Pin classes:
  defect  — post-v47 union arithmetic; fail pre-fix (no gate exists)
  control — pre-v47 era byte-identical (the post-69650 present at v46, the
            deep past at v43), first purchase unchanged, expired renewal
            starts fresh; pass before and after
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from aitbc.utils import DEFAULT_TX_FEE_UNITS
from aitbc_chain.base_models import Account, Block, IPFSSubscription
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc.utils import sign_transaction_data
from aitbc_chain.state.state_transition import StateTransition
from aitbc.crypto.crypto import derive_ethereum_address
from sqlmodel import Session, create_engine, select

CHAIN = "ipfs-renew-5038"
DEEP_PAST = 43
PRE_RUNG = 46
POST_RUNG = 47
T0 = datetime(2026, 1, 1, tzinfo=UTC)
ISLAND = "isl_50385038-5038-4a4a-8a8a-503850385038"

KEY_A = "0x" + "11" * 32
ADDR_A = derive_ethereum_address(KEY_A)
TREASURY = derive_ethereum_address("0x" + "77" * 32)


def _signed_subscription(nonce: int, duration: int, quota: int = 1024**3, tx_hash: str | None = None) -> dict[str, Any]:
    tx: dict[str, Any] = {
        "from": ADDR_A,
        "to": TREASURY,
        "amount": 1000,
        "fee": DEFAULT_TX_FEE_UNITS,
        "nonce": nonce,
        "payload": {"island_id": ISLAND, "duration_blocks": duration, "quota_bytes": quota},
        "type": "IPFS_SUBSCRIPTION",
        "chain_id": CHAIN,
        "tx_hash": tx_hash or "0x" + f"{nonce:02x}" * 32,
    }
    tx["signature"] = sign_transaction_data(tx, KEY_A)
    return tx


def _engine(tmp_path, name: str):
    engine = create_engine(f"sqlite:///{tmp_path / name}")
    chain_metadata.create_all(engine)
    return engine


def _seed(engine, blocks_up_to: int) -> None:
    """Sender account plus stored block rows 0..blocks_up_to — the in-order shape."""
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
                    block_metadata=json.dumps({"state_transition_version": PRE_RUNG}),
                )
            )
        session.commit()


def _apply(engine, tx: dict, block_height: int, version: int) -> tuple[bool, str]:
    st = StateTransition()
    with Session(engine) as session:
        data = dict(tx)
        data["value"] = data["amount"]
        ok, err = st.apply_transaction_guarded(
            session, CHAIN, data, data["tx_hash"], block_version=version, block_height=block_height
        )
        session.commit()
    return ok, err


def _row(engine) -> tuple[int, int] | None:
    with Session(engine) as session:
        row = session.exec(
            select(IPFSSubscription).where(
                IPFSSubscription.chain_id == CHAIN,
                IPFSSubscription.island_id == ISLAND,
                IPFSSubscription.member_address == ADDR_A,
            )
        ).first()
        return None if row is None else (int(row.expires_at_block), int(row.quota_bytes))


def _buy_then_renew(tmp_path, version: int, first_duration: int, renew_at_height: int, renew_duration: int, name: str):
    """Buy at height 1 (in-order: current = 0), then renew at ``renew_at_height``.

    The renewal applies at height renew_at_height, so current = renew_at_height - 1.
    Blocks up to renew_at_height - 1 are seeded so the shape stays in-order.
    """
    engine = _engine(tmp_path, name)
    _seed(engine, blocks_up_to=0)
    ok, err = _apply(engine, _signed_subscription(1, first_duration), 1, version)
    assert ok, f"first purchase must apply: {err}"
    # advance the stored chain to just before the renewal height
    with Session(engine) as session:
        for h in range(1, renew_at_height):
            session.add(
                Block(
                    chain_id=CHAIN,
                    height=h,
                    hash="0x" + f"{h:064x}",
                    parent_hash="0x00",
                    proposer="genesis",
                    timestamp=T0 + timedelta(seconds=60 * h),
                    tx_count=0,
                    block_metadata=json.dumps({"state_transition_version": PRE_RUNG}),
                )
            )
        session.commit()
    ok, err = _apply(engine, _signed_subscription(2, renew_duration, tx_hash="0x" + "ab" * 32), renew_at_height, version)
    assert ok, f"renewal must apply: {err}"
    return engine


class TestPostRungRenewalStacks:
    def test_audit_repro_time_stacks_post_rung(self, tmp_path):
        """The audit's exact repro: buy 1000 at height 1, buy 1000 more 100 blocks
        later. Pre-fix expiry 2000 -> 2100 (1100 blocks for 2 AIT); post-rung the
        remaining 900 stack: expiry 3000 (2000 blocks for 2 AIT)."""
        engine = _buy_then_renew(tmp_path, POST_RUNG, 1000, renew_at_height=101, renew_duration=1000, name="audit.db")
        row = _row(engine)
        assert row is not None
        # first purchase: current 0 + 1000 = 1000. Hmm — the audit numbers count
        # from 1000; the arithmetic is what matters: renewal at height 101 means
        # current = 100; pre-fix max(1000, 100+1000) = 1100; post-rung
        # max(1000, 100) + 1000 = 2000 — the full paid time.
        assert row[0] == 2000, f"paid time must stack: got expiry {row[0]}"
        engine.dispose()

    def test_delta_path_writes_the_same_post_rung_expiry(self, tmp_path):
        """Both writers carry the arithmetic: the delta-flush path must agree with
        the sequential handler exactly — they are the same consensus state."""
        from aitbc_chain.state.pure_state_transition import _upsert_ipfs_subscription
        from aitbc_chain.state.pure_state_transition_base import StateDelta

        engine = _engine(tmp_path, "delta.db")
        _seed(engine, blocks_up_to=0)
        # first purchase through the integration path
        ok, err = _apply(engine, _signed_subscription(1, 1000), 1, POST_RUNG)
        assert ok, err
        first = _row(engine)
        assert first == (1000, 1024**3)

        # renewal through the raw delta writer
        with Session(engine) as session:
            delta = StateDelta(
                sender=ADDR_A,
                recipient=TREASURY,
                sender_balance_change=-1000,
                recipient_balance_change=1000,
                sender_nonce_change=1,
                success=True,
                tx_type="IPFS_SUBSCRIPTION",
                tx_hash="0x" + "cd" * 32,
            )
            delta.ipfs_subscription = {"island_id": ISLAND, "duration_blocks": 1000, "quota_bytes": 0}
            _upsert_ipfs_subscription(session, delta, CHAIN, block_height=101, block_version=POST_RUNG)
            session.commit()
        row = _row(engine)
        assert row is not None
        assert row[0] == 2000, f"delta path must stack identically: got {row[0]}"
        engine.dispose()

    def test_renewal_never_shortens_even_with_a_tiny_duration(self, tmp_path):
        """Post-rung arithmetic always adds the paid duration, so a renewal
        strictly extends — stronger than the legacy max(), which approximated
        never-shortens but paid nothing for a small top-up (expiry unmoved)."""
        engine = _buy_then_renew(tmp_path, POST_RUNG, 1000, renew_at_height=101, renew_duration=10, name="tiny.db")
        row = _row(engine)
        assert row is not None
        assert row[0] == 1010, f"even a tiny renewal extends by exactly its duration: got {row[0]}"
        engine.dispose()


class TestPreRungLegacyPreserved:
    def test_pre_rung_v46_renewal_keeps_legacy_merge_arithmetic(self, tmp_path):
        """Control, the live era: at v46 — the post-69650 present — the renewal
        merge is the non-stacking legacy arithmetic, byte-identical. The pre-v47
        era this row preserves is not the deep past, it is what the chain
        computes today."""
        engine = _buy_then_renew(tmp_path, PRE_RUNG, 1000, renew_at_height=101, renew_duration=1000, name="legacy.db")
        row = _row(engine)
        assert row is not None
        # legacy: max(1000, 100 + 1000) = 1100 — the audited loss, preserved pre-rung
        assert row[0] == 1100, f"pre-rung (post-69650 era) arithmetic must stay byte-identical: got {row[0]}"
        engine.dispose()

    def test_deep_past_v43_renews_identically_on_the_time_side(self, tmp_path):
        """Control, the deep past: at v43 the time side of the merge is the same
        legacy arithmetic (the quota side differs — pooling — and #5189's suite
        owns that axis). Replay identity covers the whole pre-v47 span."""
        engine = _buy_then_renew(tmp_path, DEEP_PAST, 1000, renew_at_height=101, renew_duration=1000, name="deep.db")
        row = _row(engine)
        assert row is not None
        assert row[0] == 1100, f"deep-past arithmetic must stay byte-identical: got {row[0]}"
        engine.dispose()


class TestControlsUnaffected:
    def test_first_purchase_unchanged_post_rung(self, tmp_path):
        """Control: the create path carries no arithmetic change."""
        engine = _engine(tmp_path, "first.db")
        _seed(engine, blocks_up_to=0)
        ok, err = _apply(engine, _signed_subscription(1, 1000), 1, POST_RUNG)
        assert ok, err
        assert _row(engine) == (1000, 1024**3)
        engine.dispose()

    def test_expired_subscription_renews_from_now_not_from_the_dead_expiry(self, tmp_path):
        """Control/boundary: an expired subscription has no time left to stack —
        renewal starts fresh from the current height in both eras."""
        # buy 100 blocks at height 1 (expiry 100), renew at height 500 —
        # long expired. Post-rung: max(100, 499) + 1000 = 1499 == current + duration.
        engine = _buy_then_renew(tmp_path, POST_RUNG, 100, renew_at_height=500, renew_duration=1000, name="expired.db")
        row = _row(engine)
        assert row is not None
        assert row[0] == 1499, f"dead time must not resurrect: got {row[0]}"
        engine.dispose()

    def test_quota_rebooks_post_rung_union_pin(self, tmp_path):
        """Union pin — re-pinned per the composition reconciliation: this pin was
        ``test_quota_still_pools_post_rung`` and asserted pooling (2 GiB), written
        when #5038 assumed quota pooling survived. That encoded the pre-composition
        assumption; the union the sibling rows compose to is time-stacks AND
        quota-re-books, and #5189's re-booking has been live since 69650 (v44) —
        so post-v47 the renewal re-books to exactly the new declaration, in this
        rung and the one below alike."""
        engine = _buy_then_renew(tmp_path, POST_RUNG, 1000, renew_at_height=101, renew_duration=1000, name="quota.db")
        row = _row(engine)
        assert row is not None
        assert row[1] == 1024**3, f"quota must re-book to the new declaration, not pool: got {row[1]}"
        engine.dispose()

    def test_quota_rebooks_pre_rung_too_the_constant_axis(self, tmp_path):
        """Control: the quota axis does not change at the v47 boundary at all —
        #5189's re-booking is already the pre-rung truth. Pinning the constant
        explicitly because the union's two axes must be independently evident."""
        engine = _buy_then_renew(tmp_path, PRE_RUNG, 1000, renew_at_height=101, renew_duration=1000, name="quotapre.db")
        row = _row(engine)
        assert row is not None
        assert row[1] == 1024**3, f"pre-rung quota must re-book identically: got {row[1]}"
        engine.dispose()

    def test_union_composed_in_one_renewal(self, tmp_path):
        """The composed truth in a single renewal at v47: time stacks AND quota
        re-books — the two axes of the union visibly together."""
        engine = _buy_then_renew(tmp_path, POST_RUNG, 1000, renew_at_height=101, renew_duration=1000, name="union.db")
        row = _row(engine)
        assert row is not None
        assert row[0] == 2000, f"union time side must stack: got expiry {row[0]}"
        assert row[1] == 1024**3, f"union quota side must re-book: got quota {row[1]}"
        engine.dispose()
