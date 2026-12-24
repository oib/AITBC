"""AUDIT-BN-SESSION-LIMIT-BYPASS-1 (#5249) — v49 same-owner session activation.

Pre-rung the spender picked which session counted and only that one's limit
applied, so whoever held the agent key could accept a second, unlimited
session — a stranger's grant or even a self-grant — next to the owner's and
walk past the cap entirely (the audit reproduced 500,000,000 units spent
against a 1,000,000 daily cap). The operator ruled 24 Dec: while an agent has
an active session, only sessions granted by the same owner can become active;
the check sits at the ACCEPT (never the grant); the oldest active session
decides ties.

Pin map — the operator's six cases verbatim, plus the done-when extras:
  p1  case 1: stranger grants big session, agent accepts — REFUSED post-rung
  p2  case 2: agent grants itself and accepts — REFUSED post-rung
  p3  case 3: stranger's grant waits, owner's activates, then the stranger's
      accept — REFUSED (the ordering case only the accept-time check catches)
  p4  case 4: the owner adds a second, bigger session — WORKS (control)
  p5  case 5: owner revokes, a new owner grants — WORKS (control)
  p6  case 6: owner's session expired, a new owner grants — WORKS (control)
  p7  same block, both accepts: the first counts, the second refuses
  p8  pre-rung replay byte-identical: at v46/47/48 the stranger's accept still
      activates (the bypass lives there — that is what the rung is for)
  p9  decider tie-break: two active sessions created in one block resolve by
      session id canonically
  p10 multi-owner legacy at rung start: several owners already active — the
      oldest decides (operator's transition rule)
"""

from __future__ import annotations

import hashlib

import pytest
from sqlmodel import Session, create_engine

from aitbc_chain.base_models import Account
from aitbc_chain.config import settings
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.state.state_transition import StateTransition

from .test_apply_parity import (
    CHAIN,
    PROVIDER,
    BUYER,
    BUYER_KEY,
    PROVIDER_KEY,
    OTHER_KEY,
    AUTH_KEY,
    _attach_sender_sig,
    _tx,
    derive_ethereum_address,
)


def _signed(tx_type, signer_key, payload, nonce=0, value=0, sender=None, recipient=None):
    # same construction as the v46 consent suite — the shared apply-parity harness
    tx = _tx(sender or OWNER, recipient or STRANGER, value, tx_type, payload or {})
    tx["nonce"] = nonce
    return _attach_sender_sig(tx, signer_key)


OWNER = BUYER
AGENT = PROVIDER
OWNER_KEY = BUYER_KEY
AGENT_KEY = PROVIDER_KEY
STRANGER = derive_ethereum_address(OTHER_KEY)
STRANGER_KEY = OTHER_KEY
THIRD = derive_ethereum_address(AUTH_KEY)
THIRD_KEY = AUTH_KEY

V46_ACTIVATION = 200  # patched v46 height — consent machinery live above it
V49_ACTIVATION = 400  # patched v49 height — the same-owner rule live above it
GRANT_H = 300  # grants land post-v46 (consent required, no grandfathering)
ACCEPT_H = 450  # accepts evaluated post-v49
V49 = 49
V46 = 46


def _chain_nonce(session, sender: str) -> int:
    """The sender's nonce read back from chain state — self-correcting by
    construction: a refused transaction never consumes its nonce, so any
    counter the harness keeps would drift exactly on the rows this suite
    exercises (the first draft's hand-assigned nonces silently voided every
    lifecycle write — grants "applied" as fee-bearing transfers, the session
    rows never wrote)."""
    account = session.get(Account, (CHAIN, sender))
    return account.nonce if account is not None else 0


