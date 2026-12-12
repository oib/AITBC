"""#4595 pins — deliberately unfollowed chains skip the finalizer probe quietly.

Fleet shape: ``BRIDGE_SUPPORTED_CHAINS`` is network topology (verification
is network-wide), so hub/node2 list bc-2-island-1 although only hub1/node1
host its db. Every RPC process restart logged a missing-store INFO for a
chain absent *by design* — logcheck noise training operators to ignore the
warning that matters when a store is genuinely missing. The
``bridge_unfollowed_chains`` knob declares the deliberate posture; listed
chains skip the probe at DEBUG, unlisted chains keep the full behaviour.
"""

from __future__ import annotations

import logging

import pytest

from aitbc_chain.cross_chain.bridge_transfer_finalizer import (
    BridgeTransferFinalizerMixin,
)


class _Harness(BridgeTransferFinalizerMixin):
    """The mixin with no app machinery — the unfollowed path must never
    touch ``_session_for`` at all, so it explodes on any probe attempt."""

    def _session_for(self, chain_id):  # pragma: no cover - must not run
        raise AssertionError(f"probe attempted for {chain_id}")


@pytest.fixture
def harness():
    return _Harness()


def test_unfollowed_chain_skips_probe_and_returns_false(harness, monkeypatch):
    """The declared-absent chain never even probes the store — the
    exploding _session_for proves it — and reports unavailable."""
    from aitbc_chain.config import settings

    monkeypatch.setattr(settings, "bridge_unfollowed_chains", "bc-2-island-1", raising=False)
    assert harness._chain_db_ready("bc-2-island-1") is False


def test_unfollowed_chain_logs_at_debug_not_info(harness, monkeypatch, caplog):
    """Noise discipline: the deliberate skip is DEBUG-only — nothing at
    INFO or above reaches the journal for a configured absence."""
    from aitbc_chain.config import settings

    monkeypatch.setattr(settings, "bridge_unfollowed_chains", "bc-2-island-1", raising=False)
    with caplog.at_level(logging.DEBUG):
        harness._chain_db_ready("bc-2-island-1")
    loud = [r for r in caplog.records if r.levelno >= logging.INFO and "bc-2-island-1" in r.getMessage()]
    assert loud == [], f"unfollowed chain logged above DEBUG: {[r.getMessage() for r in loud]}"


def test_unlisted_chain_still_probes(harness, monkeypatch):
    """Posture is per-chain: a chain NOT in the unfollowed list keeps the
    existing probe behaviour — here the exploding harness proves the probe
    really runs."""
    from aitbc_chain.config import settings

    monkeypatch.setattr(settings, "bridge_unfollowed_chains", "bc-2-island-1", raising=False)
    with pytest.raises(AssertionError, match="probe attempted"):
        harness._chain_db_ready("bc-2")


def test_empty_knob_preserves_existing_behaviour(harness, monkeypatch):
    """Default posture is unchanged: no knob, every chain probes."""
    from aitbc_chain.config import settings

    monkeypatch.setattr(settings, "bridge_unfollowed_chains", "", raising=False)
    with pytest.raises(AssertionError, match="probe attempted"):
        harness._chain_db_ready("bc-2-island-1")


def test_knob_parsing_tolerates_whitespace_and_empty_entries(harness, monkeypatch):
    """Env-file reality: spaces around commas, trailing commas."""
    from aitbc_chain.config import settings

    monkeypatch.setattr(settings, "bridge_unfollowed_chains", " bc-2-island-1 ,,", raising=False)
    assert harness._chain_db_ready("bc-2-island-1") is False
