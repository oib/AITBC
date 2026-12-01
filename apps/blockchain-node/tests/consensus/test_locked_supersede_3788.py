"""#3788 — a locked NEW_VIEW supersedes a same-view fresh-hash pin.

Live deadlock (bc-2 seq 43044, view 300+): the first proposal of a view
races ahead of the locked NEW_VIEW and pins a fresh hash via
``_emitted_preprepare`` (#2281). Every retry then offers the locked
reproposal — the only hash the permit can accept — and the substitution
discards it, re-emitting the unprepareable fresh hash forever
(``locked_hash_mismatch`` every round).

The pin may only hold a hash the view can still decide: when the offered
(hash, body) is the locked reproposal, it supersedes the stale pin.
"""

from __future__ import annotations

import pytest
from aitbc_chain.config import settings

from .test_locked_cross_author_2171 import (  # noqa: F401
    AUTHOR,
    PROPOSER,
    SEQ,
    VIEW,
    _free_nv,
    _locked_nv,
    _proposer_engine,
    _real_body,
)
from .test_pbft_view_change_2005 import (  # noqa: F401
    HA,
    HB,
    HC,
    _fresh_chain,  # fixture
    _proposal_body,
)

pytestmark = pytest.mark.usefixtures("_fresh_chain")


@pytest.fixture
def body(_fresh_chain):  # noqa: F811
    """The author's real locked body; ``body["hash"]`` is the locked hash."""
    return _real_body(AUTHOR)


@pytest.fixture
def vc_armed(monkeypatch):
    monkeypatch.setattr(settings, "pbft_view_change_height", 0)


@pytest.fixture
def armed(vc_armed, monkeypatch):
    monkeypatch.setattr(settings, "pbft_locked_cross_author_height", 0)


async def _emit(pbft, block_hash, payload):
    return await pbft.pre_prepare_phase(PROPOSER, block_hash, SEQ, VIEW, block_payload=payload)


@pytest.mark.asyncio
async def test_locked_reproposal_supersedes_fresh_pin(armed, body):
    """Headline: fresh hash pinned first, locked reproposal offered on retry
    MUST replace it — the pinned hash can never gather prepares."""
    _c, pbft = _proposer_engine(body)
    await _locked_nv(pbft, body["hash"])

    # First emission raced ahead: a fresh hash, before/without the lock.
    assert await _emit(pbft, HB, _proposal_body(PROPOSER, HB))
    key = f"{SEQ}:{VIEW}"
    assert pbft.state.pre_prepare_messages[key].block_hash == HB

    # Retry offers the locked reproposal (what propose_and_wait swaps in).
    assert await _emit(pbft, body["hash"], body)
    assert pbft.state.pre_prepare_messages[key].block_hash == body["hash"]
    assert pbft._emitted_preprepare[(SEQ, VIEW)][0] == body["hash"]


@pytest.mark.asyncio
async def test_non_locked_retry_still_reuses_emission(armed, body):
    """Guard: #2281 holds — a retry that is NOT the locked hash still pins
    the first emission even while a locked NEW_VIEW exists."""
    _c, pbft = _proposer_engine(body)
    await _locked_nv(pbft, body["hash"])

    assert await _emit(pbft, HB, _proposal_body(PROPOSER, HB))
    key = f"{SEQ}:{VIEW}"
    # A third fresh hash is not the locked reproposal — first emission wins.
    assert await _emit(pbft, HC, _proposal_body(PROPOSER, HC))
    assert pbft.state.pre_prepare_messages[key].block_hash == HB


@pytest.mark.asyncio
async def test_free_selection_keeps_reuse(armed, body):
    """Guard: a free NEW_VIEW locks nothing — same-view reuse is unchanged."""
    _c, pbft = _proposer_engine(body)
    await _free_nv(pbft)

    assert await _emit(pbft, HB, _proposal_body(PROPOSER, HB))
    key = f"{SEQ}:{VIEW}"
    assert await _emit(pbft, HC, _proposal_body(PROPOSER, HC))
    assert pbft.state.pre_prepare_messages[key].block_hash == HB


@pytest.mark.asyncio
async def test_locked_hash_emitted_first_stays(armed, body):
    """Guard: when the first emission already IS the locked hash, retries
    offering it again are a no-op — no supersede, no flip."""
    _c, pbft = _proposer_engine(body)
    await _locked_nv(pbft, body["hash"])

    assert await _emit(pbft, body["hash"], body)
    key = f"{SEQ}:{VIEW}"
    assert pbft.state.pre_prepare_messages[key].block_hash == body["hash"]
    assert await _emit(pbft, body["hash"], body)
    assert pbft.state.pre_prepare_messages[key].block_hash == body["hash"]


@pytest.mark.asyncio
async def test_own_commit_lock_supersedes_without_cross_author(vc_armed, monkeypatch):
    """The own-commit-lock path (cross-author unarmed): a node holding the
    durable lock for the height treats it as the view's locked hash."""
    monkeypatch.setattr(settings, "pbft_locked_cross_author_height", None)
    own = _real_body(PROPOSER)
    _c, pbft = _proposer_engine(own)
    rec = _c._pbft_vc_record(SEQ)
    rec["commit_lock"] = {"view": 0, "block_hash": own["hash"], "commit": {}, "proof": []}
    assert _c._pbft_safety_persist()

    assert await _emit(pbft, HB, _proposal_body(PROPOSER, HB))
    key = f"{SEQ}:{VIEW}"
    assert await _emit(pbft, own["hash"], own)
    assert pbft.state.pre_prepare_messages[key].block_hash == own["hash"]
