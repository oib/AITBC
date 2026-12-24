"""v21 agent spend session enforcement (AGENT-SPEND-B-1, #1142).

Phase B of the agent-spend plan (docs/account-abstraction/implementation-plan.md):
validators agree on the spent budget on chain, so a compromised coordinator or
wallet daemon cannot push an over-cap spend through apply even if every
off-chain gate is bypassed.

Model (Phase A `AgentSpendSession` parity, chain-side):

- ``AGENT_SESSION_GRANT`` — owner-signed, zero-value tx carrying
  ``payload = {session_id, agent_address, daily_cap, ops, agent_id?,
  expires_at_height?}``. The signer *is* the session owner (``owner_address =
  sender``): there is no separate owner field to forge. ``session_id`` is
  unique per chain and never reusable — a spent or revoked id cannot be
  resurrected by re-grant.
- ``AGENT_SESSION_REVOKE`` — sets ``revoked_height``. Below v46 the signer
  may be the session's ``owner_address`` *or* its ``agent_address``: the
  agent can always unbind itself, the historical mitigation for a squatter
  front-running a grant onto a victim address. At v46+ (#5167/#5169) the
  lifecycle is consent-bound instead: a GRANT writes a *pending* session that
  binds only once the named agent signs ``AGENT_SESSION_ACCEPT`` — squatting
  dies as a class, so the agent-side escape loses its purpose and REVOKE
  becomes owner-only, killing the stolen-key cap-lift; grants naming the
  consensus-known keyless escrow addresses refuse outright (and even a
  grandfathered escrow squat never binds); expiry ends the binding itself.
  Sessions created below the activation height are grandfathered active.
- A sender is **session-bound** while ≥1 session for its address is unrevoked.
  Every ``TRANSFER``/``ESCROW_LOCK`` it then signs must name
  ``payload.session_id``; a bound sender without one is refused at validate
  and at mempool admission.
- A named session must exist, be unrevoked, name the sender as
  ``agent_address``, be unexpired (``expires_at_height > block_height``), and
  list the op the tx type needs: ``TRANSFER`` → ``wallet.execute`` or
  ``transfer.approved``; ``ESCROW_LOCK`` → ``escrow.fund``. Naming a session
  on a spend by a different sender is refused — session_id is never an
  unauthenticated label.
- **Daily cap**: ``day = block_height // SPEND_DAY_BLOCKS`` (the 1290-block
  "day" the governance timelock already uses — deterministic from height, no
  wall clock in consensus). ``agent_spend_ledger.spent`` accumulates the tx
  ``value`` only; ``spent + value > daily_cap`` refuses. The charge lands in
  the same apply transaction as the balance debit, so the cap is atomic.

Determinism: every check reads only apply-written tables
(``agent_spend_session``/``agent_spend_ledger`` — both in the v21 committed
fingerprint set) and fields of the sealed tx/block. Nothing consults
``agent_identity`` (node-local RPC writer), wall clock, or env. Below v21 the
whole module is inert: ``AGENT_SESSION_*`` are just unknown type names and
replay as generic transfers exactly as before.

Not in scope (plan): arbitrary contract calls, EVM authorization lists.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from sqlmodel import select

from ..base_models import AgentSpendActivation, AgentSpendLedger, AgentSpendSession

if TYPE_CHECKING:
    from sqlmodel import Session

AGENT_SESSION_GRANT = "AGENT_SESSION_GRANT"
AGENT_SESSION_REVOKE = "AGENT_SESSION_REVOKE"
AGENT_SESSION_ACCEPT = "AGENT_SESSION_ACCEPT"
AGENT_SESSION_TX_TYPES: frozenset[str] = frozenset({AGENT_SESSION_GRANT, AGENT_SESSION_REVOKE, AGENT_SESSION_ACCEPT})

# v46 (#5167/#5169): the consent-binding rung. At/after it a GRANT writes a
# *pending* session that binds only once the named agent signs
# ``AGENT_SESSION_ACCEPT``; REVOKE is owner-only; grants naming the
# consensus-known keyless escrow addresses refuse; expiry ends the binding
# itself. Below it everything in this module is byte-identical legacy —
# ``AGENT_SESSION_ACCEPT`` is just another unknown type name replaying as a
# generic transfer, exactly like GRANT/REVOKE below v21.
AGENT_SESSION_CONSENT_RUNG = 46

# v49 (#5249): the same-owner activation rung. At/after it ACCEPT activates a
# session only when every currently-active session of the same agent shares
# the session's owner — the cap-bypass where a stolen agent key accepts a
# second, unlimited session next to the owner's dies here. The constraint is
# evaluated at the accept (never the grant — a grant nobody accepts is inert)
# because only the accept-time read catches the grant-that-waits ordering.
AGENT_SESSION_SAME_OWNER_RUNG = 49

# Tx types whose `value` counts against a session's daily cap. First B slice
# per the plan: native TRANSFER plus the escrow-funding type only.
SPEND_GATED_TX_TYPES: frozenset[str] = frozenset({"TRANSFER", "ESCROW_LOCK"})

# Tx types a session-bound sender may still sign at v21+ that are NOT
# session-gated spends (#1223, default-deny). Every entry is provably
# non-debiting for a bound sender: each is forced to zero value at validate
# (state_transition._ZERO_VALUE_TX_TYPES, plus the v10+ GPU_DEREGISTER rule —
# all in force at v21), and the verdict additionally requires amount == 0 as
# defense-in-depth. AGENT_SESSION_GRANT/REVOKE return earlier in
# agent_spend_verdict; TRANSFER/ESCROW_LOCK take the session-spend path above.
# Everything else — every debiting type and every unknown type name, which
# would otherwise fall through to a plain transfer — is refused for a bound
# sender. Built from the #1223 tx-type inventory, not from memory.
AGENT_BOUND_ALLOWED_TX_TYPES: frozenset[str] = frozenset(
    {"MESSAGE", "GPU_MARKET", "GPU_REGISTER", "GPU_ALLOCATE", "GPU_DEREGISTER"}
)

# Same vocabulary as coordinator `spend_policy` (kept in sync deliberately —
# the two packages cannot import each other). `wallet.execute` is the generic
# spend op; `escrow.fund` the escrow-funding op; `transfer.approved` an
# owner-approved single transfer.
SESSION_OP_WALLET_EXECUTE = "wallet.execute"
SESSION_OP_ESCROW_FUND = "escrow.fund"
SESSION_OP_TRANSFER_APPROVED = "transfer.approved"
ALLOWED_SESSION_OPS: frozenset[str] = frozenset(
    {SESSION_OP_WALLET_EXECUTE, SESSION_OP_ESCROW_FUND, SESSION_OP_TRANSFER_APPROVED}
)

# Ops that satisfy a gated spend: TRANSFER accepts the generic or the
# approved-transfer op; ESCROW_LOCK must explicitly allow escrow funding.
_REQUIRED_OPS: dict[str, frozenset[str]] = {
    "TRANSFER": frozenset({SESSION_OP_WALLET_EXECUTE, SESSION_OP_TRANSFER_APPROVED}),
    "ESCROW_LOCK": frozenset({SESSION_OP_ESCROW_FUND}),
}

# One chain "day" in blocks — the bc-2 governance timelock's own day constant
# (1290 blocks ≈ 24 h at ~67 s/block).
SPEND_DAY_BLOCKS = 1290

_EVM_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_MAX_INT64 = 2**63 - 1
_MAX_SESSION_ID_LEN = 128
_MAX_AGENT_ID_LEN = 128


def spend_day(block_height: int) -> int:
    """Day bucket for a height: ``block_height // SPEND_DAY_BLOCKS``."""
    return block_height // SPEND_DAY_BLOCKS


