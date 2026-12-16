"""#4769 BRIDGE-RELEASE-NOTE-STALE-1 pins.

``release_availability`` answers a node-local question — "can *this* node's
confirm path succeed for the source chain?" — but the create endpoints
surfaced it as a property of the transfer ("will this lock be released?").
Validator sets and chain stores are per-node service state: on the A2
sandbox a follower (aitbc-test-n1) served the lock with an empty local
``bridge_validators`` table and reported ``release_available=false /
"no validator set registered"`` while the hub — which hosts both chain
stores and holds the validator sets — finalized the release.

The fix makes the verdict tri-state: a node that does not host the target
chain's store can never finalize the release (the finalizer skips it), so
its local gates are not authoritative and it reports ``(None, reason)`` —
unknown — instead of a false "never releases". Nodes that DO host the
target store keep the strict fail-closed verdicts.
"""

from __future__ import annotations

import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import pytest  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlmodel import Session, create_engine  # noqa: E402

from aitbc.bridge import ValidatorSetRegistry  # noqa: E402
from aitbc_chain.config import settings  # noqa: E402
from aitbc_chain.cross_chain.bridge_validator import BridgeValidatorMixin  # noqa: E402
from aitbc_chain.metadata import chain_metadata  # noqa: E402
from aitbc_chain.models import BridgeValidator  # noqa: E402

SRC, TGT = "aitbc-test-1", "aitbc-test-island-1"


class _Bridge(BridgeValidatorMixin):
    """Minimal bridge mixin: one shared engine, explicit hosted-chain set."""

    def __init__(self, engine, hosted_chains: set[str]):
        self._validator_registry = ValidatorSetRegistry()
        self._validator_cache_loaded: set[tuple[str, int]] = set()
        self._engine = engine
        self._hosted = hosted_chains

    @contextmanager
    def _session_for(self, chain_id: str = ""):
        with Session(self._engine) as session:
            yield session

    def _chain_db_ready(self, chain_id: str) -> bool:
        return chain_id in self._hosted


@pytest.fixture
def engine():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    chain_metadata.create_all(eng)
    yield eng
    chain_metadata.drop_all(eng)


def _add_validators(engine, chain_id: str, count: int, epoch: int = 1) -> None:
    with Session(engine) as session:
        for i in range(count):
            session.add(
                BridgeValidator(
                    chain_id=chain_id,
                    address=f"0xval{i:040x}",
                    public_key=f"0xpub{i}",
                    epoch=epoch,
                    is_active=True,
                    registered_at=datetime.now(UTC),
                )
            )
        session.commit()


def test_no_target_store_reports_unknown_not_false(engine):
    """The sandbox shape: source-only follower, empty validator registry.

    The node cannot finalize (no target store) and holds no validator set —
    the honest answer is unknown, not 'no validator set registered'.
    """
    bridge = _Bridge(engine, hosted_chains={SRC})
    available, reason = bridge.release_availability(SRC, TGT)
    assert available is None
    assert reason is not None
    assert TGT in reason
    assert "no validator set" not in reason


def test_no_target_store_ignores_local_validator_set(engine):
    """Even with a local validator set, a node that cannot finalize cannot
    attest — the verdict stays unknown rather than borrowing local state."""
    _add_validators(engine, SRC, 3)
    bridge = _Bridge(engine, hosted_chains={SRC})
    available, reason = bridge.release_availability(SRC, TGT)
    assert available is None
    assert reason is not None


def test_hosting_both_stores_no_vset_fails_closed(engine):
    """A node that hosts both stores could be the confirmer — a missing
    validator set there still means its confirm would fail closed."""
    bridge = _Bridge(engine, hosted_chains={SRC, TGT})
    available, reason = bridge.release_availability(SRC, TGT)
    assert available is False
    assert reason == f"no validator set registered for source chain {SRC}"


def test_hosting_both_below_threshold_fails_closed(engine, monkeypatch):
    monkeypatch.setattr(settings, "bridge_multisig_enabled", True)
    monkeypatch.setattr(settings, "bridge_multisig_threshold", 3)
    _add_validators(engine, SRC, 1)
    bridge = _Bridge(engine, hosted_chains={SRC, TGT})
    available, reason = bridge.release_availability(SRC, TGT)
    assert available is False
    assert reason is not None and "below required threshold" in reason


def test_hosting_both_adequate_vset_available(engine, monkeypatch):
    monkeypatch.setattr(settings, "bridge_multisig_enabled", True)
    monkeypatch.setattr(settings, "bridge_multisig_threshold", 2)
    _add_validators(engine, SRC, 3)
    bridge = _Bridge(engine, hosted_chains={SRC, TGT})
    available, reason = bridge.release_availability(SRC, TGT)
    assert available is True
    assert reason is None


def test_release_disabled_still_false(engine, monkeypatch):
    """The global release fence is unchanged — disabled means False even
    on a node that could finalize."""
    monkeypatch.setattr(settings, "escrow_enabled", False)
    monkeypatch.setattr(settings, "bridge_release_enabled", False)
    bridge = _Bridge(engine, hosted_chains={SRC, TGT})
    available, reason = bridge.release_availability(SRC, TGT)
    assert available is False
    assert "release path disabled" in (reason or "")


def test_target_chain_none_keeps_legacy_verdict(engine):
    """Callers that do not pass a target chain get the pre-#4769 strict
    answer — no topology check, missing set still reads as unavailable."""
    bridge = _Bridge(engine, hosted_chains={SRC})
    available, reason = bridge.release_availability(SRC)
    assert available is False
    assert reason == f"no validator set registered for source chain {SRC}"
