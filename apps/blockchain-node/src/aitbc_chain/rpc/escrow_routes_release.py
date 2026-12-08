"""Escrow release read/settle path for the escrow RPC split (#1867 pure-move).

Import ``aitbc_chain.rpc.escrow_routes`` first (it wires these
modules into the ``escrow_routes`` facade); this module is not meant to be
imported directly. All facade-owned names are reached via ``_er.`` so
monkeypatching ``escrow_routes.<name>`` stays visible."""

from __future__ import annotations

from typing import NamedTuple, cast

from . import escrow_routes as _er


def _read_release_row(job_id: str) -> _er.Escrow | None:
    """The escrow row, healed from the chain and detached for the guards' reads."""
    with _er.session_scope() as session:
        record = session.get(_er.Escrow, job_id)
        if record is not None:
            # Heal before the guards read the row: a release whose change leg
            # was mined last reads back as a refund until it is reconciled,
            # and would be rejected here as already refunded.
            _er.backfill_settlement_legs(session, record)
            # backfill may commit and expire the row's attrs; refresh
            # reloads them so the expunged instance keeps its values for
            # the detached reads below.
            session.refresh(record)
            session.expunge(record)
        return record


async def _already_released_result(
    job_id: str, request: dict[str, _er.Any], record: _er.Escrow, released_at: _er.datetime
) -> dict[str, _er.Any]:
    """The stored result for a release that already happened, re-offering the follow-ups
    a retry exists for (custody-residue sweep, RECEIPT_CLAIM)."""
    # The DB may not have stored the release tx hash (legacy rows), so
    # look it up on-chain before returning a stale/empty job_tx_hash.
    existing_release = await _er._find_existing_release(job_id)
    if existing_release and not record.release_tx_hash:

        def _fill_release_hash() -> None:
            with _er.session_scope() as session:
                row = session.get(_er.Escrow, job_id)
                if row is not None:
                    row.release_tx_hash = existing_release
                    session.add(row)
                    session.commit()

        await _er.run_in_threadpool(_fill_release_hash)
    release_tx_hash = record.release_tx_hash or existing_release or record.job_tx_hash or ""
    # v11: re-offer the custody-residue sweep for an already-released
    # job — the retry surface for residue a pass or earlier attempt
    # left behind. Deduped on-chain; residue derived from sealed
    # chain legs, provable only. The sweep is itself async and reads the
    # expunged row's frozen attrs; it gets a fresh session for its
    # sealed-leg queries.
    with _er.session_scope() as session:
        await _er._retry_sweep_released_escrow(job_id, record, session)
    # #687: re-offer the RECEIPT_CLAIM for an already-released job —
    # the retry surface for a claim the earlier release call could
    # not land. Deduped on-chain; never fails this route.
    claim_tx_hash = await _er._submit_receipt_claim_tx(
        request.get("receipt"), job_id, getattr(record, "contract_id", None) or "", record.provider
    )
    return {
        "success": True,
        "contract_id": getattr(record, "contract_id", None) or "",
        "job_id": job_id,
        "message": "Escrow already released",
        "receipt_claim_tx_hash": claim_tx_hash,
        "released_amount": _er._settled_leg_ait(record.released_amount, record.released_at, record.amount),
        "refunded_amount": _er._settled_leg_ait(record.refunded_amount, None, record.amount),
        "refund_tx_hash": record.refund_tx_hash,
        "tx_hash": release_tx_hash,
        "released_at": released_at.isoformat(),
    }


@_er.dataclass(frozen=True)
class _ReleasePlan:
    """What the locked read found: the row (None if there is none) and the contract to settle."""

    escrow_record: _er.Escrow | None
    contract_id: str