def _payload_dict(tx_data: dict[str, Any] | None) -> dict[str, Any]:
    payload = (tx_data or {}).get("payload")
    return payload if isinstance(payload, dict) else {}


def _canonical_evm(value: Any) -> str | None:
    """Canonical 0x address or None — grants must name a well-formed address,
    not merely let the lenient canonicalizer pass a garbage string through."""
    if not isinstance(value, str) or not _EVM_ADDRESS_RE.match(value):
        return None
    from ..base_models import _to_ait_address

    return _to_ait_address(value)


def _get_session(session: Session, chain_id: str, session_id: Any) -> AgentSpendSession | None:
    if not isinstance(session_id, str) or not session_id:
        return None
    return session.get(AgentSpendSession, (chain_id, session_id))


def _consent_activation_height() -> int | None:
    """The armed v46 activation height, or None while the rung is dormant.

    Post-rung callers can rely on it being set — the version cascade derives
    v46 from this knob — but defensive None handling keeps the grandfather
    comparison total even for synthetic callers."""
    from ..config import settings

    return getattr(settings, "state_transition_v46_height", None)


def _is_excluded_escrow(address: Any) -> bool:
    """v46: whether ``address`` is one of the consensus-known keyless protocol
    escrows (stake/bounty/HTLC/bond). These accounts have no private key, so
    no consent can ever exist and no legitimate grant naming them is possible
    — refusing them at the door is cheap insurance against lifecycle bugs."""
    if not isinstance(address, str):
        return False
    from aitbc.crypto.signature_recovery import canonical_address

    try:
        canonical = canonical_address(address)
    except (TypeError, ValueError):
        return False
    from ..protocol_escrow import is_protocol_escrow
    from .state_transition_bond import _BOND_ESCROW_ADDRESS

    return is_protocol_escrow(canonical) or canonical == canonical_address(_BOND_ESCROW_ADDRESS)


