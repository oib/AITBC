"""#5167/#5169 pin: v46 agent-session consent-binding + owner-only revoke.

#5167 (AUDIT-CHAIN-AGENTSESCROW-1): a stranger's AGENT_SESSION_GRANT naming a
keyless protocol escrow address binds it — binding is unrevoked-only, expiry
is checked at spend time not binding time, and keyless victims can never sign
the revoke that frees them. All protocol payouts (STAKE_RELEASE / BOUNTY_PAYOUT
/ …) die behind the squatter's cap semantics.

#5169 (AUDIT-CHAIN-AGENTSELFREVOKE-1): the agent self-revoke — a deliberate
anti-squatting mitigation from #1142 — lets a stolen or misbehaving agent key
lift its own cap, the cap's raison d'être.

The coupled v46 fix (one approved plan, mirrored on both rows):

* consent-binding — GRANT creates a *pending* session; the binding activates
  only when the named agent signs AGENT_SESSION_ACCEPT;
* owner-only revoke post-rung (safe because consent kills squatting);
* consensus-known keyless escrow addresses excluded from grants outright;
* expiry ends the binding, not just the usability;
* pre-existing sessions grandfathered as active (5 test grants in all of
  chain history).

Pin classes:
  A. consent lifecycle semantics (post-rung)
  B. the #5167 squatting class-kill + escrow exclusion
  C. the #5169 owner-only revoke
  D. grandfathering of pre-rung sessions
  E. pre-rung legacy byte-identical replay
"""

import hashlib

import pytest
from sqlmodel import Session, create_engine

from aitbc_chain.base_models import Account, AgentSpendSession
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

OWNER = BUYER
AGENT = PROVIDER
VICTIM = derive_ethereum_address(OTHER_KEY)
STRANGER = derive_ethereum_address(AUTH_KEY)
OWNER_KEY = BUYER_KEY
AGENT_KEY = PROVIDER_KEY
VICTIM_KEY = OTHER_KEY
STRANGER_KEY = AUTH_KEY

PRE = 45  # highest pre-rung version — legacy agent-spend semantics
POST = 46  # the consent rung
ACTIVATION = 200  # patched v46 activation height
GRANT_H = 100  # height the tests seed grants at (pre-activation when needed)
LATE_H = 300  # post-activation height for post-rung reads

STAKE_ESCROW = "0x52917d68ae08046c8CC90E7f0cD158Bf182b0249"
BOUNTY_ESCROW = "0xca3DE80a4E5f2F6784a5ca3D66F61350A5d71641"
HTLC_ESCROW = "0xEFe92E1E02046855CbE561B2c9f3B5c1e266EFd1"
BOND_ESCROW = "0x73C3B1E1762f5CFbFDF6A5181a09399C4b37C411"


@pytest.fixture(autouse=True)
def _rung():
    # object.__setattr__ bypasses pydantic's field validation so the patch is a
    # silent no-op pre-fix (the knob does not exist yet) and a real override
    # post-fix — the pre-fix split measurement stays behavioral. The teardown
    # must restore the default, never delete: pydantic v2 keeps field values
    # in the instance dict, and a deleted entry raises AttributeError for
    # every later reader in the session (the consensus-digest suite included).
    object.__setattr__(settings, "state_transition_v46_height", ACTIVATION)
    yield
    object.__setattr__(settings, "state_transition_v46_height", None)


def _engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'consent-v46.db'}", echo=False)
    chain_metadata.create_all(engine)
    return engine


def _seed(session):
    for addr in (OWNER, AGENT, VICTIM, STRANGER):
        session.add(Account(chain_id=CHAIN, address=addr, balance=10**12, nonce=0))
    session.commit()


def _h(*parts):
    return "0x" + hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()


def _signed(tx_type, signer_key, payload, nonce=0, value=0, sender=None, recipient=None):
    tx = _tx(sender or OWNER, recipient or STRANGER, value, tx_type, payload or {})
    tx["nonce"] = nonce
    return _attach_sender_sig(tx, signer_key)


