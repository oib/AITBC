"""#5074 pins — AUDIT-BN-RELEASE-DEDUP-1.

Consensus accepts a second BRIDGE_RELEASE for one transfer_id: on
bc-2-island-1 the lock ``a5a7dd9fb014fbcf…`` was credited twice (h27007
tx ``07d0b819…`` / h27009 tx ``c309aa86…``, both confirmed, same
transfer_id and recipient, 1.0 AIT excess) because two confirm calls 34 ms
apart straddled a second boundary under the pre-#4430 clock-salted hash.
The creation path is closed since #4430 (clockless deterministic hash +
service-level ``_release_credit_admitted`` dedup), but consensus itself
has no refusal rule — ``_vt_bridge_credit`` checks pseudo-sender,
authority, signature and (v6) the refund lock binding, never whether the
transfer was already credited. #4430 named this rule as defence in depth.

The fix: at ``block_version >= 41`` a BRIDGE_RELEASE is refused when a
sealed confirmed BRIDGE_RELEASE carrying the same payload transfer_id
already exists on this chain (excluding the row under validation itself,
so a legitimately sealed release re-validates for replay). Rejected rows
never count — a drained credit moved no value and the retry path flips
the row back to confirmed when it seals. Unsealed pre-registered rows do
not count either: no credit has happened until a block seals one, and the
first to seal wins — the second is then refused wherever it appears.

Rung-gated forward-only: the bc-2-island-1 pair sits far below any
activation height, so replay is byte-identical everywhere; the rung is
dormant (``None``) by default until pinned fleet-wide.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlmodel import Session

from aitbc.crypto.crypto import derive_ethereum_address, generate_ethereum_private_key
from aitbc_chain.base_models import ChainParameter, Transaction
from aitbc_chain.config import settings
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.state.bridge_credit import sign_bridge_credit
from aitbc_chain.state.state_transition import StateTransition

CHAIN = "test"


@pytest.fixture
def engine(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'dedup-5074.db'}")
    chain_metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def authority():
    key = generate_ethereum_private_key()
    return key, derive_ethereum_address(key)


@pytest.fixture(autouse=True)
def _clean_authority_config(monkeypatch):
    monkeypatch.setattr(settings, "bridge_release_authority", "")
    monkeypatch.setattr(settings, "escrow_settlement_authority", "")
    monkeypatch.delenv("BRIDGE_RELEASE_AUTHORITY", raising=False)
    monkeypatch.delenv("ESCROW_RELEASE_ADDRESS", raising=False)
    monkeypatch.delenv("ESCROW_SETTLEMENT_AUTHORITY", raising=False)


def _release_tx(
    transfer_id: str = "transfer-1",
    recipient: str = "ait1recipient",
    amount: int = 100,
    nonce: int = 0,
) -> dict:
    """The sweep-rebuilt shape of a pre-registered BRIDGE_RELEASE row."""
    return {
        "from": "bridge_release",
        "to": recipient,
        "amount": 0,
        "value": 0,
        "fee": 0,
        "nonce": nonce,
        "type": "BRIDGE_RELEASE",
        "payload": {
            "type": "BRIDGE_RELEASE",
            "transfer_id": transfer_id,
            "source_chain": "ait",
            "source_sender": "ait1source",
            "target_chain": CHAIN,
            "amount": amount,
            "asset": "native",
            "proof": "proofhash",
        },
    }


def _sign_payload(tx: dict, tx_hash: str, key: str) -> dict:
    tx["payload"]["bridge_signature"] = sign_bridge_credit(tx, tx_hash, key)
    return tx


def _sealed_release_row(
    session: Session,
    tx: dict,
    tx_hash: str,
    *,
    height: int | None = 100,
    status: str = "confirmed",
    chain_id: str = CHAIN,
) -> None:
    """Insert the row as a sealed (or writeback) credit would exist in history."""
    session.add(
        Transaction(
            chain_id=chain_id,
            tx_hash=tx_hash,
            sender=tx["from"],
            recipient=tx["to"],
            value=int(tx.get("value", 0)),
            type="BRIDGE_RELEASE",
            status=status,
            block_height=height,
            payload=tx.get("payload"),
        )
    )
    session.commit()


def _seed_authority(session: Session, addr: str, chain_id: str = CHAIN) -> None:
    """The on-chain bridge_release_authority parameter — authoritative at any
    known block height (applied_height NULL = operator-seeded, in force at
    every height)."""
    session.add(ChainParameter(chain_id=chain_id, parameter="bridge_release_authority", value=addr))
    session.commit()


# --------------------------------------------------------------------------
# Defect pins — decisive pre-fix (the duplicate validates today)
# --------------------------------------------------------------------------


def test_second_release_same_transfer_refused(engine, authority, monkeypatch):
    """The issue's exact shape: a sealed confirmed credit exists for the
    transfer; a second release under a fresh hash must be refused."""
    key, addr = authority
    monkeypatch.setattr(settings, "bridge_release_authority", addr)
    st = StateTransition()
    with Session(engine) as session:
        _seed_authority(session, addr)
        first = _sign_payload(_release_tx(), "tx-rel-first", key)
        _sealed_release_row(session, first, "tx-rel-first")
        second = _sign_payload(_release_tx(nonce=1), "tx-rel-second", key)
        ok, msg = st.validate_transaction(session, CHAIN, second, "tx-rel-second", block_version=41, block_height=200)
        assert not ok, "pre-fix consensus accepts the double credit — the defect"
        assert "already" in msg or "duplicate" in msg or "credited" in msg


def test_second_release_after_apply_in_session_refused(engine, authority, monkeypatch):
    """Same-block ordering: the first credit applies (staged confirmed in
    session), the second validates after it and must refuse — the racing
    pair can never both land however they are ordered into blocks."""
    key, addr = authority
    monkeypatch.setattr(settings, "bridge_release_authority", addr)
    st = StateTransition()
    with Session(engine) as session:
        _seed_authority(session, addr)
        first = _sign_payload(_release_tx(), "tx-rel-b1", key)
        ok, msg = st.apply_transaction(session, CHAIN, first, "tx-rel-b1", block_version=41, block_height=200)
        assert ok, msg
        # The row write+flush is pipeline machinery (proposer v24+ and
        # importer both flush the sealed row before the next same-block tx
        # validates) — model it exactly; the scan under test must see the
        # staged row inside this same session.
        _sealed_release_row(session, first, "tx-rel-b1", height=200)
        second = _sign_payload(_release_tx(nonce=1), "tx-rel-b2", key)
        ok, msg = st.validate_transaction(session, CHAIN, second, "tx-rel-b2", block_version=41, block_height=200)
        assert not ok, "the same-block second credit must refuse once the first is staged"


def test_apply_level_second_release_fails(engine, authority, monkeypatch):
    """End-to-end at apply: two sealed-history blocks apart, the second
    credit's apply fails rather than crediting the recipient again."""
    key, addr = authority
    monkeypatch.setattr(settings, "bridge_release_authority", addr)
    st = StateTransition()
    with Session(engine) as session:
        _seed_authority(session, addr)
        first = _sign_payload(_release_tx(), "tx-rel-a1", key)
        ok, msg = st.apply_transaction(session, CHAIN, first, "tx-rel-a1", block_version=41, block_height=200)
        assert ok, msg
        # Pipeline mirror: the sealed row is written+flushed per-tx at v24+
        # on both the proposer and importer paths.
        _sealed_release_row(session, first, "tx-rel-a1", height=200)
        second = _sign_payload(_release_tx(nonce=1), "tx-rel-a2", key)
        ok, msg = st.apply_transaction(session, CHAIN, second, "tx-rel-a2", block_version=41, block_height=201)
        assert not ok, "apply of the duplicate credit must fail closed"


