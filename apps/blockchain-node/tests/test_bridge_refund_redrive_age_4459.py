"""#4459 pins — the #4443 release re-drive must not outlive the refund age gate.

Before this fix ``refund_transfer`` counted
``bridge_refund_postfinality_min_age_seconds`` from ``confirm_time`` only,
while ``_maybe_redrive_rejected_release`` kept resubmitting a dead
``BRIDGE_RELEASE`` for up to ``max_attempts x interval`` (~25 min default)
and ``_refund_release_evidence`` sees only SEALED releases. A refund could
be admitted while a re-driven credit was still pending — both could seal
(double pay, only counted afterwards by
``bridge_finalizer_refunded_source_row_total``, with no alert).

Fixes pinned here:

- the refund age gate counts from ``max(confirm_time,
  release_last_attempt_at)`` — every re-drive re-arms the gate;
- the freshest stamp is read from BOTH rows: the source row (via the
  finalizer's best-effort mirror) and, when this node hosts the target
  store, the target row directly — a failed mirror cannot reopen the
  window;
- startup refuses ``max_attempts x interval + monitor pass period >=
  bridge_refund_postfinality_min_age_seconds``;
- re-drive exhaustion increments
  ``bridge_finalizer_release_redrive_exhausted_total`` (failed rows leave
  the confirmed-unsealed gauge, so the counter is their alert surface).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

from aitbc_chain.cross_chain.bridge import BridgeStatus, CrossChainBridge
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.metrics import metrics_registry
from aitbc_chain.models import Account, CrossChainTransfer, Transaction

from .test_bridge_release_redrive_4443 import _seed_chain_block

SOURCE = "chain-a"
TARGET = "chain-b"
SENDER = "0xrefundsender"
RECIPIENT = "0xrecipient"
AMOUNT = 3000
TID = "0x" + "ab" * 16

OLD = datetime.now(UTC) - timedelta(seconds=7200)
FRESH = datetime.now(UTC) - timedelta(seconds=300)


@pytest.fixture(autouse=True)
def _chains():
    with (
        patch("aitbc_chain.config.settings.supported_chains", f"{SOURCE},{TARGET}"),
        patch("aitbc_chain.config.settings.block_scoped_preregistered_transactions", False),
    ):
        yield


@pytest.fixture(autouse=True)
def _reset_metrics():
    metrics_registry.reset()
    yield
    metrics_registry.reset()


def _engine():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(eng)
    return eng


@pytest.fixture
def engine():
    eng = _engine()
    yield eng
    chain_metadata.drop_all(eng)
    eng.dispose()


@pytest.fixture
def bridge(engine):
    return CrossChainBridge(lambda: Session(engine))


def _seed_source(engine, *, status: str = "confirmed", last_attempt: datetime | None = None) -> None:
    """Source-store row: locked transfer, sealed lock, refundable shape."""
    with Session(engine) as session:
        session.add(Account(chain_id=SOURCE, address=SENDER, balance=AMOUNT * 4, nonce=0))
        session.add(
            Transaction(
                chain_id=SOURCE,
                tx_hash=TID,
                type="BRIDGE_LOCK",
                status="sealed",
                sender=SENDER,
                recipient=RECIPIENT,
                value=AMOUNT,
                fee=0,
                nonce=0,
                payload={"transfer_id": TID},
                envelope={},
                block_height=1,
            )
        )
        session.add(
            CrossChainTransfer(
                transfer_id=TID,
                source_chain=SOURCE,
                target_chain=TARGET,
                sender=SENDER,
                recipient=RECIPIENT,
                amount=AMOUNT,
                asset="native",
                status=status,
                source_tx_hash=TID,
                lock_time=OLD,
                confirm_time=OLD if status == "confirmed" else None,
                release_attempts=1 if last_attempt is not None else 0,
                release_last_attempt_at=last_attempt,
            )
        )
        session.commit()


def _two_store():
    """Chain-aware factory: SOURCE rows on eng_s, TARGET rows on eng_t."""
    eng_s, eng_t = _engine(), _engine()

    def factory(chain_id: str = ""):
        return Session(eng_s if chain_id == SOURCE else eng_t)

    return CrossChainBridge(factory), eng_s, eng_t


def _seed_dual(eng_s, eng_t, *, source_attempt: datetime | None, target_attempt: datetime | None) -> None:
    """Source row on eng_s + target row on eng_t for the same transfer."""
    with Session(eng_s) as session:
        session.add(Account(chain_id=SOURCE, address=SENDER, balance=AMOUNT * 4, nonce=0))
        session.add(
            Transaction(
                chain_id=SOURCE,
                tx_hash=TID,
                type="BRIDGE_LOCK",
                status="sealed",
                sender=SENDER,
                recipient=RECIPIENT,
                value=AMOUNT,
                fee=0,
                nonce=0,
                payload={"transfer_id": TID},
                envelope={},
                block_height=1,
            )
        )
        session.add(
            CrossChainTransfer(
                transfer_id=TID,
                source_chain=SOURCE,
                target_chain=TARGET,
                sender=SENDER,
                recipient=RECIPIENT,
                amount=AMOUNT,
                asset="native",
                status="confirmed",
                source_tx_hash=TID,
                lock_time=OLD,
                confirm_time=OLD,
                target_tx_hash="0x" + "cd" * 32,
                release_attempts=1 if source_attempt is not None else 0,
                release_last_attempt_at=source_attempt,
            )
        )
        session.commit()
    with Session(eng_t) as session:
        session.add(
            CrossChainTransfer(
                transfer_id=TID,
                source_chain=SOURCE,
                target_chain=TARGET,
                sender=SENDER,
                recipient=RECIPIENT,
                amount=AMOUNT,
                asset="native",
                status="confirmed",
                source_tx_hash=TID,
                lock_time=OLD,
                confirm_time=OLD,
                target_tx_hash="0x" + "cd" * 32,
                release_attempts=1 if target_attempt is not None else 0,
                release_last_attempt_at=target_attempt,
            )
        )
        session.commit()


def _get(engine, tid: str = TID) -> CrossChainTransfer:
    with Session(engine) as session:
        record = session.get(CrossChainTransfer, tid)
        assert record is not None
        return record


# --------------------------------------------------------------------------
# Age gate: max(confirm_time, release_last_attempt_at)
# --------------------------------------------------------------------------


def test_refund_refused_while_redrive_attempt_fresh(bridge, engine):
    """Auditor repro: confirm 2h ago but a release re-drive fired 5 min ago —
    the re-driven credit may still seal, so the refund must wait."""
    _seed_source(engine, last_attempt=FRESH)

    with pytest.raises(ValueError, match="too recently"):
        bridge.refund_transfer(TID, SENDER)

    assert _get(engine).status == "confirmed"


def test_refund_allowed_once_last_attempt_ages_out(bridge, engine):
    """Same row, but the last re-drive is also past the age gate."""
    _seed_source(engine, last_attempt=OLD)

    refunded = bridge.refund_transfer(TID, SENDER)
    assert refunded.status == BridgeStatus.refunded
    assert _get(engine).status == "refunded"


def test_refund_unaffected_without_redrive(bridge, engine):
    """Baseline: confirmed row, no attempts — gate still counts confirm_time."""
    _seed_source(engine)

    refunded = bridge.refund_transfer(TID, SENDER)
    assert refunded.status == BridgeStatus.refunded


# --------------------------------------------------------------------------
# Dual-store: the target row's stamp is read directly (mirror is best-effort)
# --------------------------------------------------------------------------


def test_refund_refused_on_target_row_stamp_alone():
    """Mirror never ran (or failed): source row has no stamp, target row's
    fresh re-drive stamp must still hold the refund."""
    bridge, eng_s, eng_t = _two_store()
    _seed_dual(eng_s, eng_t, source_attempt=None, target_attempt=FRESH)

    with pytest.raises(ValueError, match="too recently"):
        bridge.refund_transfer(TID, SENDER, chain_id=SOURCE)

    assert _get(eng_s).status == "confirmed"


def test_refund_allowed_when_target_stamp_also_old():
    bridge, eng_s, eng_t = _two_store()
    _seed_dual(eng_s, eng_t, source_attempt=None, target_attempt=OLD)

    refunded = bridge.refund_transfer(TID, SENDER, chain_id=SOURCE)
    assert refunded.status == BridgeStatus.refunded


# --------------------------------------------------------------------------
# Mirror: re-drive stamps reach the source row
# --------------------------------------------------------------------------


def _rejected_release(engine, tx_hash: str) -> None:
    with Session(engine) as session:
        session.add(
            Transaction(
                chain_id=TARGET,
                tx_hash=tx_hash,
                type="BRIDGE_RELEASE",
                status="rejected",
                sender="0xbridge",
                recipient=RECIPIENT,
                value=AMOUNT,
                fee=0,
                nonce=0,
                payload={"transfer_id": TID},
                envelope={},
                block_height=None,
            )
        )
        session.commit()


class _FakeMempool:
    def __init__(self) -> None:
        self.added: list = []

    def list_transactions(self, chain_id=None, *, limit=None):
        return []

    def add(self, tx, chain_id=None, tx_hash=None):
        self.added.append(tx_hash)
        return tx_hash


def test_redrive_mirrors_attempt_stamps_to_source_row():
    """End-to-end: a re-drive on the target store stamps BOTH rows, so a
    store-less/source-side refund gate sees the attempt."""
    bridge, eng_s, eng_t = _two_store()
    target_hash = "0x" + "cd" * 32
    _seed_dual(eng_s, eng_t, source_attempt=None, target_attempt=None)
    _rejected_release(eng_t, target_hash)
    mempool = _FakeMempool()

    with (
        patch("aitbc_chain.config.settings.block_scoped_preregistered_transactions", True),
        patch("aitbc_chain.mempool.get_mempool", lambda: mempool),
    ):
        # #5239 shape: first absence stamps, the boundary-crossing pass drives.
        _seed_chain_block(eng_t, TARGET, 100)
        bridge._finalize_confirmed_transfers(TARGET)
        assert mempool.added == []
        _seed_chain_block(eng_t, TARGET, 101)
        bridge._finalize_confirmed_transfers(TARGET)

    assert mempool.added == [target_hash]
    src = _get(eng_s)
    tgt = _get(eng_t)
    assert src.release_attempts == 1
    assert src.release_last_attempt_at is not None
    assert tgt.release_attempts == 1


def test_redrive_exhaustion_increments_counter_and_fails():
    bridge, eng_s, eng_t = _two_store()
    target_hash = "0x" + "cd" * 32
    _seed_dual(eng_s, eng_t, source_attempt=OLD, target_attempt=OLD)
    _rejected_release(eng_t, target_hash)
    with Session(eng_t) as session:
        record = session.get(CrossChainTransfer, TID)
        assert record is not None
        record.release_attempts = 5
        session.add(record)
        session.commit()

    mempool = _FakeMempool()
    with (
        patch("aitbc_chain.config.settings.block_scoped_preregistered_transactions", True),
        patch("aitbc_chain.config.settings.bridge_release_redrive_max_attempts", 5),
        patch("aitbc_chain.config.settings.bridge_release_redrive_interval_seconds", 0),
        patch("aitbc_chain.mempool.get_mempool", lambda: mempool),
    ):
        # #5239 shape: exhaustion waits on the proven absence too.
        _seed_chain_block(eng_t, TARGET, 100)
        bridge._finalize_confirmed_transfers(TARGET)
        assert _get(eng_t).status == "confirmed"
        _seed_chain_block(eng_t, TARGET, 101)
        bridge._finalize_confirmed_transfers(TARGET)

    assert mempool.added == []
    assert _get(eng_t).status == "failed"
    value = None
    for line in metrics_registry.render_prometheus().splitlines():
        if line.startswith("bridge_finalizer_release_redrive_exhausted_total "):
            value = float(line.rsplit(" ", 1)[1])
    assert value == 1.0


# --------------------------------------------------------------------------
# Startup assertion: the whole re-drive window must fit inside the age gate
# --------------------------------------------------------------------------


def _settings(**kwargs):
    from aitbc_chain.config import ChainSettings

    return ChainSettings(**kwargs)


def test_default_redrive_window_fits_refund_age():
    s = _settings(
        bridge_release_redrive_max_attempts=5,
        bridge_release_redrive_interval_seconds=300,
        bridge_monitor_interval=60,
        bridge_refund_postfinality_min_age_seconds=3600,
    )
    assert s.bridge_release_redrive_max_attempts == 5


def test_redrive_window_outliving_age_gate_refused():
    with pytest.raises(ValidationError, match="re-drive window"):
        _settings(
            bridge_release_redrive_max_attempts=20,
            bridge_release_redrive_interval_seconds=300,
            bridge_monitor_interval=60,
            bridge_refund_postfinality_min_age_seconds=3600,
        )


def test_tiny_age_gate_refused():
    with pytest.raises(ValidationError, match="re-drive window"):
        _settings(
            bridge_release_redrive_max_attempts=5,
            bridge_release_redrive_interval_seconds=300,
            bridge_monitor_interval=60,
            bridge_refund_postfinality_min_age_seconds=1000,
        )


def test_disabled_age_gate_skips_assertion():
    """min_age <= 0 disables the refund age gate entirely — nothing to fit."""
    s = _settings(
        bridge_release_redrive_max_attempts=100,
        bridge_release_redrive_interval_seconds=300,
        bridge_monitor_interval=60,
        bridge_refund_postfinality_min_age_seconds=0,
    )
    assert s.bridge_refund_postfinality_min_age_seconds == 0


# --------------------------------------------------------------------------
# #4459 rework: cross-host liveness — node-local stamps are not authority
# --------------------------------------------------------------------------
#
# The validator/auditor read: cross_chain_transfer rows and release_* stamps
# are NODE-LOCAL. Host A's re-drive never reaches host B's stores, and once
# the re-driven hash is gossip-visible every other host's finalizer returns
# before stamping its own row — so only the re-driving host carries fresh
# stamps and B's age gate counted from confirm_time alone. The refund gate
# now probes surfaces every host shares: the target chain's own tx view
# (pending/rejected = live or re-drivable) and B's own target record while
# its re-drive program is still armed.

TARGET_HASH = "0x" + "cd" * 32


class _MempoolHolding:
    """Gossip-shared mempool view: the deterministic release hash is pooled
    on TARGET — exactly what host B sees after host A's re-drive gossips."""

    def __init__(self, chain_id: str, tx_hash: str) -> None:
        self._chain_id = chain_id
        self._tx_hash = tx_hash
        self.added: list = []

    def list_transactions(self, chain_id=None, *, limit=None):
        if chain_id == self._chain_id:
            from types import SimpleNamespace

            return [SimpleNamespace(tx_hash=self._tx_hash)]
        return []

    def add(self, tx, chain_id=None, tx_hash=None):
        self.added.append(tx_hash)
        return tx_hash