def _grant(
    session,
    st,
    *,
    session_id="sess-1",
    cap=10**9,
    agent=AGENT,
    nonce=0,
    expires=None,
    key=OWNER_KEY,
    sender=None,
    version=POST,
    height=GRANT_H,
):
    payload = {
        "session_id": session_id,
        "agent_id": "agent-x",
        "agent_address": agent,
        "daily_cap": cap,
        "ops": ["wallet.execute", "escrow.fund"],
    }
    if expires is not None:
        payload["expires_at_height"] = expires
    return st.apply_transaction(
        session,
        CHAIN,
        _signed("AGENT_SESSION_GRANT", key, payload, nonce, sender=sender or OWNER),
        _h("grant", session_id, nonce, agent),
        block_version=version,
        block_height=height,
    )


def _accept(session, st, *, session_id="sess-1", key=AGENT_KEY, sender=None, nonce=0, version=POST, height=LATE_H):
    return st.apply_transaction(
        session,
        CHAIN,
        _signed("AGENT_SESSION_ACCEPT", key, {"session_id": session_id}, nonce, sender=sender or AGENT),
        _h("accept", session_id, nonce),
        block_version=version,
        block_height=height,
    )


def _revoke(session, st, *, session_id="sess-1", key=OWNER_KEY, sender=None, nonce=1, version=POST, height=LATE_H):
    return st.apply_transaction(
        session,
        CHAIN,
        _signed("AGENT_SESSION_REVOKE", key, {"session_id": session_id}, nonce, sender=sender or OWNER),
        _h("revoke", session_id, nonce),
        block_version=version,
        block_height=height,
    )


def _transfer(session, st, *, key, sender, nonce, value=100, payload=None, version=POST, height=LATE_H, tag=None):
    return st.apply_transaction(
        session,
        CHAIN,
        _signed("TRANSFER", key, payload or {}, nonce=nonce, value=value, sender=sender, recipient=STRANGER),
        _h("xfer", sender, nonce, value, tag),
        block_version=version,
        block_height=height,
    )


# ---- A. consent lifecycle -------------------------------------------------


def test_a1_pending_grant_does_not_bind(tmp_path):
    """Post-rung a GRANT leaves the agent unbound until it accepts: the agent's
    transfer without any session_id applies."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, height=LATE_H)
        assert ok is True, err
        ok, err = _transfer(session, st, key=AGENT_KEY, sender=AGENT, nonce=0)
        assert ok is True, f"pending grant must not bind the agent: {err}"


def test_a2_accept_activates_binding(tmp_path):
    """After the agent signs ACCEPT, transfers without a session_id are refused
    and a session-named transfer within cap applies."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, height=LATE_H)
        assert ok is True, err
        ok, err = _accept(session, st)
        assert ok is True, f"agent accept must apply post-rung: {err}"
        ok, err = _transfer(session, st, key=AGENT_KEY, sender=AGENT, nonce=1)
        assert ok is False, "active session must bind: sessionless transfer must refuse"
        ok, err = _transfer(
            session,
            st,
            key=AGENT_KEY,
            sender=AGENT,
            nonce=1,
            payload={"session_id": "sess-1"},
            tag="bound",
        )
        assert ok is True, f"session-named in-cap transfer must apply: {err}"


def test_a3_accept_by_stranger_refused(tmp_path):
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, height=LATE_H)
        assert ok is True, err
        ok, err = _accept(session, st, key=STRANGER_KEY, sender=STRANGER)
        assert ok is False, "a stranger's ACCEPT must be refused"
        assert err, "refusal must carry a reason"