def _session_is_active(session: Session, chain_id: str, row: AgentSpendSession, activation_height: int | None) -> bool:
    """v46 activation: the named agent has consented (a sealed ACCEPT wrote the
    activation row) or the session predates the rung and is grandfathered
    active — the approved transition rule for the known-harmless live set."""
    if activation_height is not None and row.created_height < activation_height:
        return True
    return session.get(AgentSpendActivation, (chain_id, row.session_id)) is not None


def bound_agent_addresses(
    session: Session,
    chain_id: str,
    senders: set[str],
    *,
    block_height: int | None = None,
    block_version: int | None = None,
) -> set[str]:
    """The subset of ``senders`` (already canonicalized) currently session-bound.

    Pre-rung the binding is every unrevoked session. At v46+ (#5167) it is the
    unrevoked sessions that are additionally *active* (consented or
    grandfathered) and *unexpired* at ``block_height`` — a stranger's pending
    grant is inert noise, and expiry ends the binding itself rather than only
    the spend usability."""
    if not senders:
        return set()
    rows = session.exec(
        select(AgentSpendSession).where(
            AgentSpendSession.chain_id == chain_id,
            AgentSpendSession.agent_address.in_(senders),  # type: ignore[attr-defined]
            AgentSpendSession.revoked_height.is_(None),  # type: ignore[union-attr]
        )
    ).all()
    if block_version is None or block_version < AGENT_SESSION_CONSENT_RUNG:
        return {row.agent_address for row in rows}
    activation_height = _consent_activation_height()
    bound: set[str] = set()
    for row in rows:
        # A row binding a keyless protocol escrow is illegitimate by
        # construction — no key exists to consent, spend, or revoke with, so
        # no honest state is lost by voiding it. This is what keeps even a
        # *grandfathered* pre-rung escrow squat from binding post-rung: the
        # exclusion would be hollow if it only covered grants written after
        # the rung. The escrow constants already carry consensus weight in
        # the v40 custody-leg binding (#5072), so the read adds no new input
        # class.
        if _is_excluded_escrow(row.agent_address):
            continue
        if block_height is not None and row.expires_at_height is not None and block_height >= row.expires_at_height:
            continue
        if _session_is_active(session, chain_id, row, activation_height):
            bound.add(row.agent_address)
    return bound