def _block_scoped():
    return patch("aitbc_chain.config.settings.block_scoped_preregistered_transactions", True)


def test_refund_refused_when_foreign_redrive_pending_in_target_mempool():
    """THE auditor pin: two independent node-local stores. Host A re-drove
    (its stamps live only in A's store — invisible here); the deterministic
    hash is gossip-visible in the target mempool. Host B's refund must
    refuse even though B's own rows carry no fresh stamp."""
    bridge, eng_s, eng_t = _two_store()
    _seed_dual(eng_s, eng_t, source_attempt=None, target_attempt=None)
    mempool = _MempoolHolding(TARGET, TARGET_HASH)

    with _block_scoped(), patch("aitbc_chain.mempool.get_mempool", lambda: mempool):
        with pytest.raises(ValueError, match="live BRIDGE_RELEASE"):
            bridge.refund_transfer(TID, SENDER, chain_id=SOURCE)

    assert _get(eng_s).status == "confirmed"


def test_refund_refused_while_own_target_record_armed():
    """B's own target record is 'confirmed' with re-drive attempts remaining
    — the retry program is armed on this host, so a dead-or-pending credit
    may still return. Refuse even with an empty mempool."""
    bridge, eng_s, eng_t = _two_store()
    _seed_dual(eng_s, eng_t, source_attempt=OLD, target_attempt=OLD)
    mempool = _FakeMempool()

    with _block_scoped(), patch("aitbc_chain.mempool.get_mempool", lambda: mempool):
        with pytest.raises(ValueError, match="re-drive program is still armed"):
            bridge.refund_transfer(TID, SENDER, chain_id=SOURCE)

    assert _get(eng_s).status == "confirmed"