def test_a4_accept_by_owner_refused(tmp_path):
    """Only the named agent consents — the owner cannot activate its own grant."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, height=LATE_H)
        assert ok is True, err
        ok, err = _accept(session, st, key=OWNER_KEY, sender=OWNER, nonce=1)
        assert ok is False, "the owner's ACCEPT must be refused"


def test_a5_accept_revoked_session_refused(tmp_path):
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, height=LATE_H)
        assert ok is True, err
        ok, err = _revoke(session, st)
        assert ok is True, err
        ok, err = _accept(session, st)
        assert ok is False, "ACCEPT on a revoked session must refuse"


def test_a6_double_accept_refused(tmp_path):
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, height=LATE_H)
        assert ok is True, err
        ok, err = _accept(session, st)
        assert ok is True, err
        ok, err = _accept(session, st, nonce=1)
        assert ok is False, "a second ACCEPT must refuse — the session is already active"


def test_a7_accept_expired_session_refused(tmp_path):
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, expires=LATE_H, height=LATE_H)
        # expiry == current height means the grant is already useless — the
        # grant itself may still land (it is inert noise), but ACCEPT of a
        # session whose expiry has passed must refuse.
        ok, err = _accept(session, st, height=LATE_H + 1)
        assert ok is False, "ACCEPT of an expired session must refuse"


def test_a8_accept_unknown_session_refused(tmp_path):
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _accept(session, st, session_id="never-granted")
        assert ok is False, "ACCEPT naming an unknown session must refuse"


def test_a9_end_to_end_consent_flow_caps_enforced(tmp_path):
    """The v21 enforcements survive consent: once active, the cap and op rules
    charge and refuse exactly as before."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, cap=150, height=LATE_H)
        assert ok is True, err
        ok, err = _accept(session, st)
        assert ok is True, err
        ok, err = _transfer(
            session,
            st,
            key=AGENT_KEY,
            sender=AGENT,
            nonce=1,
            value=100,
            payload={"session_id": "sess-1"},
            tag="in",
        )
        assert ok is True, f"in-cap spend must apply: {err}"
        ok, err = _transfer(
            session,
            st,
            key=AGENT_KEY,
            sender=AGENT,
            nonce=2,
            value=100,
            payload={"session_id": "sess-1"},
            tag="over",
        )
        assert ok is False, "over-cap spend must refuse once the session is active"


def test_a10_spend_naming_pending_session_refused(tmp_path):
    """Consent is not just binding-side: a spend that names a *pending*
    session refuses until the agent accepts — the cap cannot be charged
    against a session nobody consented to."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, height=LATE_H)
        assert ok is True, err
        ok, err = _transfer(
            session,
            st,
            key=AGENT_KEY,
            sender=AGENT,
            nonce=0,
            payload={"session_id": "sess-1"},
            tag="pending",
        )
        assert ok is False, "spend naming a pending session must refuse"
        assert err, "refusal must carry a reason"


# ---- B. #5167 — squatting class-kill + escrow exclusion -------------------


def test_b1_stranger_grant_on_victim_is_inert(tmp_path):
    """The audit's core: a stranger grants a session naming the victim as agent.
    Post-rung the victim never consents, never binds, and transacts freely.
    Pre-fix the victim is bound the moment the grant lands."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, agent=VICTIM, key=STRANGER_KEY, sender=STRANGER, height=LATE_H)
        assert ok is True, err
        ok, err = _transfer(session, st, key=VICTIM_KEY, sender=VICTIM, nonce=0)
        assert ok is True, f"victim must stay unbound without consent: {err}"


@pytest.mark.parametrize(
    "escrow", [STAKE_ESCROW, BOUNTY_ESCROW, HTLC_ESCROW, BOND_ESCROW], ids=["stake", "bounty", "htlc", "bond"]
)
def test_b2_escrow_grant_refused_post_rung(tmp_path, escrow):
    """Consensus-known keyless escrow addresses cannot be named as agents at
    all post-rung — no legitimate use exists and no key can ever consent."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, agent=escrow, key=STRANGER_KEY, sender=STRANGER, height=LATE_H)
        assert ok is False, f"grant naming escrow {escrow} must refuse post-rung"
        assert err, "refusal must carry a reason"


def test_b3_escrow_grant_accepted_pre_rung_control(tmp_path):
    """Pre-rung the exclusion does not exist — the legacy replay shape is
    byte-identical (the historical chain must replay)."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, agent=STAKE_ESCROW, key=STRANGER_KEY, sender=STRANGER, version=PRE, height=GRANT_H)
        assert ok is True, f"pre-rung legacy grant must replay: {err}"


