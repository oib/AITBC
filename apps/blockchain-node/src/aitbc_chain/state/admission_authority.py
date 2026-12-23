"""Sender-authority checks at mempool admission (register V-8).

``StateTransition.validate_transaction`` refuses a GOVERNANCE_EXECUTE from a sender outside the on-chain
``governance_executors`` list, an ESCROW_RELEASE / ESCROW_REFUND from anyone but the
``escrow_settlement_authority``, and — from v11 — an ESCROW_FEE_SWEEP from anyone else or paying anyone but the
``escrow_fee_recipient``. It runs when a proposer applies a block, so the intake doors used to admit such a
transaction: it sat in the mempool until a proposer drained it, dropped it unsealed ("... is not an authorized
executor") and wrote nothing. This module asks the same question at admission, from the same chain parameters, with the
same version rules and the same messages, so a transaction that apply would refuse is refused at the door.

It mirrors the sender gates in ``validate_transaction`` — plus, from v12, the authority-parameter value checks a
GOVERNANCE_EXECUTE ``parameter_change`` must pass — instead of being called by it: the apply path is consensus
code and stays untouched. ``tests/test_admission_authority.py`` runs both over a matrix of block versions, parameter
states and senders and fails if they ever disagree. BOND_SLASH is not covered here: its authority check lives in the
apply function, not in ``validate_transaction``. The below-v11 refusal of ESCROW_FEE_SWEEP is *not* part of this
helper — below the gate the type has no consensus meaning, so ``validate_transaction`` treats it as a plain
transfer; the "not active yet" refusal lives in ``rpc/transactions.py`` next to the GPU_DEREGISTER one.
"""

from __future__ import annotations

from typing import Any

from sqlmodel import Session

from ..base_models import _to_ait_address
from ..models import Account
from .authoritative_reads import read_current_account
from .pure_state_transition import escrow_sweep_ceiling
from .state_transition import (
    _authority_parameter_change_error,
    _escrow_address,
    _escrow_fee_cap_bps,
    _escrow_fee_recipient,
    _escrow_obligation_state,
    _escrow_settlement_authority,
    _governance_executors,
    _v13_shadow_observe,
)

# The types whose sender ``validate_transaction`` checks against an on-chain authority.
AUTHORITY_GATED_TYPES = frozenset({"GOVERNANCE_EXECUTE", "ESCROW_RELEASE", "ESCROW_REFUND", "ESCROW_FEE_SWEEP"})

# V-8 completeness: every transaction type the chain knows has a sender
# rule. Gated types are checked here; ``PREREGISTERED_CREDIT_TX_TYPES``
# (BRIDGE_RELEASE/BRIDGE_REFUND) are refused at the door outright; the rest
# are open to any funded sender whose balance and nonce pass. Some open
# types carry *payload* authority enforced at apply (BRIDGE_LOCK's
# bridge_signature from v9, the bond-slash authority) — that is a different
# axis from sender authority and does not gate this door. The enumeration
# test in tests/test_admission_authority.py fails CI when a type is added
# to the known-types registry without a class here.
AUTHORITY_OPEN_TX_TYPES = frozenset(
    {
        "TRANSFER",
        "MESSAGE",
        "AI_JOB",
        "ESCROW_LOCK",
        "BRIDGE_LOCK",
        "BRIDGE_WITHDRAW",
        "GPU_REGISTER",
        "GPU_ALLOCATE",
        "GPU_DEREGISTER",
        "GPU_DEALLOCATE",
        "GPU_MARKET",
        "STAKE_LOCK",
        "STAKE_RELEASE",
        "STAKE_UNBOND",
        "BOND_LOCK",
        "BOND_RELEASE",
        "BOND_SLASH",
        # #1198: same apply-time authority/bond skip contract as BOND_SLASH —
        # _handle_validator_deactivation checks validator_deactivation_authority
        # at apply (fee/nonce still apply on skip), not in validate_transaction.
        "VALIDATOR_DEACTIVATE",
        "BOUNTY_LOCK",
        "BOUNTY_PAYOUT",
        "BOUNTY_REFUND",
        "GOVERNANCE_PROPOSE",
        "GOVERNANCE_VOTE",
        "LIQUIDITY_DEPOSIT",
        "LIQUIDITY_WITHDRAW",
        "LIQUIDITY_CLAIM",
        "RECEIPT_CLAIM",
        "IPFS_SUBSCRIPTION",
        # Record+fee anchor (trading order buy/sell/cancel): signed by its
        # sender, no apply-path handler, no sender authority — open.
        "EXCHANGE",
        # v21 agent sessions (#1142): payload-level authority is enforced at
        # apply (owner/agent signature semantics in agent_spend.py); the door
        # itself has no sender gate — open like every unsigned-class type.
        "AGENT_SESSION_GRANT",
        "AGENT_SESSION_REVOKE",
        # v46 (#5167/#5169): consent lifecycle type — same open-door shape as
        # its siblings; the verdict gates the lifecycle semantics post-rung.
        "AGENT_SESSION_ACCEPT",
        # Signature-domain name for /ai/job/{id}/cancel (#1055); never an
        # on-chain tx, but peer-submittable — apply replays it as an unknown
        # name, so the door treats it as open.
        "AI_JOB_CANCEL",
    }
)


