"""AUDIT-IPFS-SUB-SMALL-THEN-BIG-1 (#5250) — a long small booking followed by a
short big one must not grant the big storage for the whole cheap window.

The rule (operator decision on-row, 24 Dec, comments 158207/158208/158216): when
a renewal books MORE storage, the remaining time shrinks to what the money
already paid buys at the bigger size — measured in the price step, whole GiB
rounded up, at least 1 — and the newly paid duration is added after that::

    current   = block height - 1
    remaining = max(0, old end - current)
    if new storage > old storage:           (in whole-GiB price steps)
        remaining = remaining * old GiB // new GiB
    new end   = current + remaining + new duration

Same-size renewals stack exactly as v47 (the equality boundary — strictly
greater is the only trigger); renewing with LESS storage stays as v47 has it
(the time stays, the storage re-books smaller — the member loses, nobody
gains). The rule is its own version after v47/v48 — v50, because v49 belongs
to the queued #5249 — and blocks below it must give the same result as today.

Pin classes:
  defect  — post-v50 shortening arithmetic; fail pre-fix (no v50 clause exists)
  control — equality/less-than/expired/first-purchase axes and pre-rung replay
            byte-identical; pass before and after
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

CHAIN = "ipfs-shorten-5250"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
ISLAND = "isl_52505250-5250-4a4a-8a8a-525052505250"

KEY_A = "0x" + "11" * 32
ADDR_A = derive_ethereum_address(KEY_A)
TREASURY = derive_ethereum_address("0x" + "77" * 32)

GIB = 1 << 30
PIB = 1 << 50
V47 = 47
V48 = 48
V49 = 49
V50 = 50


def _signed_subscription(nonce: int, duration: int, quota: int, tx_hash: str | None = None) -> dict[str, Any]:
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
    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=ADDR_A, balance=10**15, nonce=1))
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
                    block_metadata=json.dumps({"state_transition_version": V47}),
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


def _buy_then_renew(
    tmp_path,
    version: int,
    first_duration: int,
    first_quota: int,
    renew_duration: int,
    renew_quota: int,
    name: str,
    buy_height: int = 11,
    renew_height: int = 12,
    buy_version: int | None = None,
):
    """Buy at ``buy_height`` then renew at ``renew_height`` — the operator's
    table uses blocks 11/12 verbatim, so those are the defaults. The chain is
    seeded in-order up to each applying height."""
    engine = _engine(tmp_path, name)
    _seed(engine, blocks_up_to=buy_height - 1)
    ok, err = _apply(engine, _signed_subscription(1, first_duration, first_quota), buy_height, buy_version or version)
    assert ok, f"first purchase must apply: {err}"
    with Session(engine) as session:
        for h in range(buy_height, renew_height):
            session.add(
                Block(
                    chain_id=CHAIN,
                    height=h,
                    hash="0x" + f"{h:064x}",
                    parent_hash="0x00",
                    proposer="genesis",
                    timestamp=T0 + timedelta(seconds=60 * h),
                    tx_count=0,
                    block_metadata=json.dumps({"state_transition_version": V47}),
                )
            )
        session.commit()
    ok, err = _apply(
        engine, _signed_subscription(2, renew_duration, renew_quota, tx_hash="0x" + "ab" * 32), renew_height, version
    )
    assert ok, f"renewal must apply: {err}"
    return engine


class TestShorteningDefectPins:
    def test_p1_audit_table_row1_byte_then_pib(self, tmp_path):
        """The audit's exact first row: 1 byte for 5,256,000 blocks in block 11,
        then 1 PiB for 1 block in block 12. Operator-computed end: **17**.
        remaining = 5,256,010 - 11 = 5,255,999; steps 1 GiB -> 1,048,576 GiB;
        5,255,999 // 1,048,576 = 5; end = 11 + 5 + 1 = 17."""
        engine = _buy_then_renew(tmp_path, V50, 5_256_000, 1, 1, PIB, name="p1.db")
        row = _row(engine)
        assert row is not None
        assert row[1] == PIB, f"quota re-books to the new declaration: got {row[1]}"
        assert row[0] == 17, f"the cheap time must shrink to what it buys at the big size: got end {row[0]}, want 17"
        engine.dispose()

    def test_p2_audit_table_row2_gib_then_100gib(self, tmp_path):
        """The audit's exact second row: 1 GiB x 10,000 in block 11, then
        100 GiB x 100 in block 12. Operator-computed end: **210**.
        end1 = 10 + 10,000 = 10,010; remaining = 10,010 - 11 = 9,999;
        9,999 * 1 // 100 = 99; end = 11 + 99 + 100 = 210."""
        engine = _buy_then_renew(tmp_path, V50, 10_000, GIB, 100, 100 * GIB, name="p2.db")
        row = _row(engine)
        assert row is not None
        assert row[1] == 100 * GIB
        assert row[0] == 210, f"operator table row 2: got end {row[0]}, want 210"
        engine.dispose()

    def test_p3_rounding_floor_division_nonmultiple_quotas(self, tmp_path):
        """Rounding: 1 GiB -> 1.5 GiB is a 1->2 step ratio at the price step, so
        the remaining time halves with floor division. 1 GiB x 10,000 at block
        11; renew 1.5 GiB x 100 at block 12: remaining 9,999 -> 9,999//2 = 4,999;
        end = 11 + 4,999 + 100 = 5,110."""
        engine = _buy_then_renew(tmp_path, V50, 10_000, GIB, 100, GIB + (GIB // 2), name="p3.db")
        row = _row(engine)
        assert row is not None
        assert row[0] == 5_110, f"floor-division halving at the price step: got {row[0]}, want 5110"
        engine.dispose()

    def test_p4_delta_path_writes_the_identical_row(self, tmp_path):
        """Both writers carry the arithmetic — the delta-flush path must agree
        with the sequential handler exactly, they are the same consensus state."""
        from aitbc_chain.state.pure_state_transition import _upsert_ipfs_subscription
        from aitbc_chain.state.pure_state_transition_base import StateDelta

        engine = _engine(tmp_path, "p4.db")
        _seed(engine, blocks_up_to=10)
        ok, err = _apply(engine, _signed_subscription(1, 10_000, GIB), 11, V50)
        assert ok, err
        first = _row(engine)
        assert first == (10_010, GIB), f"first purchase shape: got {first}"
        with Session(engine) as session:
            session.add(
                Block(
                    chain_id=CHAIN,
                    height=11,
                    hash="0x" + f"{11:064x}",
                    parent_hash="0x00",
                    proposer="genesis",
                    timestamp=T0 + timedelta(seconds=60 * 11),
                    tx_count=0,
                    block_metadata=json.dumps({"state_transition_version": V47}),
                )
            )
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
            delta.ipfs_subscription = {"island_id": ISLAND, "duration_blocks": 100, "quota_bytes": 100 * GIB}
            _upsert_ipfs_subscription(session, delta, CHAIN, block_height=12, block_version=V50)
            session.commit()
        row = _row(engine)
        assert row is not None
        assert row[0] == 210, f"delta path must shorten identically: got {row[0]}, want 210"
        assert row[1] == 100 * GIB
        engine.dispose()

    def test_p5_zero_quota_booking_steps_up_from_one(self, tmp_path):
        """The grandfathered edge: zero-quota purchases validate only below v41
        (#5040), so the floor case can only arrive as a legacy row renewing in
        the v50 era. It counts as one price step (the floor): renewing
        0 -> 100 GiB shortens by exactly 1//100 like the 1 GiB case. remaining
        9,999 -> 99; end = 11 + 99 + 100 = 210."""
        engine = _buy_then_renew(tmp_path, V50, 10_000, 0, 100, 100 * GIB, name="p5.db", buy_version=40)
        row = _row(engine)
        assert row is not None
        assert row[0] == 210, f"zero quota floors to one price step: got {row[0]}, want 210"
        engine.dispose()


class TestBoundariesAndControls:
    def test_p6_equality_boundary_stacks_as_v47(self, tmp_path):
        """The operator's third row: same-size renewal is pure v47 stacking — no
        shortening, strictly-greater is the only trigger. 1 GiB x 10,000 then
        1 GiB x 100: end = 11 + 9,999 + 100 = 10,110. Passes in both eras — the
        untriggered v50 arithmetic is byte-identical to v47."""
        engine = _buy_then_renew(tmp_path, V50, 10_000, GIB, 100, GIB, name="p6.db")
        row = _row(engine)
        assert row is not None
        assert row[0] == 10_110, f"equality boundary must stack fully: got {row[0]}, want 10110"
        engine.dispose()

    def test_p7_less_storage_renewal_unchanged_v47_semantics(self, tmp_path):
        """Renewing with LESS storage stays as v47 has it (operator, 158208): the
        time stacks in full, the storage re-books smaller — the member loses,
        nobody gains. 100 GiB x 10,000 then 1 GiB x 100: end = 11 + 9,999 + 100
        = 10,110, quota 1 GiB."""
        engine = _buy_then_renew(tmp_path, V50, 10_000, 100 * GIB, 100, GIB, name="p7.db")
        row = _row(engine)
        assert row is not None
        assert row[0] == 10_110, f"downgrade keeps the full stacked time: got {row[0]}, want 10110"
        assert row[1] == GIB, f"quota re-books down: got {row[1]}"
        engine.dispose()

    def test_p8_reverse_order_no_windfall(self, tmp_path):
        """Done-when ordering closure: big-and-short first, small-and-long second.
        The quota re-books down immediately and the time stacks — the member
        pays big money for one block of big storage, never the reverse. 100 GiB
        x 100 at block 11 (end 110), then 1 GiB x 10,000 at block 12: end =
        11 + 99 + 10,000 = 10,110 at 1 GiB — the small booking's own price."""
        engine = _buy_then_renew(tmp_path, V50, 100, 100 * GIB, 10_000, GIB, name="p8.db")
        row = _row(engine)
        assert row is not None
        assert row[1] == GIB, f"the small renewal re-books the quota down: got {row[1]}"
        assert row[0] == 10_110, f"time stacks at the small size only: got {row[0]}"
        engine.dispose()

    def test_p9_expired_subscription_renews_fresh_even_when_growing(self, tmp_path):
        """An expired subscription has no remaining time to shrink — the renewal
        starts fresh from current in every era. 1 GiB x 100 at block 11 (end
        110), renew 100 GiB x 1,000 at block 500: remaining 0 -> end =
        499 + 0 + 1,000 = 1,499."""
        engine = _buy_then_renew(tmp_path, V50, 100, GIB, 1_000, 100 * GIB, name="p9.db", renew_height=500)
        row = _row(engine)
        assert row is not None
        assert row[0] == 1_499, f"dead time neither resurrects nor distorts: got {row[0]}, want 1499"
        engine.dispose()

    def test_p10_same_price_step_is_noop_even_when_bytes_grow(self, tmp_path):
        """Boundary: 1 byte -> 2 bytes grows in bytes but stays inside one price
        step — the ratio is 1//1 and the arithmetic is a no-op, so the renewal
        stacks fully exactly like the equality case."""
        engine = _buy_then_renew(tmp_path, V50, 10_000, 1, 100, 2, name="p10.db")
        row = _row(engine)
        assert row is not None
        assert row[0] == 10_110, f"same price step must not shorten: got {row[0]}, want 10110"
        engine.dispose()

    def test_p11_first_purchase_unchanged(self, tmp_path):
        """Control: the create path carries no arithmetic change at any version."""
        engine = _engine(tmp_path, "p11.db")
        _seed(engine, blocks_up_to=10)
        ok, err = _apply(engine, _signed_subscription(1, 10_000, GIB), 11, V50)
        assert ok, err
        assert _row(engine) == (10_010, GIB)
        engine.dispose()


class TestPreRungReplayByteIdentical:
    @staticmethod
    def _assert_legacy_stacking(engine, want_end: int, label: str):
        row = _row(engine)
        assert row is not None
        assert row[1] == 100 * GIB
        assert row[0] == want_end, f"{label}: pre-rung arithmetic must stay byte-identical: got {row[0]}, want {want_end}"
        engine.dispose()

    def test_p12_v47_v48_v49_renewal_growing_keeps_full_stacked_time(self, tmp_path):
        """The pre-rung truth — including the live post-70077 era: at v47, v48 and
        v49 a renewal into bigger storage stacks the whole remaining cheap time
        (the audited leak, preserved below the rung). remaining 9,999 unscaled:
        end = 11 + 9,999 + 100 = 10,110."""
        for version, tag in ((V47, "v47"), (V48, "v48"), (V49, "v49")):
            engine = _buy_then_renew(tmp_path, version, 10_000, GIB, 100, 100 * GIB, name=f"p12{tag}.db")
            self._assert_legacy_stacking(engine, 10_110, tag)

    def test_p13_deep_past_v44_v46_identical_on_the_time_axis(self, tmp_path):
        """The deep past: below v47 the merge is the non-stacking legacy max()
        arithmetic — preserved byte-identically so replay of already-sealed
        heights cannot diverge. max(10,010, 11 + 100) = 10,010."""
        for version, tag in ((44, "v44"), (46, "v46")):
            engine = _buy_then_renew(tmp_path, version, 10_000, GIB, 100, 100 * GIB, name=f"p13{tag}.db")
            row = _row(engine)
            assert row is not None
            assert row[0] == 10_010, f"{tag}: deep-past merge must stay byte-identical: got {row[0]}, want 10010"
            engine.dispose()
