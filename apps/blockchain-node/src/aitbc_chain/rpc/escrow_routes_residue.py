"""Manual escrow-residue settlement route (#3953).

``POST /rpc/escrow/{job_id}/residue-settle`` is the deliberate
settlement-authority path for released escrows whose custody residue no
automatic pass can ever prove — the ``EscrowChangePassUnprovenRows`` /
``EscrowFeeSweepPassUnprovenRows`` "operator-only" disposition. It pays the
residue with two *existing* authority-signed legs, so consensus apply rules
are unchanged and no version-height gate is needed:

* ``ESCROW_REFUND`` for ``buyer_change`` — apply pins the recipient to the
  lock sender and bounds the value by ``remaining_obligation`` (v23).
* ``ESCROW_FEE_SWEEP`` for ``fee`` — apply pins the recipient to
  ``escrow_fee_recipient`` and bounds the value by
  ``escrow_sweep_ceiling``.

Route-side guards mirror the apply bounds and the sweeps' own discipline:
the row must be released, ``recompute_release_proofs`` must fail (a provable
row belongs to the automatic passes), custody must equal the sealed-leg
residue exactly, the proposer mempool must be clean of settlement legs, and
the payload carries ``residue_disposition``/``reason``/``attestation``
markers — inert to consensus, durable audit on-chain. Row bookkeeping is
left to the existing heal/backfill paths, same as the fee sweep.

Import ``aitbc_chain.rpc.escrow_routes`` first (it wires this module into
the ``escrow_routes`` facade); this module is not meant to be imported
directly. All facade-owned names are reached via ``_er.`` so
monkeypatching ``escrow_routes.<name>`` stays visible.
"""

from __future__ import annotations

from typing import Any

from . import escrow_routes as _er
from .escrow_routes_submit import _upstream_error_detail

_RESIDUE_MARKER = "residue_disposition"
_MAX_REASON_LEN = 500
_MAX_ATTESTATION_LEN = 500


@_er.dataclass(frozen=True)
class _ResiduePlan:
    """A validated residue disposition: what may still be paid and to whom.

    ``buyer_change_units``/``fee_units`` are the *new* leg amounts — zero
    when an identical sealed leg already answers that half of the request
    (``prior_*_hash`` carries its hash instead).
    """

    job_id: str
    contract_id: str
    buyer: str
    provider: str
    buyer_change_units: int
    fee_units: int
    reason: str
    attestation: str | None
    custody_units: int
    remaining_obligation: int
    prior_refund_hash: str | None = None
    prior_sweep_hash: str | None = None


def _residue_legs(session: Any, job_id: str) -> dict[str, Any]:
    """Sealed escrow legs for ``job_id`` in the sweeps' accumulator shape."""
    from .escrow_settlement_sweeper_scan import _escrow_legs_by_job

    return _escrow_legs_by_job(session, [job_id]).get(job_id) or {
        "lock_units": 0,
        "release_values": [],
        "release_legs": [],
        "refund_values": [],
        "refund_tx_hash": None,
        "swept_units": 0,
        "latest_settlement_at": None,
        "min_settlement_height": None,
    }


def _unprovable_by_design(row: Any, legs: dict[str, Any]) -> bool:
    """True when ``recompute_release_proofs`` cannot prove the sealed legs.

    The same derivation ``_change_candidate_for_job``/``fee_sweep_candidates``
    use: recorded ``billed_legs`` plus #3946 payload-carried ``billed``. A row
    this proves is owned by the automatic passes — the manual path refuses it
    so it can never shortcut the accounting the passes enforce.
    """
    from ..contracts.escrow import DEFAULT_FEE_BPS, recompute_release_proofs

    if legs["lock_units"] <= 0 or not legs["release_values"]:
        return False
    bps = row.energy_fee_basis_points if row.energy_fee_basis_points is not None else DEFAULT_FEE_BPS
    proof = recompute_release_proofs(
        legs["release_legs"],
        row.billed_legs,
        fee_bps=bps,
        protected=bool(row.protected),
        credit_units=row.energy_provider_credit_units,
        net_floor_units=row.energy_net_floor_units,
        lock_units=legs["lock_units"],
    )
    return proof is None