def _governance_execute_authority_error(
    session: Session,
    chain_id: str,
    sender_addr: str,
    payload: Any,
    fee: int,
    *,
    block_version: int,
    block_height: int | None,
    tx_type: str,
) -> str | None:
    executors = _governance_executors(session, chain_id, block_height)
    if executors is None:
        # Fails closed from v5; below it the lenient rule keeps sealed history replayable.
        if block_version >= 5:
            return "GOVERNANCE_EXECUTE rejected: governance_executors chain parameter is not set"
    elif sender_addr not in executors:
        return f"GOVERNANCE_EXECUTE sender {sender_addr} is not an authorized executor"
    # v12 (after the sender gates, matching validate_transaction's order):
    # refuse a parameter_change whose authority-parameter value apply would
    # refuse — same helper, same messages.
    value_error = _authority_parameter_change_error(session, chain_id, payload, fee, block_version=block_version)
    if value_error is not None:
        return value_error
    # v13 (after the v12 value check, matching validate_transaction's
    # order): the payload must equal the sealed PROPOSE's stored payload.
    # Below the sentinel this only counts v13_would_reject_* (shadow).
    return _v13_shadow_observe(session, chain_id, tx_type, payload, block_version=block_version, block_height=block_height)


def _escrow_obligation_bound_error(
    session: Session,
    chain_id: str,
    tx_type: str,
    job_id: str,
    value: int,
    *,
    block_height: int | None,
) -> str | None:
    """v23 obligation bound shared by ESCROW_RELEASE/REFUND and FEE_SWEEP."""
    obligation = _escrow_obligation_state(session, chain_id, job_id)
    if obligation["remaining"] is None:
        return f"{tx_type} for {job_id} has an unbounded obligation (unparseable lock/settlement value) — refusing"
    if value > obligation["remaining"]:
        return (
            f"{tx_type} for {job_id} exceeds remaining obligation {obligation['remaining']} "
            f"(locked {obligation['obligation']}, settled {obligation['settled']})"
        )
    return None


def _escrow_settle_authority_error(
    session: Session,
    chain_id: str,
    tx_type: str,
    sender_addr: str,
    payload: Any,
    value: int,
    *,
    block_version: int,
    block_height: int | None,
) -> str | None:
    authority = _escrow_settlement_authority(session, chain_id, block_height)
    if authority is None:
        if block_version >= 5:
            return f"{tx_type} requires a settlement authority: set the escrow_settlement_authority chain parameter"
    elif sender_addr != authority:
        return f"{tx_type} must be signed by settlement authority {authority}, got {sender_addr}"
    if block_version >= 23:
        # v23 obligation bound — same rule, same order tail as
        # validate_transaction (after the authority gate).
        job_id = (payload or {}).get("job_id", "") if isinstance(payload, dict) else ""
        if job_id:
            return _escrow_obligation_bound_error(session, chain_id, tx_type, job_id, value, block_height=block_height)
    return None


def _escrow_custody_balance(
    session: Session,
    chain_id: str,
    job_id: str,
    *,
    block_version: int,
    block_height: int | None,
) -> int:
    if block_version >= 24:
        # #1314 V1 admission mirror: same authoritative scalar
        # custody read apply uses at v24.
        _cbal, _cnonce, _cexists = read_current_account(session, chain_id, _escrow_address(job_id))
        return _cbal if _cbal is not None else 0
    escrow_account = session.get(Account, (chain_id, _escrow_address(job_id)))
    return escrow_account.balance if escrow_account else 0