def test_refund_refused_on_remote_pending_verdict():
    """Store-ful host, remote target view reports the deterministic hash
    pending — cross-host evidence refuses the refund."""
    bridge, eng_s, eng_t = _two_store()
    _seed_dual(eng_s, eng_t, source_attempt=None, target_attempt=None)
    mempool = _FakeMempool()

    with (
        _block_scoped(),
        patch("aitbc_chain.mempool.get_mempool", lambda: mempool),
        patch.object(bridge, "_remote_transfer_base", lambda _t: "http://target.test"),
        patch.object(
            bridge,
            "_fetch_remote_tx",
            lambda _b, _t, _h: {"state": "pending", "tx_hash": TARGET_HASH},
        ),
    ):
        with pytest.raises(ValueError, match="live BRIDGE_RELEASE"):
            bridge.refund_transfer(TID, SENDER, chain_id=SOURCE)


def test_refund_refused_on_remote_rejected_verdict():
    """A rejected deterministic hash is re-drivable — the remote view's
    'rejected' must hold the refund just like 'pending'."""
    bridge, eng_s, eng_t = _two_store()
    _seed_dual(eng_s, eng_t, source_attempt=None, target_attempt=None)
    mempool = _FakeMempool()

    with (
        _block_scoped(),
        patch("aitbc_chain.mempool.get_mempool", lambda: mempool),
        patch.object(bridge, "_remote_transfer_base", lambda _t: "http://target.test"),
        patch.object(
            bridge,
            "_fetch_remote_tx",
            lambda _b, _t, _h: {"status": "rejected", "tx_hash": TARGET_HASH},
        ),
    ):
        with pytest.raises(ValueError, match="live BRIDGE_RELEASE"):
            bridge.refund_transfer(TID, SENDER, chain_id=SOURCE)