def _sealed_residue_leg_hash(
    session: Any, job_id: str, tx_type: str, amount_units: int, reason: str, attestation: str | None
) -> str | None:
    """Hash of an identical sealed residue leg — the idempotent-replay answer.

    A disposition is identified by (job, leg kind, units, reason,
    attestation): replaying the same request returns the sealed hash instead
    of paying twice; a different split is a new disposition the caps bound.
    """
    from sqlmodel import select

    from ..models import Transaction

    for tx in session.exec(
        select(Transaction).where(
            Transaction.chain_id == _er._chain_id(),
            Transaction.type == tx_type,
            Transaction.status == "confirmed",
            Transaction.block_height.is_not(None),  # type: ignore[union-attr]
        )
    ):
        payload = tx.payload if isinstance(tx.payload, dict) else {}
        if payload.get("job_id") != job_id or not payload.get(_RESIDUE_MARKER):
            continue
        if (
            int(tx.value or 0) == amount_units
            and payload.get("reason") == reason
            and payload.get("attestation") == attestation
        ):
            return str(tx.tx_hash)
    return None


def _check_residue_caps(
    *,
    job_id: str,
    new_buyer_change: int,
    new_fee: int,
    remaining: int,
    fee_allowance: int,
    expected_custody: int,
) -> None:
    """Apply-time bounds on the NEW legs only.

    The refund leg pays at most the remaining obligation; the sweep leg's
    ceiling is evaluated on the post-refund state — custody and remaining
    both drop by the refund, so sweepable = (custody − B) − max(0,
    (remaining − B) − fee_allowance). These mirror what consensus apply
    will enforce when the legs seal.
    """
    if expected_custody <= 0:
        raise _er.HTTPException(
            status_code=409,
            detail=f"Escrow for job_id={job_id} has no custody residue left to disposition",
        )
    if new_buyer_change > remaining:
        raise _er.HTTPException(
            status_code=409,
            detail=f"buyer_change {new_buyer_change} exceeds remaining obligation {remaining} for job_id={job_id}",
        )
    post_refund_custody = expected_custody - new_buyer_change
    sweepable = post_refund_custody - max(0, remaining - new_buyer_change - fee_allowance)
    if new_fee > sweepable:
        raise _er.HTTPException(
            status_code=409,
            detail=f"fee {new_fee} exceeds sweepable {sweepable} for job_id={job_id}",
        )
    if new_buyer_change + new_fee > expected_custody:
        raise _er.HTTPException(
            status_code=409,
            detail=(
                f"disposition {new_buyer_change + new_fee} exceeds custody residue {expected_custody} for job_id={job_id}"
            ),
        )