def _grant_v44_strict_error(payload: dict[str, Any], block_version: int | None) -> str | None:
    """v44 (#5164): strict typing + storage-domain bounds. Pre-rung the
    int() coercion in the shape checks accepts bool/float/numeric strings
    and any magnitude — a 2**63 expiry then raises OverflowError at the
    SQLite bind — and the isinstance/len agent_id check passes lone
    surrogates, which raise UnicodeEncodeError at the flush. The strictness
    runs after the pre-rung checks so their verdicts keep their exact text
    for shapes both regimes refuse."""
    if block_version is None or block_version < 44:
        return None
    from .pure_state_transition_compute import _agent_session_grant_v44_field_error

    strict_error = _agent_session_grant_v44_field_error(payload)
    if strict_error is not None:
        return f"AGENT_SESSION_GRANT refused: {strict_error}"
    return None


def _grant_payload_verdict(payload: dict[str, Any], block_height: int | None, block_version: int | None = None) -> str | None:
    """Shape checks on the grant payload — everything except the duplicate-id
    lookup (that one needs the DB)."""
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id or len(session_id) > _MAX_SESSION_ID_LEN:
        return "AGENT_SESSION_GRANT refused: session_id must be a non-empty string <= 128 chars"
    if _canonical_evm(payload.get("agent_address")) is None:
        return "AGENT_SESSION_GRANT refused: agent_address must be a 0x address"
    agent_id = payload.get("agent_id", "")
    if not isinstance(agent_id, str) or len(agent_id) > _MAX_AGENT_ID_LEN:
        return "AGENT_SESSION_GRANT refused: agent_id must be a string <= 128 chars"
    raw_cap: Any = payload.get("daily_cap")
    try:
        daily_cap = int(raw_cap)
    except (TypeError, ValueError, OverflowError):
        return "AGENT_SESSION_GRANT refused: daily_cap must be an integer"
    if not 0 < daily_cap <= _MAX_INT64:
        return "AGENT_SESSION_GRANT refused: daily_cap out of range"
    ops = payload.get("ops")
    if not isinstance(ops, list) or not ops or any(op not in ALLOWED_SESSION_OPS for op in ops):
        return "AGENT_SESSION_GRANT refused: ops must be a non-empty list of known spend ops"
    expires = payload.get("expires_at_height")
    if expires is not None:
        try:
            expires = int(expires)
        except (TypeError, ValueError, OverflowError):
            return "AGENT_SESSION_GRANT refused: expires_at_height must be an integer height"
        if block_height is not None and expires <= block_height:
            return "AGENT_SESSION_GRANT refused: expires_at_height is not in the future"
    return _grant_v44_strict_error(payload, block_version)


def _grant_verdict(
    session: Session,
    chain_id: str,
    sender: str,
    payload: dict[str, Any],
    block_height: int | None,
    block_version: int | None = None,
) -> str | None:
    shape_error = _grant_payload_verdict(payload, block_height, block_version)
    if shape_error:
        return shape_error
    if (
        block_version is not None
        and block_version >= AGENT_SESSION_CONSENT_RUNG
        and _is_excluded_escrow(payload["agent_address"])
    ):
        return "AGENT_SESSION_GRANT refused: agent_address is a keyless protocol escrow"
    session_id = payload["session_id"]
    if _get_session(session, chain_id, session_id) is not None:
        return f"AGENT_SESSION_GRANT refused: session {session_id} already exists"
    return None


def _revoke_verdict(
    session: Session,
    chain_id: str,
    sender: str,
    payload: dict[str, Any],
    block_version: int | None = None,
) -> str | None:
    row = _get_session(session, chain_id, payload.get("session_id"))
    if row is None:
        return "AGENT_SESSION_REVOKE refused: session not found"
    if block_version is not None and block_version >= AGENT_SESSION_CONSENT_RUNG:
        # v46 (#5169): owner-only. The agent-side escape existed to free
        # squatter victims; consent-binding removes squatting as a class, and
        # the escape was the stolen-key cap-lift the cap exists to prevent.
        if sender != row.owner_address:
            return "AGENT_SESSION_REVOKE refused: signer is not the session owner"
        return None
    # Owner or the agent itself may revoke — the agent-side escape keeps a
    # squatter grant from locking the victim's spends.
    if sender not in (row.owner_address, row.agent_address):
        return "AGENT_SESSION_REVOKE refused: signer is not the session owner or agent"
    return None