def test_refund_allowed_after_target_record_exhausted(monkeypatch):
    """Target record 'failed' (re-drive program exhausted on this host) +
    aged stamps + clear mempool -> the refund proceeds."""
    bridge, eng_s, eng_t = _two_store()
    _seed_dual(eng_s, eng_t, source_attempt=OLD, target_attempt=OLD)
    with Session(eng_t) as session:
        record = session.get(CrossChainTransfer, TID)
        assert record is not None
        record.status = "failed"
        record.release_attempts = 5
        session.add(record)
        session.commit()
    mempool = _FakeMempool()

    # #5008: the block-scoped refund path refuses on a keyless host by
    # design — these tests exercise a signing-capable host, so arm a
    # throwaway key the way #4037 did for the lock intake gate.
    monkeypatch.setenv("BRIDGE_RELEASE_PRIVATE_KEY", "0x" + "11" * 32)
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_release_private_key", "")
    with _block_scoped(), patch("aitbc_chain.mempool.get_mempool", lambda: mempool):
        refunded = bridge.refund_transfer(TID, SENDER, chain_id=SOURCE)

    # #5008: a block-scoped refund now waits in 'refunding' until the credit
    # seals; the seal-flip is the finalizer's pin-file coverage.
    assert refunded.status == BridgeStatus.refunding
    assert _get(eng_s).status == "refunding"