def _escrow_fee_sweep_authority_error(
    session: Session,
    chain_id: str,
    tx_type: str,
    sender_addr: str,
    recipient: str,
    payload: Any,
    value: int,
    *,
    block_version: int,
    block_height: int | None,
) -> str | None:
    # Same checks, same order, same messages as validate_transaction's
    # sweep branch — authority first, then the recipient pin. v11
    # postdates v5, so an unset authority always fails closed.
    authority = _escrow_settlement_authority(session, chain_id, block_height)
    if authority is None:
        return "ESCROW_FEE_SWEEP requires a settlement authority: set the escrow_settlement_authority chain parameter"
    if sender_addr != authority:
        return f"ESCROW_FEE_SWEEP must be signed by settlement authority {authority}, got {sender_addr}"
    fee_recipient = _escrow_fee_recipient(session, chain_id, block_height)
    if fee_recipient is None:
        return "ESCROW_FEE_SWEEP requires a fee recipient: set the escrow_fee_recipient chain parameter"
    if _to_ait_address(recipient or "") != fee_recipient:
        return f"ESCROW_FEE_SWEEP must pay {fee_recipient}, got {_to_ait_address(recipient or '')}"
    if block_version >= 23:
        # v23 sweep bound (residue + governed fee allowance, #1261) —
        # mirrors validate_transaction.
        job_id = (payload or {}).get("job_id", "") if isinstance(payload, dict) else ""
        if job_id:
            obligation = _escrow_obligation_state(
                session, chain_id, job_id, fee_cap_bps=_escrow_fee_cap_bps(session, chain_id, block_height)
            )
            if obligation["remaining"] is None:
                return f"ESCROW_FEE_SWEEP for {job_id} has an unbounded obligation — refusing"
            custody = _escrow_custody_balance(
                session, chain_id, job_id, block_version=block_version, block_height=block_height
            )
            sweepable = escrow_sweep_ceiling(custody, obligation["remaining"], obligation["fee_allowance"])
            if value > sweepable:
                return (
                    f"ESCROW_FEE_SWEEP for {job_id} exceeds sweepable {sweepable} "
                    f"(custody {custody}, remaining obligation {obligation['remaining']}, "
                    f"fee allowance {obligation['fee_allowance']})"
                )
    return None


def sender_authority_error(
    session: Session,
    chain_id: str,
    tx_type: str,
    sender: str,
    *,
    block_version: int,
    block_height: int | None = None,
    recipient: str = "",
    payload: Any = None,
    fee: int = 0,
    value: int = 0,
) -> str | None:
    """Why ``sender`` may not send ``tx_type`` under the rules of ``block_version``, or None when it may.

    ``block_version`` and ``block_height`` are those of the block the transaction would land in: the authority
    parameters resolve to the value in force at ``block_height`` (None means the current value). ``recipient`` is
    the transaction's ``to`` address — only ESCROW_FEE_SWEEP pins it (to the resolved fee recipient). ``payload``
    and ``fee`` are the transaction's own fields — from v12 a GOVERNANCE_EXECUTE ``parameter_change`` to an
    authority parameter must pass the same value check apply runs. Types that carry no sender authority and
    pre-v12 transactions return None.
    """
    sender_addr = _to_ait_address(sender or "")
    if tx_type == "GOVERNANCE_EXECUTE":
        return _governance_execute_authority_error(
            session,
            chain_id,
            sender_addr,
            payload,
            fee,
            block_version=block_version,
            block_height=block_height,
            tx_type=tx_type,
        )
    if tx_type in ("ESCROW_RELEASE", "ESCROW_REFUND") and block_version >= 3:
        return _escrow_settle_authority_error(
            session,
            chain_id,
            tx_type,
            sender_addr,
            payload,
            value,
            block_version=block_version,
            block_height=block_height,
        )
    if tx_type == "ESCROW_FEE_SWEEP" and block_version >= 11:
        return _escrow_fee_sweep_authority_error(
            session,
            chain_id,
            tx_type,
            sender_addr,
            recipient,
            payload,
            value,
            block_version=block_version,
            block_height=block_height,
        )
    return None