def _active_sessions_of_agent(
    session: Session,
    chain_id: str,
    agent_address: str,
    block_height: int | None,
) -> list[AgentSpendSession]:
    """Every currently-active session row of one agent, v46 semantics:
    consented (activation row) or grandfathered, unrevoked, and unexpired at
    ``block_height``. Read-only and canonical — the same inputs on every
    node, so the decider resolution below cannot diverge."""
    rows = session.exec(
        select(AgentSpendSession).where(
            AgentSpendSession.chain_id == chain_id,
            AgentSpendSession.agent_address == agent_address,
            AgentSpendSession.revoked_height.is_(None),  # type: ignore[union-attr]
        )
    ).all()
    activation_height = _consent_activation_height()
    active: list[AgentSpendSession] = []
    for row in rows:
        if row.expires_at_height is not None and block_height is not None and block_height >= row.expires_at_height:
            continue
        if _session_is_active(session, chain_id, row, activation_height):
            active.append(row)
    return active


def _same_owner_decider(active: list[AgentSpendSession]) -> AgentSpendSession:
    """v49: the session whose owner constrains further activations — the
    oldest active one (operator ruling: "the oldest one decides"), ordered by
    created height with the session id as the canonical same-height tie-break
    so every node resolves the identical row even when one block created
    several."""
    return min(active, key=lambda row: (row.created_height, row.session_id))


def _accept_verdict(
    session: Session,
    chain_id: str,
    sender: str,
    payload: dict[str, Any],
    block_height: int | None,
    block_version: int | None = None,
) -> str | None:
    """v46 consent verdict: the named agent — and only the named agent —
    activates its pending session by signing ACCEPT. At v49 the activation
    additionally requires owner homogeneity across the agent's active set."""
    row = _get_session(session, chain_id, payload.get("session_id"))
    if row is None:
        return "AGENT_SESSION_ACCEPT refused: session not found"
    if sender != row.agent_address:
        return "AGENT_SESSION_ACCEPT refused: signer is not the session agent"
    if row.revoked_height is not None:
        return "AGENT_SESSION_ACCEPT refused: session revoked"
    if row.expires_at_height is not None and block_height is not None and block_height >= row.expires_at_height:
        return f"AGENT_SESSION_ACCEPT refused: session expired at height {row.expires_at_height}"
    if _session_is_active(session, chain_id, row, _consent_activation_height()):
        return "AGENT_SESSION_ACCEPT refused: session already active"
    if block_version is not None and block_version >= AGENT_SESSION_SAME_OWNER_RUNG:
        # v49 (#5249): while the agent has any active session, only the
        # decider's owner may add another. The accepting row is never in the
        # active set itself (the activation row is what this tx writes), so
        # the evaluation needs no self-exclusion. An empty active set means
        # the constraint is vacuous — the first activation after expiry or
        # revocation of the last session is free to any owner, exactly as the
        # operator ruled.
        active = _active_sessions_of_agent(session, chain_id, row.agent_address, block_height)
        if active:
            decider = _same_owner_decider(active)
            if decider.owner_address != row.owner_address:
                return (
                    "AGENT_SESSION_ACCEPT refused: agent has an active session under a different owner "
                    f"(session {decider.session_id})"
                )
    return None