def test_refund_not_wedged_by_legacy_release_path(monkeypatch):
    """#4460 interplay: a 'legacy'-stamped target record is never re-driven,
    so attempts=0 must NOT read as an armed program — the refund proceeds
    instead of wedging behind a retry that cannot run."""
    bridge, eng_s, eng_t = _two_store()
    _seed_dual(eng_s, eng_t, source_attempt=OLD, target_attempt=OLD)
    with Session(eng_t) as session:
        record = session.get(CrossChainTransfer, TID)
        assert record is not None
        record.release_path = "legacy"
        session.add(record)
        session.commit()
    mempool = _FakeMempool()

    # #5008: the block-scoped refund path refuses on a keyless host by
    # design — these tests exercise a signing-capable host, so arm a
    # throwaway key the way #4037 did for the lock intake gate.
    monkeypatch.setenv("BRIDGE_RELEASE_PRIVATE_KEY", "0x" + "11" * 32)
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_release_private_key", "")
    with _block_scoped(), patch("aitbc_chain.mempool.get_mempool", lambda: mempool):
        refunded = bridge.refund_transfer(TID, SENDER, chain_id=SOURCE)

    assert refunded.status == BridgeStatus.refunding


def test_refund_not_wedged_by_prestamp_legacy_anchor(monkeypatch):
    """#4460 fallback: a pre-stamp row (release_path NULL) whose
    BRIDGE_RELEASE anchor persisted value=0 is the legacy signature —
    the finalizer will not re-drive it, so the armed check must skip."""
    bridge, eng_s, eng_t = _two_store()
    _seed_dual(eng_s, eng_t, source_attempt=OLD, target_attempt=OLD)
    with Session(eng_t) as session:
        session.add(
            Transaction(
                chain_id=TARGET,
                tx_hash=TARGET_HASH,
                type="BRIDGE_RELEASE",
                status="rejected",
                sender=RECIPIENT,
                recipient=SENDER,
                value=0,
                fee=0,
                nonce=0,
                payload={"transfer_id": TID},
                envelope={},
            )
        )
        session.commit()
    mempool = _FakeMempool()

    # #5008: the block-scoped refund path refuses on a keyless host by
    # design — these tests exercise a signing-capable host, so arm a
    # throwaway key the way #4037 did for the lock intake gate.
    monkeypatch.setenv("BRIDGE_RELEASE_PRIVATE_KEY", "0x" + "11" * 32)
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_release_private_key", "")
    with _block_scoped(), patch("aitbc_chain.mempool.get_mempool", lambda: mempool):
        refunded = bridge.refund_transfer(TID, SENDER, chain_id=SOURCE)

    assert refunded.status == BridgeStatus.refunding