def _residue_plan(
    session: Any,
    job_id: str,
    buyer_change_units: int,
    fee_units: int,
    reason: str,
    attestation: str | None,
) -> _ResiduePlan:
    """Validate the disposition against row, sealed legs and obligation state.

    Returns the plan: new leg amounts (zero where an identical sealed leg
    already answers that half) plus the prior leg hashes. Raises
    HTTPException on every refusal; nothing here guesses.
    """
    from ..models import Escrow
    from ..state.state_transition import (
        _escrow_fee_cap_bps,
        _escrow_lock_beneficiaries,
        _escrow_obligation_state,
    )

    row = session.get(Escrow, job_id)
    if row is None:
        raise _er.HTTPException(status_code=404, detail=f"No escrow row found for job_id={job_id}")
    if row.released_at is None:
        raise _er.HTTPException(
            status_code=409,
            detail=f"Escrow for job_id={job_id} is not released — residue-settle only dispositions released rows",
        )
    legs = _residue_legs(session, job_id)
    if legs["lock_units"] <= 0 or not legs["release_values"]:
        raise _er.HTTPException(
            status_code=409,
            detail=f"Escrow for job_id={job_id} has no sealed release legs — nothing proves a residue exists",
        )
    if not _unprovable_by_design(row, legs):
        raise _er.HTTPException(
            status_code=409,
            detail=(
                f"Escrow for job_id={job_id} is provable by recompute_release_proofs — "
                "the automatic change/fee passes own this row; residue-settle is for unprovable-by-design rows only"
            ),
        )
    chain_id = _er._chain_id()
    cap_bps = _escrow_fee_cap_bps(session, chain_id, None)
    obligation = _escrow_obligation_state(session, chain_id, job_id, fee_cap_bps=cap_bps)
    if obligation["unbounded"] or obligation["remaining"] is None:
        raise _er.HTTPException(
            status_code=409,
            detail=f"Escrow obligation for job_id={job_id} is unbounded — cannot cap the disposition",
        )
    remaining = int(obligation["remaining"])
    fee_allowance = int(obligation["fee_allowance"])
    # Custody the chain will actually debit: sealed legs are the only
    # evidence — a mismatch means a leg the scan cannot see, so refuse.
    expected_custody = legs["lock_units"] - sum(legs["release_values"]) - sum(legs["refund_values"]) - legs["swept_units"]
    # Idempotent replay, per leg: an identical sealed leg (same kind,
    # units, reason, attestation) answers that half of the request with its
    # hash — only the unmatched remainder is a new disposition the caps
    # below bound. Checked before the caps so a full replay is not refused
    # by the obligation its own first run already consumed.
    prior_refund = (
        _sealed_residue_leg_hash(session, job_id, "ESCROW_REFUND", buyer_change_units, reason, attestation)
        if buyer_change_units > 0
        else None
    )
    prior_sweep = (
        _sealed_residue_leg_hash(session, job_id, "ESCROW_FEE_SWEEP", fee_units, reason, attestation)
        if fee_units > 0
        else None
    )
    new_buyer_change = 0 if prior_refund else buyer_change_units
    new_fee = 0 if prior_sweep else fee_units
    if new_buyer_change <= 0 and new_fee <= 0:
        # Both halves already settled — nothing left to cap or sign.
        return _ResiduePlan(
            job_id=job_id,
            contract_id=getattr(row, "contract_id", None) or "",
            buyer="",
            provider="",
            buyer_change_units=0,
            fee_units=0,
            reason=reason,
            attestation=attestation,
            custody_units=expected_custody,
            remaining_obligation=remaining,
            prior_refund_hash=prior_refund,
            prior_sweep_hash=prior_sweep,
        )
    _check_residue_caps(
        job_id=job_id,
        new_buyer_change=new_buyer_change,
        new_fee=new_fee,
        remaining=remaining,
        fee_allowance=fee_allowance,
        expected_custody=expected_custody,
    )
    # The refund leg's recipient is pinned by apply to the lock sender;
    # resolve it across all sealed locks the same way validation does.
    beneficiary, ambiguous = _escrow_lock_beneficiaries(session, chain_id, job_id, "ESCROW_REFUND")
    if ambiguous or not beneficiary:
        raise _er.HTTPException(
            status_code=409,
            detail=f"Escrow refund beneficiary for job_id={job_id} is ambiguous — cannot name the buyer leg recipient",
        )
    provider = row.provider or ""
    contract_id = getattr(row, "contract_id", None) or ""
    return _ResiduePlan(
        job_id=job_id,
        contract_id=contract_id,
        buyer=beneficiary,
        provider=provider,
        buyer_change_units=new_buyer_change,
        fee_units=new_fee,
        reason=reason,
        attestation=attestation,
        custody_units=expected_custody,
        remaining_obligation=remaining,
        prior_refund_hash=prior_refund,
        prior_sweep_hash=prior_sweep,
    )


