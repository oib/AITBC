"""#5039: IPFS_SUBSCRIPTION payload fields must be bounded in validation.

The audit (17:39/17:42) reproduced at apply level, block version 33:

- ``duration_blocks = 2**63`` passes validation, then ``OverflowError`` at
  flush — apply raises where it should refuse.
- ``quota_bytes = 2**63``: same. A second purchase taking the row's
  accumulated quota to 2**63: same.
- ``island_id`` as a list: ``sqlite3.ProgrammingError``.
- The proposer catches the raise and aborts the whole block proposal; the
  tx evicts only from that proposer's pool, the sender is never charged,
  the nonce never advances, and nothing limits how often proposals can be
  aborted this way — a repeated proposal-abort vector.

Fix shape (audit-directed): refuse in validation — both the sequential
validator and the pure-path validation delta — with explicit upper bounds
on ``duration_blocks`` and ``quota_bytes`` (including the accumulated row
quota) and ``island_id`` as a strict short string, gated behind the v37
rungs so pre-rung replay is byte-identical. The bounds are overflow-safety
bounds, not policy: duration caps at ten years of blocks, per-transaction
quota at 1 PiB, the accumulated row total below the sqlite int64 ceiling —
the real fleet purchase on record (100000 blocks / 10 GiB / a 36-char
island id) passes with orders of magnitude of headroom.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session

from aitbc_chain.base_models import Account, Block, IPFSSubscription
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.state.state_transition import StateTransition

CHAIN = "ait-test-5039"
V36 = 36
V37 = 37

# The exact real-fleet purchase shape from stream vector 00005469 — every
# honest control uses it or a scaled copy.
HONEST_ISLAND = "ait-hub.aitbc.bubuit.net-island"
SENDER_KEY_HEX = "0x" + "ab" * 32
from aitbc.crypto.crypto import derive_ethereum_address  # noqa: E402

SENDER = derive_ethereum_address(SENDER_KEY_HEX)
TREASURY = "0x" + "22" * 20

MAX_DURATION = 5_256_000  # 3650 days at the 60s cadence — the bond-lock spirit
MAX_QUOTA_PER_TX = 2**50  # 1 PiB — the fleet's 10 GiB purchase passes with huge headroom
MAX_QUOTA_TOTAL = 2**62  # safely below the sqlite int64 ceiling
MAX_ISLAND_LEN = 128


@pytest.fixture
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    with Session(engine) as s:
        s.add(Account(chain_id=CHAIN, address=SENDER, balance=10**15, nonce=0))
        s.add(Account(chain_id=CHAIN, address=TREASURY, balance=0, nonce=0))
        s.add(
            Block(
                chain_id=CHAIN,
                height=4,
                hash="0xparent",
                parent_hash="0x00",
                proposer=SENDER,
                timestamp=datetime(2026, 1, 1),
                tx_count=0,
            )
        )
        s.commit()
        yield s


def _tx(_sign: bool = True, **payload_overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "island_id": HONEST_ISLAND,
        "duration_blocks": 100000,
        "quota_bytes": 10_737_418_240,
    }
    payload.update(payload_overrides)
    tx: dict[str, Any] = {
        "from": SENDER,
        "to": TREASURY,
        "amount": 360_000_000,
        "value": 360_000_000,
        "fee": 1,
        "nonce": 0,
        "type": "IPFS_SUBSCRIPTION",
        "payload": payload,
        "chain_id": CHAIN,
    }
    if _sign:
        from aitbc_chain.rpc.utils import sign_transaction_data

        tx["signature"] = sign_transaction_data(tx, SENDER_KEY_HEX)
    return tx


def _validate(session, tx, version):
    st = StateTransition()
    return st.validate_transaction(session, CHAIN, tx, "0xtesthash5039", block_version=version, block_height=5)


class TestDurationBound:
    def test_v37_overflow_duration_refused(self, session):
        """The audit repro: 2**63 passes validation today and raises at flush."""
        ok, why = _validate(session, _tx(duration_blocks=2**63), V37)
        assert not ok, "v37 must refuse an overflowing duration at validation"

    def test_v36_overflow_duration_still_validates(self, session):
        """Pre-rung replay is byte-identical: the same envelope still passes
        validation below the activation height (its apply-time fate is the
        historical record, unchanged)."""
        ok, why = _validate(session, _tx(duration_blocks=2**63), V36)
        assert ok, f"v36 control should pass, got: {why}"

    def test_v37_duration_above_cap_refused(self, session):
        ok, _ = _validate(session, _tx(duration_blocks=MAX_DURATION + 1), V37)
        assert not ok

    def test_v37_duration_at_cap_passes(self, session):
        ok, why = _validate(session, _tx(duration_blocks=MAX_DURATION), V37)
        assert ok, f"duration exactly at the ten-year cap must pass, got: {why}"

    def test_v37_bool_duration_refused(self, session):
        """bool is an int subclass — the mistyped-fields class the audit names."""
        ok, _ = _validate(session, _tx(duration_blocks=True), V37)
        assert not ok

    def test_v36_bool_duration_still_validates(self, session):
        ok, _ = _validate(session, _tx(duration_blocks=True), V36)
        assert ok


class TestQuotaBound:
    def test_v37_overflow_quota_refused(self, session):
        ok, why = _validate(session, _tx(quota_bytes=2**63), V37)
        assert not ok, "v37 must refuse an overflowing quota at validation"

    def test_v36_overflow_quota_still_validates(self, session):
        ok, _ = _validate(session, _tx(quota_bytes=2**63), V36)
        assert ok

    def test_v37_quota_above_cap_refused(self, session):
        ok, _ = _validate(session, _tx(quota_bytes=MAX_QUOTA_PER_TX + 1), V37)
        assert not ok

    def test_v37_quota_at_cap_passes(self, session):
        ok, why = _validate(session, _tx(quota_bytes=MAX_QUOTA_PER_TX), V37)
        assert ok, f"quota exactly at the per-tx cap must pass, got: {why}"

    def test_v37_bool_quota_refused(self, session):
        ok, _ = _validate(session, _tx(quota_bytes=False), V37)
        assert not ok


class TestAccumulatedQuota:
    def _seed_row(self, session, quota: int) -> None:
        session.add(
            IPFSSubscription(
                chain_id=CHAIN,
                island_id=HONEST_ISLAND,
                member_address=SENDER,
                expires_at_block=100,
                quota_bytes=quota,
                used_bytes=0,
                created_at=datetime(2026, 1, 1),
                updated_at=datetime(2026, 1, 1),
            )
        )
        session.commit()

    def test_v37_accumulated_overflow_refused(self, session):
        """The audit's second repro: the row's total crossing 2**63 raises at
        flush — validation must refuse the purchase that would take it there."""
        self._seed_row(session, MAX_QUOTA_TOTAL - 1000)
        ok, why = _validate(session, _tx(quota_bytes=2000), V37)
        assert not ok, "v37 must refuse the purchase that overflows the accumulated quota"

    def test_v36_accumulated_overflow_still_validates(self, session):
        self._seed_row(session, MAX_QUOTA_TOTAL - 1000)
        ok, _ = _validate(session, _tx(quota_bytes=2000), V36)
        assert ok

    def test_v37_accumulated_within_cap_passes(self, session):
        self._seed_row(session, 10_737_418_240)
        ok, why = _validate(session, _tx(quota_bytes=10_737_418_240), V37)
        assert ok, f"honest repeat purchase must pass, got: {why}"


class TestIslandId:
    def test_v37_list_island_id_refused(self, session):
        """The audit repro: a list island_id passes the truthy check today and
        raises sqlite3.ProgrammingError at bind time."""
        ok, why = _validate(session, _tx(island_id=["ait-hub"]), V37)
        assert not ok, "v37 must refuse a non-string island_id"

    def test_v36_list_island_id_still_validates(self, session):
        ok, _ = _validate(session, _tx(island_id=["ait-hub"]), V36)
        assert ok

    def test_v37_oversized_island_id_refused(self, session):
        ok, _ = _validate(session, _tx(island_id="x" * (MAX_ISLAND_LEN + 1)), V37)
        assert not ok

    def test_v37_honest_island_id_passes(self, session):
        ok, why = _validate(session, _tx(), V37)
        assert ok, f"the real fleet island id must pass, got: {why}"

    def test_v37_int_island_id_refused(self, session):
        ok, _ = _validate(session, _tx(island_id=42), V37)
        assert not ok


class TestPurePath:
    """The pure/delta validation must refuse the same shapes — the audit's
    'both paths' — even though production caps it at v8 today."""

    def _delta(self, tx, version):
        from aitbc_chain.state.pure_state_transition_compute import compute_state_delta

        sender_acct = Account(chain_id=CHAIN, address=SENDER, balance=10**15, nonce=0)
        treasury = Account(chain_id=CHAIN, address=TREASURY, balance=0, nonce=0)
        return compute_state_delta(
            {SENDER: sender_acct, TREASURY: treasury},
            tx,
            CHAIN,
            tx_hash="0xpurehash",
            block_version=version,
        )

    def test_pure_v37_overflow_duration_fails(self):
        delta = self._delta(_tx(duration_blocks=2**63), V37)
        assert not delta.success, "pure path must produce a failure delta at v37"

    def test_pure_v36_overflow_duration_passes_validation(self):
        delta = self._delta(_tx(duration_blocks=2**63), V36)
        assert delta.success, "pre-rung pure validation is byte-identical"

    def test_pure_v37_list_island_id_fails(self):
        delta = self._delta(_tx(island_id=["x"]), V37)
        assert not delta.success

    def test_pure_v37_honest_passes(self):
        delta = self._delta(_tx(), V37)
        assert delta.success, f"honest pure-path delta must succeed: {getattr(delta, 'error', '')}"