def test_refund_refused_when_storeless_remote_unreachable():
    """Store-less host + configured remote + unreachable tx view -> the
    liveness probe cannot prove absence -> fail closed."""
    eng_s = _engine()

    def factory(chain_id: str = ""):
        if chain_id == TARGET:
            # No store for the target chain on this host — _chain_db_ready
            # must probe-unavailable, so the factory refuses outright.
            raise RuntimeError("no target store")
        return Session(eng_s)

    bridge = CrossChainBridge(factory)
    with Session(eng_s) as session:
        session.add(Account(chain_id=SOURCE, address=SENDER, balance=AMOUNT * 4, nonce=0))
        session.add(
            Transaction(
                chain_id=SOURCE,
                tx_hash=TID,
                type="BRIDGE_LOCK",
                status="sealed",
                sender=SENDER,
                recipient=RECIPIENT,
                value=AMOUNT,
                fee=0,
                nonce=0,
                payload={"transfer_id": TID},
                envelope={},
                block_height=1,
            )
        )
        session.add(
            CrossChainTransfer(
                transfer_id=TID,
                source_chain=SOURCE,
                target_chain=TARGET,
                sender=SENDER,
                recipient=RECIPIENT,
                amount=AMOUNT,
                asset="native",
                status="confirmed",
                source_tx_hash=TID,
                lock_time=OLD,
                confirm_time=OLD,
                target_tx_hash=TARGET_HASH,
            )
        )
        session.commit()

    with (
        _block_scoped(),
        patch.object(bridge, "_remote_transfer_base", lambda _t: "http://target.test"),
        patch.object(bridge, "_remote_release_verdict", lambda _t, _i: ("clear", {})),
        patch.object(bridge, "_fetch_remote_tx", lambda _b, _t, _h: None),
    ):
        with pytest.raises(ValueError, match="unreachable"):
            bridge.refund_transfer(TID, SENDER, chain_id=SOURCE)

    assert _get(eng_s).status == "confirmed"