def test_b4_expired_session_unbinds_post_rung(tmp_path):
    """Expiry ends the binding, not just usability: at/after expires_at_height
    the agent transacts freely without naming a session."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, expires=LATE_H + 10, height=LATE_H)
        assert ok is True, err
        ok, err = _accept(session, st)
        assert ok is True, err
        # before expiry: bound
        ok, err = _transfer(session, st, key=AGENT_KEY, sender=AGENT, nonce=1, height=LATE_H + 5)
        assert ok is False, "active unexpired session must bind"
        # at/after expiry: unbound
        ok, err = _transfer(session, st, key=AGENT_KEY, sender=AGENT, nonce=1, height=LATE_H + 10, tag="post")
        assert ok is True, f"expired session must stop binding post-rung: {err}"


def test_b5_expired_session_spend_still_refused(tmp_path):
    """Control: expiry unbinding frees the agent — it does not revive the
    session. A spend naming the expired session still refuses."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, expires=LATE_H + 10, height=LATE_H)
        assert ok is True, err
        ok, err = _accept(session, st)
        assert ok is True, err
        ok, err = _transfer(
            session,
            st,
            key=AGENT_KEY,
            sender=AGENT,
            nonce=1,
            height=LATE_H + 10,
            payload={"session_id": "sess-1"},
            tag="exp",
        )
        assert ok is False, "spend naming an expired session must still refuse"


def test_b6_grandfathered_escrow_squat_never_binds(tmp_path):
    """The residual class closer: even a pre-rung squat on a keyless escrow —
    grandfathered like every pre-rung session — never binds post-rung. The
    victim cannot sign (keyless), so the pin reads the binding set directly."""
    from aitbc_chain.state.agent_spend import bound_agent_addresses
    from aitbc_chain.base_models import _to_ait_address

    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        # pre-rung stranger grant naming the stake escrow — legal pre-rung (B3)
        ok, err = _grant(session, st, agent=STAKE_ESCROW, key=STRANGER_KEY, sender=STRANGER, version=PRE, height=GRANT_H)
        assert ok is True, err
        canon = _to_ait_address(STAKE_ESCROW)
        pre = bound_agent_addresses(session, CHAIN, {canon}, block_height=GRANT_H + 1, block_version=PRE)
        assert canon in pre, "pre-rung the squat binds (legacy control)"
        post = bound_agent_addresses(session, CHAIN, {canon}, block_height=LATE_H, block_version=POST)
        assert canon not in post, "post-rung the escrow squat must be void even grandfathered"


# ---- C. #5169 — owner-only revoke -----------------------------------------


def test_c1_agent_self_revoke_refused_post_rung(tmp_path):
    """The audit's core: the agent's own REVOKE — the stolen-key cap-lift —
    refuses post-rung."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, height=LATE_H)
        assert ok is True, err
        ok, err = _accept(session, st)
        assert ok is True, err
        ok, err = _revoke(session, st, key=AGENT_KEY, sender=AGENT, nonce=1)
        assert ok is False, "agent self-revoke must refuse post-rung"
        assert err, "refusal must carry a reason"


def test_c2_owner_revoke_still_works(tmp_path):
    """Control: the owner keeps the revoke — and post-revoke the agent is
    unbound again."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, height=LATE_H)
        assert ok is True, err
        ok, err = _accept(session, st)
        assert ok is True, err
        ok, err = _revoke(session, st, key=OWNER_KEY, sender=OWNER, nonce=1)
        assert ok is True, f"owner revoke must apply post-rung: {err}"
        ok, err = _transfer(session, st, key=AGENT_KEY, sender=AGENT, nonce=1, tag="free")
        assert ok is True, f"revoked session must unbind the agent: {err}"