def _residue_payload(plan: _ResiduePlan, tx_type: str, buyer: str, provider: str) -> dict[str, Any]:
    """Signed payload for a residue leg — action stays canonical so the
    sealed-leg accounting reads it unchanged; the marker keys are the
    operator audit trail (inert to consensus, which reads only job_id)."""
    payload: dict[str, Any] = {
        "action": "escrow_refund" if tx_type == "ESCROW_REFUND" else "escrow_fee_sweep",
        "job_id": plan.job_id,
        "contract_id": plan.contract_id,
        _RESIDUE_MARKER: True,
        "reason": plan.reason,
    }
    if plan.attestation:
        payload["attestation"] = plan.attestation
    if tx_type == "ESCROW_REFUND":
        payload["buyer_escrow_addr"] = buyer
        payload["provider_escrow_addr"] = provider
    return payload


async def _submit_residue_leg_tx(
    plan: _ResiduePlan,
    tx_type: str,
    amount_units: int,
    recipient: str,
) -> str | None:
    """Sign and submit one residue leg; returns the tx hash or None.

    Same signing path as the settlement helpers (``_submit_market_signed``
    sealed+mempool nonce lookahead, one nonce-refusal re-sign) but without
    their blanket per-type dedup — the route already deduped on the residue
    marker and the obligation bound, and a *second deliberate* disposition
    must be submittable.
    """
    settlement_key = _er._get_settlement_key()
    settlement_address = _er._get_settlement_address()
    if not settlement_key or not settlement_address:
        _er._logger.warning("ESCROW residue leg skipped for job_id=%s: settlement key/address not configured", plan.job_id)
        return None
    sender = settlement_address
    if tx_type == "ESCROW_REFUND":
        if _er._to_canonical(plan.buyer) == _er._to_canonical(_er._NODE_WALLET):
            _er._logger.error("ESCROW residue refund skipped: buyer leg resolves to the node wallet (job_id=%s)", plan.job_id)
            return None
        to = _er._resolve_chain_account(plan.buyer)
        if not to:
            _er._logger.error("ESCROW residue refund skipped: buyer account does not resolve (job_id=%s)", plan.job_id)
            return None
    else:
        to = recipient
    tx = {
        "from": sender,
        "to": to,
        "amount": amount_units,
        "fee": _er._fee_for(amount_units),
        "type": tx_type,
        "chain_id": _er._chain_id(),
        "payload": _residue_payload(plan, tx_type, plan.buyer, plan.provider),
    }
    resp, _nonce = await _er._submit_market_signed(
        tx, sender=sender, settlement_key=settlement_key, job_id=plan.job_id, label=tx_type
    )
    if resp is None:
        return None
    if resp.status_code in (200, 201):
        result = resp.json()
        raw = result.get("transaction_hash")
        return str(raw) if raw else None
    _er._logger.error(
        "ESCROW residue leg rejected %s for job_id=%s type=%s amount=%s: %s",
        resp.status_code,
        plan.job_id,
        tx_type,
        amount_units,
        resp.text[:200],
    )
    detail = f"{tx_type} residue leg rejected by the chain for job_id={plan.job_id}: {_upstream_error_detail(resp)}"
    raise _er.HTTPException(status_code=503, detail=detail)


async def residue_settle_plan(
    job_id: str,
    buyer_change_units: int,
    fee_units: int,
    reason: str,
    attestation: str | None,
) -> _ResiduePlan:
    """Run the sync plan on a session."""

    def _plan() -> _ResiduePlan:
        with _er.session_scope() as session:
            return _residue_plan(session, job_id, buyer_change_units, fee_units, reason, attestation)

    return await _er.run_in_threadpool(_plan)


def _parse_reason_attestation(body: dict[str, Any]) -> tuple[str, str | None]:
    """``reason`` is mandatory — the operator's recorded justification carried
    in the signed payload. ``attestation`` is optional free-form evidence."""
    reason = body.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise _er.HTTPException(
            status_code=400, detail="reason is required — the operator justification is part of the audit trail"
        )
    reason = reason.strip()
    if len(reason) > _MAX_REASON_LEN:
        raise _er.HTTPException(status_code=400, detail=f"reason must be at most {_MAX_REASON_LEN} characters")
    attestation = body.get("attestation")
    if attestation is None:
        return reason, None
    if not isinstance(attestation, str) or not attestation.strip():
        raise _er.HTTPException(status_code=400, detail="attestation must be a non-empty string when supplied")
    attestation = attestation.strip()
    if len(attestation) > _MAX_ATTESTATION_LEN:
        raise _er.HTTPException(status_code=400, detail=f"attestation must be at most {_MAX_ATTESTATION_LEN} characters")
    return reason, attestation