# --------------------------------------------------------------------------
# Semantics pins — what counts as a credit (these encode the audit shape)
# --------------------------------------------------------------------------


def test_revalidation_of_sealed_release_passes(engine, authority, monkeypatch):
    """Replay/re-apply: the sealed release itself re-validates — the scan
    excludes the row under validation or every historical block breaks.
    (``skip_dedup=True`` — the generic tx-hash replay guard is a separate
    check that the real reapply path skips; this pin isolates the release
    dedup rule.)"""
    key, addr = authority
    monkeypatch.setattr(settings, "bridge_release_authority", addr)
    st = StateTransition()
    with Session(engine) as session:
        _seed_authority(session, addr)
        first = _sign_payload(_release_tx(), "tx-rel-self", key)
        _sealed_release_row(session, first, "tx-rel-self")
        ok, msg = st.validate_transaction(
            session, CHAIN, first, "tx-rel-self", block_version=41, block_height=100, skip_dedup=True
        )
        assert ok, f"a legitimately sealed release must re-validate for replay: {msg}"


def test_rejected_first_release_allows_retry(engine, authority, monkeypatch):
    """A rejected writeback never credited — the resubmitted credit must
    validate (#4430: the row flips back to confirmed when it seals)."""
    key, addr = authority
    monkeypatch.setattr(settings, "bridge_release_authority", addr)
    st = StateTransition()
    with Session(engine) as session:
        _seed_authority(session, addr)
        first = _sign_payload(_release_tx(), "tx-rel-dead", key)
        _sealed_release_row(session, first, "tx-rel-dead", height=None, status="rejected")
        second = _sign_payload(_release_tx(nonce=1), "tx-rel-retry", key)
        ok, msg = st.validate_transaction(session, CHAIN, second, "tx-rel-retry", block_version=41, block_height=200)
        assert ok, f"a rejected first credit must not block the retry: {msg}"