async def _release_read_locked(
    mgr: _er.Any, job_id: str, request: dict[str, _er.Any]
) -> dict[str, _er.Any] | _er._ReleasePlan:
    """Read the row under the escrow's cross-worker lock (#780): the stored result for a
    release that already happened, else what the settle step needs.

    The sealed-lock and v2-era gates sit between this and the settle step, in the
    route, so they stay on the route's own error list in the published OpenAPI spec.
    """
    # Reconciliation/duplicate release handling: if the row is already released,
    # return the stored result without resubmitting.
    escrow_record: _er.Escrow | None = None
    try:
        record = await _er.run_in_threadpool(_er._read_release_row, job_id)
        escrow_record = record
        if record and record.refunded_at is not None:
            raise _er.HTTPException(
                status_code=409,
                detail=f"Escrow for job_id={job_id} has already been refunded",
            )
        if record and record.released_at is not None:
            return await _er._already_released_result(job_id, request, record, record.released_at)
        # ``settlement_failed`` is a demoted dead mark, not a settled row:
        # it reaches the gate below and re-drives like a locked row (the
        # v2-era guard still applies to its lock).
        if record is not None and record.status not in (None, "locked", "settlement_failed"):
            raise _er.HTTPException(
                status_code=409,
                detail=f"Escrow for job_id={job_id} is not locked (status={record.status})",
            )
    except _er.HTTPException:
        raise
    except _er._DB_PROBE_ERRORS as e:
        # #4404: an unreadable escrow row must not read as "no row" — the
        # refunded/released/status guards below would be skipped and the
        # route would settle on top of an unknown state. Fail closed; the
        # caller retries.
        _er._logger.warning("Failed to check escrow release state: %s", e)
        raise _er.HTTPException(
            status_code=503,
            detail="escrow state read failed; retry",
            headers={"Retry-After": "5"},
        ) from e

    contract_id = await _er._find_contract_id(mgr, job_id)
    if contract_id is None:
        raise _er.HTTPException(status_code=404, detail=f"No escrow contract found for job_id={job_id}")
    return _er._ReleasePlan(escrow_record, contract_id)


async def _release_settle_locked(
    mgr: _er.Any,
    job_id: str,
    request: dict[str, _er.Any],
    requested_amount: _er.Decimal | None,
    plan: _er._ReleasePlan,
    txn: _er.EscrowMutation,
) -> dict[str, _er.Any]:
    """Settle the release on-chain and record it, still holding the escrow's lock (#780).

    The impl marks the cached contract JOB_COMPLETED before the guards run;
    any raise that follows must not leave that mark behind, or a later
    refund on this worker reads a completed job that never settled
    (ESCROW-CACHE-STUCK-JOB-COMPLETED-1, #833). Evict on every error exit —
    the rebuild then reads the row, which is the truth either way.
    """
    try:
        return await _er._release_settle_locked_impl(mgr, job_id, request, requested_amount, plan, txn)
    # settle must evict the cached contract on ANY failure before re-raising
    except Exception:  # noqa: BLE001
        if plan.contract_id in mgr.escrow_contracts:
            mgr.evict_contract(plan.contract_id)
        raise


async def _release_prepare_contract(mgr: _er.Any, job_id: str, plan: _er._ReleasePlan, job_tx_hash: _er.Any) -> _er.Any:
    """Verify the supplied job_tx_hash proof and mark the cached contract JOB_COMPLETED."""
    escrow_record = plan.escrow_record
    contract_id = plan.contract_id
    contract = mgr.escrow_contracts.get(contract_id)
    # #1929: a supplied job_tx_hash must resolve to a sealed software_job
    # record bound to this escrow before any settlement state is touched.
    # Verify-when-present — omitting the hash keeps the legacy path.
    if job_tx_hash:
        buyer = getattr(escrow_record, "buyer", "") or (contract.client_address if contract else "")
        provider = getattr(escrow_record, "provider", "") or (contract.agent_address if contract else "")
        await _er._verify_job_tx_proof(str(job_tx_hash), job_id, buyer, provider)
    if contract:
        for ms in contract.milestones:
            ms["completed"] = True
            ms["verified"] = True
        from ..contracts.escrow import EscrowState

        contract.state = EscrowState.JOB_COMPLETED
    return contract