@pytest.fixture(autouse=True)
def _rungs():
    # same patching discipline as the v46 suite: silent no-op pre-fix,
    # restore-never-delete teardown.
    object.__setattr__(settings, "state_transition_v46_height", V46_ACTIVATION)
    object.__setattr__(settings, "state_transition_v49_height", V49_ACTIVATION)
    yield
    object.__setattr__(settings, "state_transition_v46_height", None)
    object.__setattr__(settings, "state_transition_v49_height", None)


def _engine(tmp_path, name="same-owner-v49.db"):
    engine = create_engine(f"sqlite:///{tmp_path / name}", echo=False)
    chain_metadata.create_all(engine)
    return engine


def _seed(session):
    for addr in (OWNER, AGENT, STRANGER, THIRD):
        session.add(Account(chain_id=CHAIN, address=addr, balance=10**12, nonce=0))
    session.commit()


def _h(*parts):
    return "0x" + hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()


def _grant(
    session, st, *, session_id, key, sender, agent=AGENT, cap=10**6, nonce=0, version=V49, height=GRANT_H, expires=None
):
    payload = {
        "session_id": session_id,
        "agent_id": "agent-x",
        "agent_address": agent,
        "daily_cap": cap,
        "ops": ["wallet.execute"],
    }
    if expires is not None:
        payload["expires_at_height"] = expires
    nonce = _chain_nonce(session, sender)
    return st.apply_transaction(
        session,
        CHAIN,
        _signed("AGENT_SESSION_GRANT", key, payload, nonce, sender=sender),
        _h("grant-5249", session_id, nonce, agent),
        block_version=version,
        block_height=height,
    )


def _accept(session, st, *, session_id, nonce=0, version=V49, height=ACCEPT_H):
    nonce = _chain_nonce(session, AGENT)
    return st.apply_transaction(
        session,
        CHAIN,
        _signed("AGENT_SESSION_ACCEPT", AGENT_KEY, {"session_id": session_id}, nonce, sender=AGENT),
        _h("accept-5249", session_id, nonce),
        block_version=version,
        block_height=height,
    )


def _revoke(session, st, *, session_id, key=OWNER_KEY, sender=OWNER, nonce=0, version=V49, height=ACCEPT_H):
    nonce = _chain_nonce(session, sender)
    return st.apply_transaction(
        session,
        CHAIN,
        _signed("AGENT_SESSION_REVOKE", key, {"session_id": session_id}, nonce, sender=sender),
        _h("revoke-5249", session_id, nonce),
        block_version=version,
        block_height=height,
    )


def _status(session, chain_id, session_id):
    from aitbc_chain.base_models import AgentSpendActivation, AgentSpendSession

    row = session.get(AgentSpendSession, (chain_id, session_id))
    active = session.get(AgentSpendActivation, (chain_id, session_id)) is not None
    return row, active


def _owner_session_active(session, st, *, session_id="sess-owner", height=GRANT_H):
    """Seed shape shared by every case: the owner's session granted and
    accepted — active — before the test's own steps begin."""
    _grant(session, st, session_id=session_id, key=OWNER_KEY, sender=OWNER, nonce=0, height=height)
    _accept(session, st, session_id=session_id, nonce=0, height=height + 1)


def test_p1_stranger_grant_accept_refused(tmp_path):
    """case 1: a stranger grants a big session, the agent accepts — refused."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        _owner_session_active(session, st)
        _grant(session, st, session_id="sess-stranger", key=STRANGER_KEY, sender=STRANGER, cap=10**12, nonce=1)
        ok, err = _accept(session, st, session_id="sess-stranger", nonce=1)
        assert ok is False, "stranger's accept must refuse post-rung"
        assert "different owner" in (err or "")
        _, active = _status(session, CHAIN, "sess-stranger")
        assert not active


def test_p2_self_grant_accept_refused(tmp_path):
    """case 2: the agent grants itself a session and accepts — refused; one
    stolen key is enough pre-rung, so this case is the cap's raison d'être."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        _owner_session_active(session, st)
        _grant(session, st, session_id="sess-self", key=AGENT_KEY, sender=AGENT, cap=10**12, nonce=1)
        ok, err = _accept(session, st, session_id="sess-self", nonce=1)
        assert ok is False, "self-grant accept must refuse post-rung"
        assert "different owner" in (err or "")