def test_rejected_row_with_height_still_ignored(engine, authority, monkeypatch):
    """Nastiest shape: a rejected row carrying a height must still not
    count — only ``confirmed`` rows are credits."""
    key, addr = authority
    monkeypatch.setattr(settings, "bridge_release_authority", addr)
    st = StateTransition()
    with Session(engine) as session:
        _seed_authority(session, addr)
        first = _sign_payload(_release_tx(), "tx-rel-deadh", key)
        _sealed_release_row(session, first, "tx-rel-deadh", height=100, status="rejected")
        failed = _sign_payload(_release_tx(transfer_id="transfer-failed"), "tx-rel-failedh", key)
        # The importer's real shape at v20+: a failed credit row carries a
        # block_height with status "failed" — height alone proves nothing.
        _sealed_release_row(session, failed, "tx-rel-failedh", height=100, status="failed")
        second = _sign_payload(_release_tx(nonce=1), "tx-rel-retryh", key)
        ok, msg = st.validate_transaction(session, CHAIN, second, "tx-rel-retryh", block_version=41, block_height=200)
        assert ok, f"a rejected row must not count however shaped: {msg}"
        retry_failed = _sign_payload(_release_tx(transfer_id="transfer-failed", nonce=2), "tx-rel-retryf", key)
        ok, msg = st.validate_transaction(session, CHAIN, retry_failed, "tx-rel-retryf", block_version=41, block_height=200)
        assert ok, f"a failed row must not count however shaped: {msg}"


def test_unsealed_preregistered_row_does_not_count(engine, authority, monkeypatch):
    """The racing-confirms shape: a pre-registered row still unsealed moved
    no value — it must not block validation. The first to seal wins; the
    loser is refused wherever it then appears."""
    key, addr = authority
    monkeypatch.setattr(settings, "bridge_release_authority", addr)
    st = StateTransition()
    with Session(engine) as session:
        _seed_authority(session, addr)
        pending = _sign_payload(_release_tx(), "tx-rel-pending", key)
        _sealed_release_row(session, pending, "tx-rel-pending", height=None, status="pending")
        candidate = _sign_payload(_release_tx(nonce=1), "tx-rel-cand", key)
        ok, msg = st.validate_transaction(session, CHAIN, candidate, "tx-rel-cand", block_version=41, block_height=200)
        assert ok, f"an unsealed row is not a credit and must not count: {msg}"


# --------------------------------------------------------------------------
# Control pins — pass pre- and post-fix (honest paths untouched)
# --------------------------------------------------------------------------


def test_first_release_validates(engine, authority, monkeypatch):
    key, addr = authority
    monkeypatch.setattr(settings, "bridge_release_authority", addr)
    st = StateTransition()
    with Session(engine) as session:
        _seed_authority(session, addr)
        tx = _sign_payload(_release_tx(), "tx-rel-only", key)
        ok, msg = st.validate_transaction(session, CHAIN, tx, "tx-rel-only", block_version=41, block_height=200)
        assert ok, msg


def test_different_transfer_validates(engine, authority, monkeypatch):
    key, addr = authority
    monkeypatch.setattr(settings, "bridge_release_authority", addr)
    st = StateTransition()
    with Session(engine) as session:
        _seed_authority(session, addr)
        first = _sign_payload(_release_tx(), "tx-rel-t1", key)
        _sealed_release_row(session, first, "tx-rel-t1")
        other = _sign_payload(_release_tx(transfer_id="transfer-2", nonce=1), "tx-rel-t2", key)
        ok, msg = st.validate_transaction(session, CHAIN, other, "tx-rel-t2", block_version=41, block_height=200)
        assert ok, msg


def test_same_transfer_on_other_chain_does_not_count(engine, authority, monkeypatch):
    """The scan is per-chain: consensus on chain X cannot see chain Y's
    credits (cross-chain release topology is the bridge layer's concern)."""
    key, addr = authority
    monkeypatch.setattr(settings, "bridge_release_authority", addr)
    st = StateTransition()
    with Session(engine) as session:
        _seed_authority(session, addr)
        first = _sign_payload(_release_tx(), "tx-rel-xchain", key)
        _sealed_release_row(session, first, "tx-rel-xchain", chain_id="other-chain")
        second = _sign_payload(_release_tx(nonce=1), "tx-rel-here", key)
        ok, msg = st.validate_transaction(session, CHAIN, second, "tx-rel-here", block_version=41, block_height=200)
        assert ok, msg


def test_duplicate_passes_below_v41(engine, authority, monkeypatch):
    """Replay safety: below the rung the historical duplicate keeps
    validating — the bc-2-island-1 pair at h27007/27009 must replay
    byte-identical forever."""
    key, addr = authority
    monkeypatch.setattr(settings, "bridge_release_authority", addr)
    st = StateTransition()
    with Session(engine) as session:
        _seed_authority(session, addr)
        first = _sign_payload(_release_tx(), "tx-rel-h1", key)
        _sealed_release_row(session, first, "tx-rel-h1")
        second = _sign_payload(_release_tx(nonce=1), "tx-rel-h2", key)
        ok, msg = st.validate_transaction(session, CHAIN, second, "tx-rel-h2", block_version=40, block_height=200)
        assert ok, f"pre-activation history must stay valid: {msg}"