def _check_protected_release_terms(escrow_record: _er.Escrow, contract: _er.Any) -> None:
    """Enforce the frozen quote's asset/scale and apply its fee rate and provider credit."""
    # §4.3: enforce that the settlement asset and unit scale match the
    # frozen quote. A protected rental was priced in a specific asset at a
    # specific scale; releasing in a different asset or scale would
    # silently change the economic terms.
    if escrow_record.energy_settlement_asset and escrow_record.energy_settlement_asset != "AITBC":
        raise _er.HTTPException(
            status_code=422,
            detail=f"Protected escrow settlement asset {escrow_record.energy_settlement_asset} is not supported for native release",
        )
    if escrow_record.energy_settlement_unit_scale is not None:
        if escrow_record.energy_settlement_unit_scale != _er.UNITS_PER_AIT:
            raise _er.HTTPException(
                status_code=422,
                detail=f"Protected escrow settlement unit scale {escrow_record.energy_settlement_unit_scale} does not match native scale {_er.UNITS_PER_AIT}",
            )
    if contract and escrow_record.energy_fee_basis_points is not None:
        contract.fee_rate = _er.Decimal(escrow_record.energy_fee_basis_points) / _er.Decimal(10000)
    if contract and escrow_record.energy_provider_credit_units is not None:
        contract.energy_provider_credit_units = escrow_record.energy_provider_credit_units
        contract.energy_net_floor_units = escrow_record.energy_net_floor_units


def _apply_release_energy_floor(
    mgr: _er.Any, escrow_record: _er.Escrow, contract: _er.Any, released_amount: _er.Decimal, contract_id: str
) -> _er.Decimal:
    """Bump the settled amount up to the frozen provider credit, never below the energy floor."""
    # E1: ensure the provider receives at least the frozen credit, never below
    # the energy floor. Bump the settled amount up to the exact signed target.
    # Caller guarantees protected + non-None credit units (same guard the
    # inline original enforced); cast documents that invariant for mypy.
    target_ait = _er.units_to_ait(cast(int, escrow_record.energy_provider_credit_units))
    if released_amount < target_ait:
        released_amount = target_ait
        if contract:
            contract.released_amount = target_ait
    if escrow_record.energy_net_floor_units is not None:
        floor_ait = _er.units_to_ait(escrow_record.energy_net_floor_units)
        if released_amount < floor_ait:
            mgr.evict_contract(contract_id)
            raise _er.HTTPException(
                status_code=422,
                detail="Protected escrow release would underpay the energy floor",
            )
    return released_amount


def _release_leg_amounts(
    escrow_record: _er.Escrow | None,
    contract: _er.Any,
    requested_amount: _er.Decimal | None,
    released_amount: _er.Decimal,
    job_id: str,
) -> tuple[_er.Decimal, _er.Decimal, int]:
    """Derive the billed gross, owed change, and the sealed leg's compute-units.

    Returns ``(released_amount, unbilled_amount, billed_units)``; ``released_amount``
    is re-anchored to the recomputed leg value.
    """
    # What the buyer locked but the job did not consume. release_payment clamps an
    # over-estimate to the lock, so this is never negative.
    # sum()'s no-start-value overload types as "T | Literal[0]" (its empty-iterable
    # fallback is int 0), which mypy then propagates as "Decimal | int" through
    # billed_gross/unbilled_amount into the refund call below. Passing an explicit
    # Decimal start pins the type and makes an empty milestones list (which
    # create_contract never actually produces) return Decimal(0) instead of int 0.
    locked_total = (
        sum((_er.Decimal(str(ms["amount"])) for ms in contract.milestones), _er.Decimal(0)) if contract else _er.Decimal(0)
    )
    billed_gross = locked_total if requested_amount is None else min(requested_amount, locked_total)
    unbilled_amount = locked_total - billed_gross
    # A7d: the sealed leg value is derived on whole compute-units by the
    # same integer formula the settlement passes recompute with — the
    # Decimal AIT path can cross an exact .5 rounding boundary and would
    # leave the row permanently unproven.
    from ..contracts.escrow import DEFAULT_FEE_BPS, expected_release_units

    billed_units = _er.ait_to_units(billed_gross)
    # A7e: mirror the contract side — it only honors the row's quoted
    # fee rate when the row is protected (escrow.py create/load paths
    # all gate on record.protected). An unprotected row carrying
    # energy_fee_basis_points must bill the default rate.
    record_protected = bool(escrow_record.protected) if escrow_record else False
    fee_bps = (
        escrow_record.energy_fee_basis_points
        if record_protected and escrow_record is not None and escrow_record.energy_fee_basis_points is not None
        else DEFAULT_FEE_BPS
    )
    release_units = expected_release_units(
        billed_units,
        fee_bps=fee_bps,
        protected=record_protected,
        credit_units=escrow_record.energy_provider_credit_units if escrow_record else None,
    )
    if _er.ait_to_units(released_amount) != release_units:
        # Pathological divergence (e.g. an earlier milestone payout left
        # contract.released_amount above billable−fee): sign the
        # provable billed-derived value, not the contract's residue.
        _er._logger.warning(
            "Escrow release leg for job_id=%s: contract released_amount %s units != recomputed %s — signing the recomputed value",
            job_id,
            _er.ait_to_units(released_amount),
            release_units,
        )
    return _er.units_to_ait(release_units), unbilled_amount, billed_units