def test_c3_stolen_key_cannot_lift_cap_end_to_end(tmp_path):
    """The audit's sequence end-to-end: active session, the stolen agent key
    revokes (refused), then overspends (still refused) — the cap survives."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, cap=150, height=LATE_H)
        assert ok is True, err
        ok, err = _accept(session, st)
        assert ok is True, err
        ok, err = _revoke(session, st, key=AGENT_KEY, sender=AGENT, nonce=1)
        assert ok is False, "stolen-key revoke must refuse"
        ok, err = _transfer(
            session,
            st,
            key=AGENT_KEY,
            sender=AGENT,
            nonce=1,
            value=200,
            payload={"session_id": "sess-1"},
            tag="lift",
        )
        assert ok is False, "the cap must survive the failed self-revoke"


# ---- D. grandfathering ----------------------------------------------------


def test_d1_pre_rung_grant_grandfathered_active(tmp_path):
    """A session created below the activation height binds post-rung with no
    ACCEPT — the approved transition rule for the (5, test-only) live set."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, version=PRE, height=GRANT_H)
        assert ok is True, err
        # post-rung read: bound without any accept
        ok, err = _transfer(session, st, key=AGENT_KEY, sender=AGENT, nonce=0, height=LATE_H)
        assert ok is False, "grandfathered session must bind post-rung without consent"
        ok, err = _transfer(
            session,
            st,
            key=AGENT_KEY,
            sender=AGENT,
            nonce=0,
            height=LATE_H,
            payload={"session_id": "sess-1"},
            tag="gf",
        )
        assert ok is True, f"grandfathered session spend must apply: {err}"


def test_d2_grandfathered_agent_self_revoke_also_dies(tmp_path):
    """Uniform post-rung rules: owner-only revoke applies to grandfathered
    sessions too (the disclosed transition edge — the live set is test grants
    whose owners hold their keys)."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, version=PRE, height=GRANT_H)
        assert ok is True, err
        ok, err = _revoke(session, st, key=AGENT_KEY, sender=AGENT, nonce=0, height=LATE_H)
        assert ok is False, "grandfathered agent self-revoke must refuse post-rung"


def test_d3_post_activation_grant_is_not_grandfathered(tmp_path):
    """Control for the boundary: a grant created at/after activation is
    pending, never grandfathered."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, version=POST, height=ACTIVATION)
        assert ok is True, err
        ok, err = _transfer(session, st, key=AGENT_KEY, sender=AGENT, nonce=0, height=LATE_H)
        assert ok is True, f"grant at activation height must be pending, not grandfathered: {err}"


# ---- E. pre-rung legacy byte-identical ------------------------------------


def test_e1_pre_rung_stranger_grant_binds_immediately(tmp_path):
    """Legacy replay shape: pre-rung a stranger's grant binds the victim at
    once — consent does not exist below the rung."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, agent=VICTIM, key=STRANGER_KEY, sender=STRANGER, version=PRE, height=GRANT_H)
        assert ok is True, err
        ok, err = _transfer(session, st, key=VICTIM_KEY, sender=VICTIM, nonce=0, version=PRE, height=GRANT_H + 1)
        assert ok is False, "pre-rung victim must be bound by the stranger grant (legacy)"


def test_e2_pre_rung_agent_self_revoke_works(tmp_path):
    """Legacy replay shape: pre-rung the agent unbinds itself."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, version=PRE, height=GRANT_H)
        assert ok is True, err
        ok, err = _revoke(session, st, key=AGENT_KEY, sender=AGENT, nonce=0, version=PRE, height=GRANT_H + 1)
        assert ok is True, f"pre-rung agent self-revoke must replay: {err}"


def test_e3_pre_rung_expiry_keeps_binding(tmp_path):
    """Legacy replay shape: pre-rung expiry does not end the binding (checked
    at spend time only) — the exact semantics #5167 documented."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, expires=GRANT_H + 5, version=PRE, height=GRANT_H)
        assert ok is True, err
        # past expiry, pre-rung: still bound (sessionless transfer refuses)
        ok, err = _transfer(session, st, key=AGENT_KEY, sender=AGENT, nonce=0, version=PRE, height=GRANT_H + 10)
        assert ok is False, "pre-rung expired session must keep binding (legacy)"


def test_e4_pre_rung_accept_type_inert(tmp_path):
    """Legacy replay shape: AGENT_SESSION_ACCEPT does not exist below the rung
    and replays as an unknown zero-value type — it must not activate anything."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, err = _grant(session, st, version=PRE, height=GRANT_H)
        assert ok is True, err
        _accept(session, st, version=PRE, height=GRANT_H + 1)
        # binding semantics unchanged either way: the agent was already bound
        # pre-rung; what must not happen is activation state written below the
        # rung that post-rung logic could misread. Whitebox on the activation
        # table when the schema carries it (absent pre-fix — trivially true,
        # so this control passes both eras).
        row = session.get(AgentSpendSession, (CHAIN, "sess-1"))
        assert row is not None
        from aitbc_chain import base_models as _bm

        activation_model = getattr(_bm, "AgentSpendActivation", None)
        if activation_model is not None:
            from sqlmodel import select as _select

            assert session.exec(_select(activation_model)).all() == [], "pre-rung ACCEPT must not write activation state"