def _spend_session_state_verdict(
    session: Session,
    chain_id: str,
    sender: str,
    tx_type: str,
    row: AgentSpendSession,
    block_height: int,
    block_version: int | None,
) -> str | None:
    """State checks on the named session row — agent match, revocation,
    expiry, and the v46 consent gate."""
    if row.agent_address != sender:
        return f"{tx_type} refused: session agent does not match sender"
    if row.revoked_height is not None:
        return f"{tx_type} refused: spend session revoked"
    if row.expires_at_height is not None and block_height >= row.expires_at_height:
        return f"{tx_type} refused: spend session expired at height {row.expires_at_height}"
    if (
        block_version is not None
        and block_version >= AGENT_SESSION_CONSENT_RUNG
        and not _session_is_active(session, chain_id, row, _consent_activation_height())
    ):
        return f"{tx_type} refused: spend session pending agent consent"
    return None


def _spend_verdict(
    session: Session,
    chain_id: str,
    sender: str,
    tx_type: str,
    payload: dict[str, Any],
    value: int,
    block_height: int,
    block_version: int | None = None,
) -> str | None:
    session_id = payload.get("session_id")
    if session_id is None:
        if bound_agent_addresses(session, chain_id, {sender}, block_height=block_height, block_version=block_version):
            return f"{tx_type} refused: sender is session-bound — payload.session_id required"
        return None
    row = _get_session(session, chain_id, session_id)
    if row is None:
        return f"{tx_type} refused: agent spend session not found"
    state_error = _spend_session_state_verdict(session, chain_id, sender, tx_type, row, block_height, block_version)
    if state_error:
        return state_error
    required = _REQUIRED_OPS.get(tx_type) or frozenset()
    if required.isdisjoint(set(row.ops or [])):
        return f"{tx_type} refused: session does not allow this operation"
    if value < 0:
        return f"{tx_type} refused: negative value"
    ledger = session.get(AgentSpendLedger, (chain_id, row.session_id, spend_day(block_height)))
    spent = ledger.spent if ledger is not None else 0
    if value > row.daily_cap or spent + value > row.daily_cap:
        return f"{tx_type} refused: agent spend daily cap exceeded"
    return None


def agent_spend_verdict(
    session: Session,
    chain_id: str,
    sender: str,
    tx_type: str,
    payload: dict[str, Any] | None,
    value: Any,
    block_height: int | None,
    *,
    block_version: int | None = None,
) -> str | None:
    """v21 policy verdict for one transaction, or None when it may proceed.

    Read-only: mempool admission and apply-time validation share it, so it
    must never write — the ledger charge lives in ``charge_agent_spend``.
    ``block_height=None`` (non-consensus callers) skips enforcement entirely:
    the gate cannot be evaluated without the height it is anchored to.
    """
    if block_height is None:
        return None
    payload = payload if isinstance(payload, dict) else {}
    if tx_type == AGENT_SESSION_GRANT:
        return _grant_verdict(session, chain_id, sender, payload, block_height, block_version)
    if tx_type == AGENT_SESSION_REVOKE:
        return _revoke_verdict(session, chain_id, sender, payload, block_version)
    if tx_type == AGENT_SESSION_ACCEPT and block_version is not None and block_version >= AGENT_SESSION_CONSENT_RUNG:
        return _accept_verdict(session, chain_id, sender, payload, block_height, block_version)
    if tx_type in SPEND_GATED_TX_TYPES:
        try:
            spend_value = int(value or 0)
        except (TypeError, ValueError, OverflowError):
            spend_value = 0
        return _spend_verdict(session, chain_id, sender, tx_type, payload, spend_value, block_height, block_version)
    return _bound_sender_default_verdict(session, chain_id, sender, tx_type, value, block_height, block_version)