class _ReleaseLegPlan(NamedTuple):
    """What this release call may still pay on-chain (#3502)."""

    leg_amount: _er.Decimal
    sealed_release_hash: str | None
    cumulative_units: int | None


def _release_leg_plan(job_id: str, released_amount: _er.Decimal) -> _ReleaseLegPlan | None:
    """Delta this release leg may still pay, from the sealed chain legs.

    ``released_amount`` is the cumulative provider entitlement (billed
    gross less fee). Submitting it verbatim re-pays every earlier sealed
    release leg — the v23 obligation bound then rejects the tx and the
    row marks a dead hash (AUDIT-AC-MONEY-ESCROW-RELEASE-AMOUNT-
    DOUBLECOUNT-1). The leg amount is the unpaid delta:
    ``min(entitlement − sealed releases, locked − settled)`` — never more
    than the chain's remaining obligation and never more than the
    provider is still owed. ``cumulative_units`` is the sealed-plus-leg
    total for row bookkeeping.

    Returns ``None`` when the sealed-leg view is unavailable: the caller
    falls back to the cumulative figure — the apply-time obligation bound
    still refuses an overpay — rather than blocking settlement on a
    lookup failure.
    """
    from ..contracts.escrow import settlement_legs_from_chain

    try:
        with _er.session_scope() as session:
            legs = settlement_legs_from_chain(session, job_id)
    # lookup failure defers to the chain bound, never raises into release
    except Exception as e:  # noqa: BLE001
        _er._logger.warning("release leg plan: sealed-leg lookup failed for job_id=%s: %s", job_id, e)
        return None
    if not legs:
        # No sealed settlement legs — first release: cumulative == delta.
        return _ReleaseLegPlan(leg_amount=released_amount, sealed_release_hash=None, cumulative_units=None)
    target_units = _er.ait_to_units(released_amount)
    sealed_release = int(legs.get("released_amount") or 0)
    sealed_refund = int(legs.get("refunded_amount") or 0)
    locked = int(legs.get("locked_amount") or 0)
    remaining_obligation = locked - sealed_release - sealed_refund
    leg_units = min(target_units - sealed_release, remaining_obligation)
    return _ReleaseLegPlan(
        leg_amount=_er.units_to_ait(max(leg_units, 0)),
        sealed_release_hash=legs.get("release_tx_hash"),
        cumulative_units=sealed_release + max(leg_units, 0),
    )