# ---- F. admission-door parity ----------------------------------------------


def _admission_tx(tx_type, payload, sender=STRANGER):
    return {
        "from": sender,
        "to": VICTIM,
        "amount": 0,
        "value": 0,
        "fee": 1,
        "nonce": 0,
        "type": tx_type,
        "chain_id": CHAIN,
        "payload": payload,
    }


def test_f1_admission_refuses_escrow_grant_post_rung(tmp_path):
    """The door threads the next block's version into the shared verdict:
    post-rung the escrow-excluded grant never even reaches the mempool."""
    from aitbc_chain.rpc.transactions import _admission_agent_spend_gate

    object.__setattr__(settings, "state_transition_v46_height", 1)
    try:
        with Session(_engine(tmp_path)) as session:
            _seed(session)
            payload = {
                "session_id": "adm-1",
                "agent_id": "agent-x",
                "agent_address": STAKE_ESCROW,
                "daily_cap": 10**9,
                "ops": ["wallet.execute"],
            }
            try:
                _admission_agent_spend_gate(
                    session, CHAIN, _admission_tx("AGENT_SESSION_GRANT", payload), "AGENT_SESSION_GRANT"
                )
                raise SystemExit("unreachable: admission must refuse the escrow grant")
            except ValueError as exc:
                assert "escrow" in str(exc)
    finally:
        object.__setattr__(settings, "state_transition_v46_height", ACTIVATION)


def test_f2_admission_allows_plain_grant_post_rung(tmp_path):
    """Control: a legitimate grant passes the door post-rung."""
    from aitbc_chain.rpc.transactions import _admission_agent_spend_gate

    object.__setattr__(settings, "state_transition_v46_height", 1)
    try:
        with Session(_engine(tmp_path)) as session:
            _seed(session)
            payload = {
                "session_id": "adm-2",
                "agent_id": "agent-x",
                "agent_address": AGENT,
                "daily_cap": 10**9,
                "ops": ["wallet.execute"],
            }
            _admission_agent_spend_gate(session, CHAIN, _admission_tx("AGENT_SESSION_GRANT", payload), "AGENT_SESSION_GRANT")
    finally:
        object.__setattr__(settings, "state_transition_v46_height", ACTIVATION)


def test_f3_admission_agent_self_revoke_refused_post_rung(tmp_path):
    """The stolen-key revoke dies at the door too, not only at consensus."""
    from aitbc_chain.rpc.transactions import _admission_agent_spend_gate

    object.__setattr__(settings, "state_transition_v46_height", 1)
    try:
        st = StateTransition()
        with Session(_engine(tmp_path)) as session:
            _seed(session)
            ok, err = _grant(session, st, version=POST, height=5)
            assert ok is True, err
            ok, err = _accept(session, st, version=POST, height=6)
            assert ok is True, err
            try:
                _admission_agent_spend_gate(
                    session,
                    CHAIN,
                    _admission_tx("AGENT_SESSION_REVOKE", {"session_id": "sess-1"}, sender=AGENT),
                    "AGENT_SESSION_REVOKE",
                )
                raise SystemExit("unreachable: admission must refuse the agent self-revoke")
            except ValueError as exc:
                assert "owner" in str(exc)
    finally:
        object.__setattr__(settings, "state_transition_v46_height", ACTIVATION)