def test_p3_waiting_stranger_grant_refused_after_owner_activates(tmp_path):
    """case 3 — the ordering only an accept-time check catches: the stranger's
    grant lands FIRST and waits; the owner's session then becomes active; the
    agent's late accept of the stranger's grant must now refuse."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        # stranger grants first — inert while unaccepted, exactly as ruled
        _grant(session, st, session_id="sess-stranger", key=STRANGER_KEY, sender=STRANGER, cap=10**12, nonce=0)
        # owner's session becomes active afterwards
        _owner_session_active(session, st, height=GRANT_H + 5)
        # the agent now accepts the waiting stranger grant
        ok, err = _accept(session, st, session_id="sess-stranger", nonce=1)
        assert ok is False, "waiting stranger accept must refuse"
        assert "different owner" in (err or "")


def test_p4_owner_second_session_works(tmp_path):
    """case 4 (control): the owner adds a second, bigger session — activates."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        _owner_session_active(session, st)
        _grant(session, st, session_id="sess-owner-2", key=OWNER_KEY, sender=OWNER, cap=10**12, nonce=1)
        ok, err = _accept(session, st, session_id="sess-owner-2", nonce=1)
        assert ok is True, f"same-owner accept must pass: {err}"
        _, active = _status(session, CHAIN, "sess-owner-2")
        assert active


def test_p5_new_owner_after_revoke_works(tmp_path):
    """case 5 (control): the owner revokes, then a new owner's session
    activates — no active session remains, so the constraint is vacuous."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        _owner_session_active(session, st)
        _revoke(session, st, session_id="sess-owner", nonce=2)
        _grant(session, st, session_id="sess-new-owner", key=THIRD_KEY, sender=THIRD, cap=10**12, nonce=1)
        ok, err = _accept(session, st, session_id="sess-new-owner", nonce=1)
        assert ok is True, f"post-revoke accept must pass: {err}"


def test_p6_new_owner_after_expiry_works(tmp_path):
    """case 6 (control): the owner's session expired, then a new owner's
    session activates."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        # owner session expiring before ACCEPT_H
        _grant(session, st, session_id="sess-owner", key=OWNER_KEY, sender=OWNER, nonce=0, expires=ACCEPT_H - 5)
        _accept(session, st, session_id="sess-owner", nonce=0, height=GRANT_H + 1)
        # at ACCEPT_H the owner session is expired (ACCEPT_H >= expires)
        _grant(session, st, session_id="sess-new-owner", key=THIRD_KEY, sender=THIRD, cap=10**12, nonce=1)
        ok, err = _accept(session, st, session_id="sess-new-owner", nonce=1)
        assert ok is True, f"post-expiry accept must pass: {err}"


def test_p7_same_block_first_accept_counts(tmp_path):
    """done-when: both accepts in one block — owner's and stranger's — the
    first one counts, the second refuses. Applies in both orders: whoever
    activates first becomes the decider."""
    for first, second in (("sess-owner", "sess-stranger"), ("sess-stranger", "sess-owner")):
        st = StateTransition()
        with Session(_engine(tmp_path, f"sb-{first}.db")) as session:
            _seed(session)
            # neither session active yet: both grants wait
            _grant(session, st, session_id="sess-owner", key=OWNER_KEY, sender=OWNER, nonce=0)
            _grant(session, st, session_id="sess-stranger", key=STRANGER_KEY, sender=STRANGER, cap=10**12, nonce=1)
            # same height = same block; sequential apply is the canonical order
            ok_first, err_first = _accept(session, st, session_id=first, nonce=0, height=ACCEPT_H)
            ok_second, err_second = _accept(session, st, session_id=second, nonce=1, height=ACCEPT_H)
            assert ok_first is True, f"{first} first must pass: {err_first}"
            assert ok_second is False, f"{second} second must refuse"
            assert "different owner" in (err_second or "")