def _release_unsettled_result(
    mgr: _er.Any, contract_id: str, job_id: str, provider_addr: str, released_amount: _er.Decimal
) -> dict[str, _er.Any]:
    """Roll back and report a release whose payment leg could not be settled on-chain."""
    mgr.evict_contract(contract_id)
    _er._logger.error(
        "Escrow release NOT settled on-chain: contract_id=%s job_id=%s provider=%s amount=%s. "
        "The release was rolled back so it can be retried.",
        contract_id,
        job_id,
        provider_addr,
        released_amount,
    )
    return {
        "success": False,
        "contract_id": contract_id,
        "job_id": job_id,
        "message": "Escrow release could not be settled on-chain; the provider was not paid",
        "released_amount": str(released_amount),
        "refunded_amount": "0",
        "refund_tx_hash": None,
        "tx_hash": None,
        "settlement_status": "unsettled",
        "released_at": None,
        "reinvest_amount": "0",
        "reinvest_stake_id": None,
    }


def _release_inflight_result(contract_id: str, job_id: str, tx_hash: str, leg_amount: _er.Decimal) -> dict[str, _er.Any]:
    """Report a release leg that was admitted but has not sealed yet (#4491).

    This is deliberately NOT a success payload: the row is unmarked, nothing
    is settled, and callers must not record the release as done — but it is
    not a failure either: the mutation is in flight exactly once, and a
    retry dedups to the same hash rather than double-submitting. The route
    surfaces it as 202 Accepted; ``success`` stays false so a consumer that
    predates the inflight contract fails safe into its old retry path
    instead of marking a dead tx as settled.
    """
    return {
        "success": False,
        "inflight": True,
        "contract_id": contract_id,
        "job_id": job_id,
        "message": "escrow release leg submitted and admitted; settlement pending seal",
        "released_amount": "0",
        "refunded_amount": "0",
        "refund_tx_hash": None,
        "tx_hash": tx_hash,
        "leg_amount": str(leg_amount),
        "settlement_status": "inflight",
        "released_at": None,
        "reinvest_amount": "0",
        "reinvest_stake_id": None,
    }


def _release_reinvest(
    request: dict[str, _er.Any], provider_addr: str, released_amount: _er.Decimal, job_id: str
) -> tuple[str | None, _er.Decimal]:
    """Best-effort auto-reinvestment of a share of the released amount; returns (stake_id, amount)."""
    # Reinvestment must be paid to the escrow's recorded provider; the caller must
    # not be able to name an arbitrary stake address (CHOKE-POINT).
    reinvest_address = provider_addr
    auto_reinvest_pct = request.get("auto_reinvest_pct")
    reinvest_stake_id = None
    reinvest_amount = _er.Decimal(0)
    if auto_reinvest_pct and reinvest_address and released_amount > 0:
        try:
            pct = _er.Decimal(str(auto_reinvest_pct))
            if 0 < pct <= 100:
                reinvest_amount_ait = (released_amount * pct / 100).quantize(_er.Decimal("0.00000001"))
                if reinvest_amount_ait > 0:
                    reinvest_amount_units = _er.ait_to_units(reinvest_amount_ait)
                    if reinvest_amount_units > 0:
                        reinvest_stake_id = _er._auto_stake(reinvest_address, reinvest_amount_units, _er._chain_id(), job_id)
                        # Report the amount only when a stake actually came
                        # back — _auto_stake is retired (v9) and returns None,
                        # and callers record reinvest_amount as "scheduled"
                        # when it is non-zero without a stake id (#2663).
                        if reinvest_stake_id is not None:
                            reinvest_amount = reinvest_amount_ait
                    _er._logger.info(
                        "Escrow reinvestment: job_id=%s stake_id=%s amount=%s pct=%s",
                        job_id,
                        reinvest_stake_id,
                        reinvest_amount,
                        pct,
                    )
        except (ArithmeticError, RuntimeError, ValueError, TypeError, AttributeError, KeyError) as e:
            _er._logger.warning("Failed to auto-reinvest for job %s: %s", job_id, e)
    return reinvest_stake_id, reinvest_amount