def _positive_units(body: dict[str, Any], field: str) -> int:
    """One optional AIT-decimal amount quantized to whole compute-units."""
    raw = body.get(field)
    if raw is None:
        return 0
    try:
        dec = _er.Decimal(str(raw))
    except (_er.InvalidOperation, ValueError, TypeError):
        raise _er.HTTPException(status_code=400, detail=f"{field} must be a decimal number") from None
    if not dec.is_finite() or dec <= 0:
        raise _er.HTTPException(status_code=400, detail=f"{field} must be a positive finite decimal")
    units = _er.ait_to_units(dec)
    if units <= 0:
        raise _er.HTTPException(status_code=400, detail=f"{field} is below one billable compute-unit")
    return units


def parse_residue_request(body: dict[str, Any] | None) -> tuple[int, int, str, str | None]:
    """Validate the request body; returns (buyer_change_units, fee_units, reason, attestation).

    Amounts arrive as AIT decimals like the release route's ``amount`` and
    are quantized to whole compute-units — sub-unit precision cannot be paid
    on-chain. ``reason`` is mandatory: it is the operator's recorded
    justification, carried in the signed payload.
    """
    body = body or {}
    reason, attestation = _parse_reason_attestation(body)
    buyer_change_units = _positive_units(body, "buyer_change")
    fee_units = _positive_units(body, "fee")
    if buyer_change_units <= 0 and fee_units <= 0:
        raise _er.HTTPException(status_code=400, detail="at least one of buyer_change or fee must be positive")
    return buyer_change_units, fee_units, reason, attestation


async def residue_settle(job_id: str, body: dict[str, Any] | None) -> dict[str, Any]:
    """Body of ``POST /escrow/{job_id}/residue-settle`` after auth (#3953).

    Order: row/proof/cap validation → proposer-mempool pending guard →
    custody equality probe → refund leg → sweep leg. The sweep is submitted
    only after the refund leg is accepted, so the fee is never taken while
    the buyer change is unpaid. Both legs are advisory to the caller: the
    route returns their hashes; sealing is verified by the caller.

    The whole disposition runs inside ``escrow_mutation`` (#4204): the plan
    is re-derived under the per-job lock, so a concurrent identical request
    queues behind this one and then either replays the now-sealed legs or
    is refused by the pending-mempool guard — it can never submit a second
    set of legs for the same residue.
    """
    _er._require_settlement_signing(job_id, "ESCROW_RESIDUE_SETTLE")
    try:
        async with _er.escrow_mutation(job_id, _er.session_scope):
            # Same gates as the settlement routes: the lock must be sealed before a
            # settlement leg can apply, and a v2-era lock is operator-repair only —
            # a residue leg on it would debit the authority's float, not custody.
            await _er._ensure_lock_sealed(job_id)
            await _er._refuse_v2_lock(job_id)
            buyer_change_units, fee_units, reason, attestation = parse_residue_request(body)

            plan = await residue_settle_plan(job_id, buyer_change_units, fee_units, reason, attestation)
            if plan.buyer_change_units <= 0 and plan.fee_units <= 0:
                return {
                    "success": True,
                    "job_id": job_id,
                    "message": "Identical residue disposition already settled on-chain",
                    "refund_tx_hash": plan.prior_refund_hash,
                    "fee_sweep_tx_hash": plan.prior_sweep_hash,
                }

            # Pending guard, identical contract to the sweeps: fail closed when the
            # proposer mempool is unprobeable or holds any settlement-authority or
            # ESCROW_* tx — a manual leg must never share a mempool window with a
            # route settlement or a pass submission (nonce collision / double window).
            from .escrow_settlement_sweeper_scan import _pending_blocks_authority, _proposer_pending_txs

            pending = await _proposer_pending_txs()
            if pending is None:
                raise _er.HTTPException(
                    status_code=503,
                    detail="Proposer mempool probe failed — residue-settle refuses to sign on an unverified empty window",
                )
            authority = (_er._get_settlement_address() or "").lower()
            if authority and _pending_blocks_authority(pending, authority):
                raise _er.HTTPException(
                    status_code=409,
                    detail="A settlement-authority or escrow transaction is pending in the proposer mempool — retry after it seals",
                )

            # Custody must equal the sealed-leg residue exactly; a mismatch means a
            # leg the scan cannot see and the disposition would be a guess.
            custody = await _er._escrow_custody_balance(job_id)
            if custody is None:
                raise _er.HTTPException(status_code=503, detail="Custody balance probe failed — cannot verify the residue")
            if custody != plan.custody_units:
                raise _er.HTTPException(
                    status_code=409,
                    detail=(
                        f"Custody balance {custody} does not equal the sealed-leg residue "
                        f"{plan.custody_units} for job_id={job_id} — refusing to disposition on unproven funds"
                    ),
                )

            return await _disposition_legs(job_id, plan, reason, attestation)
    except _er.EscrowBusy:
        raise _er._escrow_busy(job_id) from None