def _bound_sender_default_verdict(
    session: Session,
    chain_id: str,
    sender: str,
    tx_type: str,
    value: Any,
    block_height: int,
    block_version: int | None,
) -> str | None:
    """Default-deny (#1223): for a session-bound sender every type outside the
    gated spends, the session lifecycle types, and the non-debiting
    allowlist is refused — including unknown type names, which apply would
    otherwise execute as a plain transfer carrying `value`. An unbound
    sender is unaffected."""
    if not bound_agent_addresses(session, chain_id, {sender}, block_height=block_height, block_version=block_version):
        return None
    if tx_type in AGENT_BOUND_ALLOWED_TX_TYPES:
        try:
            bound_value = int(value or 0)
        except (TypeError, ValueError, OverflowError):
            bound_value = 1
        if bound_value != 0:
            return f"{tx_type} refused: session-bound sender may not carry value on {tx_type}"
        return None
    return f"{tx_type} refused: sender is session-bound — type not in the bound-agent allowlist"


def apply_agent_session_tx(
    session: Session,
    chain_id: str,
    tx_type: str,
    payload: dict[str, Any],
    sender: str,
    block_height: int | None,
    block_version: int | None = None,
) -> None:
    """Write the session-row effect of a validated lifecycle tx (v21+, apply only).

    ``AGENT_SESSION_ACCEPT`` writes at v46+ only — below the rung the name is
    replay-shape unknown and this branch must stay inert so pre-rung blocks
    replay byte-identical."""
    height = block_height if block_height is not None else 0
    if tx_type == AGENT_SESSION_ACCEPT:
        if block_version is None or block_version < AGENT_SESSION_CONSENT_RUNG:
            return
        row = _get_session(session, chain_id, payload.get("session_id"))
        if row is not None and session.get(AgentSpendActivation, (chain_id, row.session_id)) is None:
            session.add(
                AgentSpendActivation(
                    chain_id=chain_id,
                    session_id=row.session_id,
                    activated_height=height,
                )
            )
        return
    if tx_type == AGENT_SESSION_GRANT:
        session.add(
            AgentSpendSession(
                chain_id=chain_id,
                session_id=payload["session_id"],
                agent_id=payload.get("agent_id") or "",
                agent_address=_canonical_evm(payload.get("agent_address")) or "",
                owner_address=sender,
                daily_cap=int(payload["daily_cap"]),
                ops=[str(op) for op in payload.get("ops") or []],
                expires_at_height=(
                    int(payload["expires_at_height"]) if payload.get("expires_at_height") is not None else None
                ),
                revoked_height=None,
                created_height=height,
            )
        )
        return
    if tx_type == AGENT_SESSION_REVOKE:
        row = _get_session(session, chain_id, payload.get("session_id"))
        if row is not None and row.revoked_height is None:
            row.revoked_height = height
            session.add(row)


def charge_agent_spend(
    session: Session,
    chain_id: str,
    tx_type: str,
    payload: dict[str, Any] | None,
    value: Any,
    block_height: int | None,
) -> None:
    """Apply-only ledger charge for a validated gated spend (v21+).

    Runs inside the same database transaction as the sender's balance debit,
    so the daily cap is atomic with the spend. A no-op for non-gated types and
    spends that named no session — validation already guaranteed that a named
    session exists and fits.
    """
    if block_height is None or tx_type not in SPEND_GATED_TX_TYPES:
        return
    payload = payload if isinstance(payload, dict) else {}
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return
    day = spend_day(block_height)
    ledger = session.get(AgentSpendLedger, (chain_id, session_id, day))
    try:
        spend_value = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        spend_value = 0
    if ledger is None:
        session.add(
            AgentSpendLedger(
                chain_id=chain_id,
                session_id=session_id,
                day=day,
                spent=spend_value,
                last_height=block_height,
            )
        )
    else:
        ledger.spent = ledger.spent + spend_value
        ledger.last_height = block_height
        session.add(ledger)


# Parallel-apply note: both block-level parallel paths (poa proposer and
# sync_block_import) are hard-bounded to ``2 <= block_version <= 8`` — a v21
# block can never reach ``compute_state_delta``. ``AGENT_SESSION_*`` are also
# in SEQUENTIAL_ONLY_TX_TYPES so direct per-tx callers force the sequential
# fallback. No dynamic pre-filter is needed while the v8 upper bound holds;
# if a future version widens the parallel window it must first audit the
# session/ledger side-table writes the delta map cannot model.