def _release_row_update(
    record: _er.Escrow,
    *,
    contract_id: str,
    tx_hash: str | None,
    billed_units: int,
    job_tx_hash: _er.Any,
    released_amount: _er.Decimal,
    released_at: _er.datetime,
) -> _er.datetime:
    """Apply the settled-release columns to the escrow row; returns the released_at to report."""
    # A settlement_failed row carries the dead hash from the mark
    # the sweeper demoted; this re-drive's hash must replace it or
    # the row would keep pointing at the corpse. Other statuses
    # keep fill-if-empty: a settled row's original hash is fact.
    was_failed = record.status == "settlement_failed"
    # A reconciliation retry re-releases an escrow that already settled,
    # and _submit_payment_tx hands back the transaction that settled it.
    # Keep the original timestamp: it is when the provider was actually
    # paid. Overwriting it would date the payment to the retry instead.
    if record.released_at is not None:
        released_at = record.released_at
    else:
        record.released_at = released_at
    record.status = "released"
    record.state = _er.EscrowState.RELEASED.value
    if record.contract_id is None:
        record.contract_id = contract_id
    # The provider can never be owed more than the locked amount; a retried
    # release after an ambiguous submit must not record more than was locked
    # (#2376 — released_amount showed 0.975 against a 0.5 lock).
    released_units = _er.ait_to_units(released_amount)
    record.released_amount = min(released_units, record.amount) if record.amount else released_units
    # refunded_amount/refund_tx_hash stay untouched: the change
    # pass marks them only from a sealed ESCROW_REFUND leg.
    if tx_hash:
        # A7: record the billed gross this submission consumed,
        # keyed by the leg's own hash — the passes prove the
        # sealed release by recomputing the route's fee rule
        # from it. A dropped leg's entry orphans (its hash never
        # seals); a same-hash dedup retry does not re-append.
        # getattr: the row-update block must never fail on a
        # missing attr — released_at is the load-bearing write.
        entries = list(getattr(record, "billed_legs", None) or [])
        if not any(e.get("tx_hash") == tx_hash for e in entries if isinstance(e, dict)):
            entries.append({"tx_hash": tx_hash, "billed": billed_units})
            record.billed_legs = entries
    if tx_hash and (not record.release_tx_hash or was_failed):
        record.release_tx_hash = tx_hash
    if job_tx_hash:
        record.job_tx_hash = job_tx_hash
    return released_at


async def _submit_release_tx_or_inflight(
    buyer_addr: str,
    provider_addr: str,
    released_amount: _er.Decimal,
    job_id: str,
    contract_id: str,
    billed_units: int | None = None,
) -> str | None:
    """Submit the release leg; adopt an in-flight tx on a lost response (#2402).

    ``_submit_payment_tx`` returns None both when the submit genuinely
    failed and when the node's response was lost after the tx was admitted
    to the mempool. Re-checking sealed+mempool — the same dedup the retry
    path relies on — keeps a live release from being reported unsettled,
    which is what made ``ai accept`` 502 on a payment that was settling.
    """
    tx_hash = await _er._submit_payment_tx(buyer_addr, provider_addr, released_amount, job_id, contract_id, billed_units)
    if tx_hash:
        return tx_hash
    return await _er._existing_settlement_tx_hash(job_id, "ESCROW_RELEASE")


async def _release_leg_tx(
    job_id: str,
    buyer_addr: str,
    provider_addr: str,
    released_amount: _er.Decimal,
    leg_plan: _ReleaseLegPlan | None,
    contract_id: str,
    billed_units: int | None = None,
) -> tuple[str | None, _er.Decimal]:
    """The tx hash this call may settle plus the leg amount it carries (#3502).

    A positive delta leg is submitted; a fully-settled entitlement adopts
    the already-sealed release hash; anything else returns ``None`` so the
    caller reports the row unsettled.
    """
    leg_amount = released_amount if leg_plan is None else leg_plan.leg_amount
    if leg_amount > 0:
        # Settle on-chain first; only a confirmed transaction counts as a release.
        tx_hash = await _submit_release_tx_or_inflight(
            buyer_addr, provider_addr, leg_amount, job_id, contract_id, billed_units
        )
        return tx_hash, leg_amount
    if leg_plan is not None and leg_plan.sealed_release_hash:
        # Entitlement already fully settled on-chain: adopt the sealed
        # leg's hash — there is nothing left for a new tx to pay.
        return leg_plan.sealed_release_hash, leg_amount
    return None, leg_amount