def test_p8_pre_rung_bypass_still_replays(tmp_path):
    """pre-rung replay byte-identical: at v46–v48 the stranger's accept still
    activates — the bypass is the pre-rung truth and must not retrochange."""
    for version in (V46, 47, 48):
        st = StateTransition()
        with Session(_engine(tmp_path, f"pre-v{version}.db")) as session:
            _seed(session)
            _owner_session_active(session, st, height=GRANT_H)
            _grant(session, st, session_id="sess-stranger", key=STRANGER_KEY, sender=STRANGER, cap=10**12, nonce=1)
            ok, err = _accept(session, st, session_id="sess-stranger", nonce=1, version=version)
            assert ok is True, f"pre-rung v{version} must replay the bypass byte-identical: {err}"


def test_p9_decider_tie_break_canonical(tmp_path):
    """two active same-height sessions of DIFFERENT owners can only exist from
    pre-rung history; the decider tie-break (created height, then session id)
    must be canonical so every node refuses/allows identically."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        # pre-rung history: both owners' sessions activated at v46 in one block
        _grant(session, st, session_id="sess-aaa", key=OWNER_KEY, sender=OWNER, nonce=0, version=V46)
        _grant(session, st, session_id="sess-bbb", key=THIRD_KEY, sender=THIRD, nonce=1, version=V46)
        _accept(session, st, session_id="sess-aaa", nonce=0, version=V46, height=GRANT_H + 1)
        _accept(session, st, session_id="sess-bbb", nonce=1, version=V46, height=GRANT_H + 1)
        # post-rung: a new grant from THIRD — the decider is sess-aaa (same
        # created height, lower session id), whose owner is OWNER — refused
        _grant(session, st, session_id="sess-third-2", key=THIRD_KEY, sender=THIRD, nonce=2)
        ok, _err = _accept(session, st, session_id="sess-third-2", nonce=2)
        assert ok is False, "decider tie-break must pick sess-aaa (owner)"
        # and a new grant from OWNER passes — proving the tie-break direction
        _grant(session, st, session_id="sess-owner-2", key=OWNER_KEY, sender=OWNER, nonce=3)
        ok2, err2 = _accept(session, st, session_id="sess-owner-2", nonce=3)
        assert ok2 is True, f"owner-matching accept must pass: {err2}"


def test_p10_multi_owner_legacy_oldest_decides(tmp_path):
    """operator's transition rule: active sessions of several owners already
    exist when the rule starts — the OLDEST (by created height) decides."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        # pre-rung: owner's session created earlier, third's later — both active
        _grant(session, st, session_id="sess-owner", key=OWNER_KEY, sender=OWNER, nonce=0, version=V46, height=GRANT_H)
        _accept(session, st, session_id="sess-owner", nonce=0, version=V46, height=GRANT_H + 1)
        _grant(session, st, session_id="sess-third", key=THIRD_KEY, sender=THIRD, nonce=1, version=V46, height=GRANT_H + 10)
        _accept(session, st, session_id="sess-third", nonce=1, version=V46, height=GRANT_H + 11)
        # post-rung: THIRD's new session must refuse (the older owner decides)
        _grant(session, st, session_id="sess-third-2", key=THIRD_KEY, sender=THIRD, nonce=2)
        ok, _err = _accept(session, st, session_id="sess-third-2", nonce=2)
        assert ok is False, "younger owner's accept must refuse"
        # OWNER's new session passes
        _grant(session, st, session_id="sess-owner-2", key=OWNER_KEY, sender=OWNER, nonce=3)
        ok2, err2 = _accept(session, st, session_id="sess-owner-2", nonce=3)
        assert ok2 is True, f"oldest-owner accept must pass: {err2}"