async def _disposition_legs(job_id: str, plan: _ResiduePlan, reason: str, attestation: str | None) -> dict[str, Any]:
    """Submit the refund leg, then the sweep leg; return the route response.

    The sweep is submitted only after the refund leg is accepted, so the
    fee is never taken while the buyer change is unpaid. A half-sealed
    prior leg is reused, never resubmitted.
    """
    refund_tx_hash: str | None = plan.prior_refund_hash
    if plan.buyer_change_units > 0 and not refund_tx_hash:
        refund_tx_hash = await _submit_residue_leg_tx(plan, "ESCROW_REFUND", plan.buyer_change_units, plan.buyer)
        if not refund_tx_hash:
            raise _er.HTTPException(
                status_code=502, detail="Residue refund leg was not accepted by the chain; the fee leg was not submitted"
            )

    sweep_tx_hash: str | None = plan.prior_sweep_hash
    if plan.fee_units > 0 and not sweep_tx_hash:
        recipient = _er._fee_sweep_recipient()
        if not recipient:
            raise _er.HTTPException(
                status_code=503,
                detail="ESCROW_FEE_RECIPIENT / escrow_fee_recipient is not configured — the fee leg cannot name its payee",
            )
        sweep_tx_hash = await _submit_residue_leg_tx(plan, "ESCROW_FEE_SWEEP", plan.fee_units, recipient)
        if not sweep_tx_hash:
            # The refund leg already went out — report partial disposition
            # honestly rather than claiming failure.
            _er._logger.error(
                "ESCROW residue settle partial for job_id=%s: refund=%s submitted, fee leg failed",
                job_id,
                refund_tx_hash,
            )
            return {
                "success": False,
                "job_id": job_id,
                "message": "Residue refund leg submitted but the fee leg failed — re-run residue-settle for the fee remainder",
                "refund_tx_hash": refund_tx_hash,
                "fee_sweep_tx_hash": None,
            }

    _er._logger.warning(
        "MANUAL ESCROW RESIDUE settled for job_id=%s: buyer_change=%s fee=%s custody=%s "
        "remaining_obligation=%s refund_tx=%s sweep_tx=%s reason=%s attestation=%s",
        job_id,
        plan.buyer_change_units,
        plan.fee_units,
        plan.custody_units,
        plan.remaining_obligation,
        refund_tx_hash,
        sweep_tx_hash,
        reason,
        attestation,
    )
    return {
        "success": True,
        "job_id": job_id,
        "message": "Residue disposition legs submitted",
        "refund_tx_hash": refund_tx_hash,
        "fee_sweep_tx_hash": sweep_tx_hash,
        "buyer_change_units": plan.buyer_change_units,
        "fee_units": plan.fee_units,
        "custody_units": plan.custody_units,
        "remaining_obligation": plan.remaining_obligation,
    }