async def _release_seal_gate(tx_hash: str, job_id: str) -> str:
    """Whether the submitted leg may mark the row: ``mark`` or ``unsettled``.

    #3502: mark the row only for a leg that sealed. Mempool acceptance is
    not settlement — a tx the apply side rejects (the obligation bound, a
    lost race) must never leave ``released``/``release_tx_hash`` pointing
    at a dead hash. ``unsettled`` means the leg is provably dead; a
    still-pending leg reports ``pending`` so the caller answers with the
    truthful inflight result (#4491 — the mutation is admitted; a 4xx
    rejection would be a lie, and the dedup lookups adopt the in-flight
    hash on the retry); an unavailable probe raises 503 so an outage is
    never mistaken for "not sealed".
    """
    seal_state = await _er._settlement_tx_seal_state(tx_hash, job_id, "ESCROW_RELEASE")
    if seal_state == "unknown":
        raise _er.HTTPException(
            status_code=503,
            detail="escrow release seal probe unavailable; retry",
            headers={"Retry-After": "5"},
        )
    if seal_state in ("rejected", "absent"):
        return "unsettled"
    if seal_state != "sealed":
        # #4491: a submitted-but-unsealed leg is not a rejection — the tx was
        # admitted and seals shortly. The caller gets the truthful inflight
        # result (202) instead of a 4xx failure signal.
        return "pending"
    return "mark"


def _release_requested_amount(
    escrow_record: _er.Escrow | None, contract: _er.Any, requested_amount: _er.Decimal | None
) -> _er.Decimal | None:
    """E1: fixed-duration protected rentals take no metered override."""
    if escrow_record and escrow_record.protected:
        _check_protected_release_terms(escrow_record, contract)
        return None
    return requested_amount


def _release_refuse_unpriced_protected(contract: _er.Any, escrow_record: _er.Escrow | None) -> None:
    """A7e: a cached protected contract with no row must not sign blind."""
    if contract is not None and getattr(contract, "protected", False) and escrow_record is None:
        raise _er.HTTPException(
            status_code=409,
            detail="escrow row unavailable for a protected contract; refusing to release without the frozen quote terms",
        )


async def _release_settle_locked_impl(
    mgr: _er.Any,
    job_id: str,
    request: dict[str, _er.Any],
    requested_amount: _er.Decimal | None,
    plan: _er._ReleasePlan,
    txn: _er.EscrowMutation,
) -> dict[str, _er.Any]:
    job_tx_hash = request.get("job_tx_hash")
    escrow_record = plan.escrow_record
    contract_id = plan.contract_id
    contract = await _release_prepare_contract(mgr, job_id, plan, job_tx_hash)
    requested_amount = _release_requested_amount(escrow_record, contract, requested_amount)
    _release_refuse_unpriced_protected(contract, escrow_record)

    ok, message = await mgr.release_payment(contract_id, requested_amount)
    if not ok:
        raise _er.HTTPException(status_code=400, detail=message)
    released_amount = contract.released_amount if contract else _er.Decimal(0)
    if escrow_record and escrow_record.protected and escrow_record.energy_provider_credit_units is not None:
        released_amount = _apply_release_energy_floor(mgr, escrow_record, contract, released_amount, contract_id)
    buyer_addr = contract.client_address if contract else ""
    provider_addr = contract.agent_address if contract else ""
    released_amount, unbilled_amount, billed_units = _release_leg_amounts(
        escrow_record, contract, requested_amount, released_amount, job_id
    )

    # #3502: the leg pays only what sealed releases have not already
    # covered — the cumulative entitlement would be rejected by the v23
    # obligation bound on any partially-settled escrow.
    leg_plan = _release_leg_plan(job_id, released_amount)
    tx_hash, leg_amount = await _release_leg_tx(
        job_id, buyer_addr, provider_addr, released_amount, leg_plan, contract_id, billed_units=billed_units
    )
    if not tx_hash:
        return _release_unsettled_result(mgr, contract_id, job_id, provider_addr, leg_amount)

    # #3502: mark the row only for a leg that sealed. Mempool acceptance
    # is not settlement — a tx the apply side rejects (the obligation
    # bound, a lost race) must never leave ``released``/``release_tx_hash``
    # pointing at a dead hash. 425 shares the unsealed-lock gate's retry
    # contract: callers defer and re-drive, and the dedup lookups adopt
    # the in-flight hash on the retry.
    seal_gate = await _release_seal_gate(tx_hash, job_id)
    if seal_gate == "unsettled":
        return _release_unsettled_result(mgr, contract_id, job_id, provider_addr, leg_amount)
    if seal_gate == "pending":
        return _release_inflight_result(contract_id, job_id, tx_hash, leg_amount)

    # #687: seal the job's signed receipt on-chain with a RECEIPT_CLAIM. The
    # claim carries the issuance record, so every node materialises the same
    # row at apply; it queues behind the release's mempool nonce slot and is
    # best-effort — a claim failure never rolls the release back.
    claim_tx_hash = await _er._submit_receipt_claim_tx(request.get("receipt"), job_id, contract_id, provider_addr)

    # Owed change (F1b/A6): the change leg is never submitted in-request.
    # Signed now it would carry the release's own sealed nonce and collide
    # on the (sender, N) mempool slot; waited-for it would out-live the
    # caller's timeout on this block interval and invite a second
    # submission on retry. The settlement sweeper's change pass pays owed
    # change from sealed legs on a later tick — custody holds it, provably,
    # until then. The response reports it explicitly; nothing is marked.
    if unbilled_amount > 0:
        _er._logger.info(
            "Escrow change deferred to the change pass: job_id=%s buyer=%s owed=%s",
            job_id,
            buyer_addr,
            unbilled_amount,
        )

    # No settle-time sweep attempt: every settlement leg is signed at the
    # sealed authority nonce, so an in-request sweep can only lose the
    # mempool (sender, nonce) slot to the release/refund that precedes it
    # (F1). The residue is swept by the periodic pass in the settlement
    # sweeper and by the retry surface on the next release call — both
    # derive it from sealed chain legs, never from this request's legs.
    released_at = _er.datetime.now(_er.UTC)
    # The row's released_amount tracks cumulative settled releases (the
    # backfill writes the sealed-leg sum); on a delta leg that is
    # sealed-plus-leg, not this call's entitlement figure alone.
    row_released_amount = (
        _er.units_to_ait(leg_plan.cumulative_units)
        if leg_plan is not None and leg_plan.cumulative_units is not None
        else released_amount
    )
    try:

        def _write_released_row(session: _er.Session) -> None:
            nonlocal released_at
            record = session.get(_er.Escrow, job_id)
            if record:
                released_at = _release_row_update(
                    record,
                    contract_id=contract_id,
                    tx_hash=tx_hash,
                    billed_units=billed_units,
                    job_tx_hash=job_tx_hash,
                    released_amount=row_released_amount,
                    released_at=released_at,
                )

        await txn.write(_write_released_row)
    except _er._DB_PROBE_ERRORS as e:
        _er._logger.warning("Failed to update released_at/job_tx_hash in DB: %s", e)
    reinvest_stake_id, reinvest_amount = _release_reinvest(request, provider_addr, leg_amount, job_id)
    _er._logger.info("Escrow released: contract_id=%s job_id=%s tx=%s", contract_id, job_id, tx_hash)
    return {
        "success": True,
        "contract_id": contract_id,
        "job_id": job_id,
        "message": message,
        "released_amount": str(released_amount),
        "refunded_amount": "0",
        "refund_tx_hash": None,
        "change_owed_amount": str(unbilled_amount) if unbilled_amount > 0 else "0",
        "tx_hash": tx_hash,
        "receipt_claim_tx_hash": claim_tx_hash,
        "settlement_status": "settled" if tx_hash else "unsettled",
        "released_at": released_at.isoformat(),
        "reinvest_amount": str(reinvest_amount),
        "reinvest_stake_id": reinvest_stake_id,
    }
