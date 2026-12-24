"""Escrow refund read/settle path for the escrow RPC split (#1867 pure-move).

Import ``aitbc_chain.rpc.escrow_routes`` first (it wires these
modules into the ``escrow_routes`` facade); this module is not meant to be
imported directly. All facade-owned names are reached via ``_er.`` so
monkeypatching ``escrow_routes.<name>`` stays visible."""

from __future__ import annotations

from . import escrow_routes as _er


@_er.dataclass(frozen=True)
class _RefundRow:
    """The escrow row as the refund's guards read it."""

    record: _er.Escrow | None
    locked_units: int | None
    refunded: bool
    released: bool


def _read_refund_row(job_id: str) -> _er._RefundRow:
    with _er.session_scope() as session:
        record = session.get(_er.Escrow, job_id)
        if not record:
            return _er._RefundRow(None, None, False, False)
        return _er._RefundRow(record, record.amount, record.refunded_at is not None, record.released_at is not None)


@_er.dataclass(frozen=True)
class _RefundPlan:
    """What the locked read found: the contract to refund, why, and the chain-locked ceiling."""

    contract_id: str
    reason: str
    locked_units: int | None


async def _refund_seal_gate(tx_hash: str, job_id: str) -> str:
    """Whether the submitted refund leg may mark the row: ``mark`` or ``unsettled``.

    #4861: the refund port of the release path's ``_release_seal_gate``
    (#4491/#3502) — mark the row only for a leg that sealed. Mempool
    acceptance is not settlement: ``unsettled`` means the leg is provably
    dead; a still-pending leg reports ``pending`` so the caller answers
    with the truthful inflight result (the mutation is admitted; a 4xx
    rejection would be a lie, and the dedup lookups adopt the in-flight
    hash on the retry); an unavailable probe raises 503 so an outage is
    never mistaken for "not sealed".
    """
    seal_state = await _er._settlement_tx_seal_state(tx_hash, job_id, "ESCROW_REFUND")
    if seal_state == "unknown":
        raise _er.HTTPException(
            status_code=503,
            detail="escrow refund seal probe unavailable; retry",
            headers={"Retry-After": "5"},
        )
    if seal_state in ("rejected", "absent"):
        return "unsettled"
    if seal_state != "sealed":
        return "pending"
    return "mark"


def _refund_inflight_result(contract_id: str, job_id: str, tx_hash: str, refund_amount: _er.Decimal) -> dict[str, _er.Any]:
    """Report a refund leg that was admitted but has not sealed yet (#4861).

    This is deliberately NOT a success payload: the row is unmarked, nothing
    is settled, and callers must not record the refund as done — but it is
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
        "message": "escrow refund leg submitted and admitted; settlement pending seal",
        "refund_tx_hash": tx_hash,
        "tx_hash": tx_hash,
        "refund_amount": str(refund_amount),
        "settlement_status": "inflight",
        "refunded_at": None,
    }


def _refund_unsettled_result(contract_id: str, job_id: str) -> dict[str, _er.Any]:
    """Report a refund whose leg never reached a sealed transaction."""
    return {
        "success": False,
        "contract_id": contract_id,
        "job_id": job_id,
        "message": "Escrow refund could not be settled on-chain; the buyer was not refunded",
        "refund_tx_hash": None,
        "tx_hash": None,
        "settlement_status": "unsettled",
        "refunded_at": None,
    }


async def _refund_read_locked(
    mgr: _er.Any, job_id: str, body: dict[str, _er.Any] | None
) -> dict[str, _er.Any] | _er._RefundPlan:
    """Read the row under the escrow's cross-worker lock (#780): the stored result for a
    refund that already happened, else what the settle step needs.

    The sealed-lock and v2-era gates sit between this and the settle step, in the
    route, so they stay on the route's own error list in the published OpenAPI spec.
    """
    # Reconciliation/duplicate refund handling: a refund is only final when the
    # same job_id has an ESCROW_REFUND transaction on-chain.
    try:
        row = await _er.run_in_threadpool(_er._read_refund_row, job_id)
    except _er._DB_PROBE_ERRORS as e:
        # #4404: an unreadable escrow row must not read as "not refunded,
        # not released" — the guards below would be skipped and the route
        # would settle on top of an unknown state. Fail closed; retry.
        _er._logger.warning("Failed to check escrow refund state: %s", e)
        raise _er.HTTPException(
            status_code=503,
            detail="escrow state read failed; retry",
            headers={"Retry-After": "5"},
        ) from e
    record, locked_units = row.record, row.locked_units
    refunded_reply = await _refunded_row_reply(row, record, job_id)
    if refunded_reply is not None:
        return refunded_reply
    if row.released:
        raise _er.HTTPException(
            status_code=400,
            detail=f"Escrow for job_id={job_id} has already been released",
        )

    contract_id = await _er._find_contract_id(mgr, job_id)
    if contract_id is None:
        raise _er.HTTPException(status_code=404, detail=f"No escrow contract found for job_id={job_id}")
    contract = mgr.escrow_contracts.get(contract_id)
    # The REFUNDED half dispatches inside the helper (raise-free, so nothing
    # documented hides from the one-level spec scan); after its reset the
    # state is FUNDED and the terminal gate below correctly does not fire.
    if (residue_reply := await _refunded_residue_reply(mgr, contract, contract_id, job_id)) is not None:
        return residue_reply
    if contract and contract.state in {
        _er.EscrowState.JOB_COMPLETED,
        _er.EscrowState.RELEASED,
        _er.EscrowState.EXPIRED,
    }:
        if contract.state == _er.EscrowState.RELEASED:
            if await _cached_release_in_flight(mgr, job_id, contract_id):
                raise _er.HTTPException(
                    status_code=425,
                    detail=(f"Escrow for job_id={job_id} has a release leg still in flight; retry when it settles"),
                    headers={"Retry-After": "5"},
                )
            # #5063: the eviction dropped the cached contract, and the settle
            # step's refund_contract reads the same cache — without a rebuild
            # the first refund after the dead leg 400s "Contract not found",
            # reading as if the escrow does not exist. The row is honestly
            # unmarked, so the rebuild comes back FUNDED and the refund can
            # settle for real. A rebuild that yields nothing must fail closed
            # retryably — never the lying 400. Both raises sit in this
            # scan-visible body deliberately (the spec floor reads no deeper).
            rebuilt = await mgr.get_or_load_contract(job_id)
            if rebuilt is None:
                raise _er.HTTPException(
                    status_code=503,
                    detail="escrow contract state could not be rebuilt after evicting a dead release leg; retry",
                    headers={"Retry-After": "5"},
                )
        else:
            raise _er.HTTPException(status_code=400, detail=f"Escrow already in final state: {contract.state.value}")
    reason = (body or {}).get("reason", "buyer_requested")
    return _er._RefundPlan(contract_id, reason, locked_units)


async def _refunded_residue_reply(mgr: _er.Any, contract: _er.Any, contract_id: str, job_id: str) -> dict[str, _er.Any] | None:
    """The REFUNDED half of the terminal-state gate (split for c901).

    Raise-free by shape: the idempotent already-refunded reply when the
    chain carries the refund, else the B-residue reset and None so the
    caller proceeds — nothing here is a refusal, so extracting it hides no
    documented error from the one-level spec scan. Called unconditionally:
    a missing contract or a non-REFUNDED state is an immediate None.
    """
    if contract is None or contract.state != _er.EscrowState.REFUNDED:
        return None
    existing_refund = await _er._find_existing_refund(job_id, strict=True)
    if existing_refund:
        return {
            "success": True,
            "contract_id": contract_id,
            "job_id": job_id,
            "message": "Escrow already refunded",
            "refund_tx_hash": existing_refund,
        }
    # B-residue: the contract was marked refunded but no ESCROW_REFUND landed.
    _er._logger.warning(
        "Escrow %s for job %s is REFUNDED in memory but not on-chain; resetting for a real refund",
        contract_id,
        job_id,
    )
    contract.refunded_amount = _er.Decimal("0")
    contract.state = _er.EscrowState.FUNDED
    mgr.active_contracts.add(contract_id)
    return None


async def _refunded_row_reply(row: _er.Any, record: _er.Any, job_id: str) -> dict[str, _er.Any] | None:
    """The idempotent reply when the row already reads refunded, else None.

    The stored hash answers without a chain probe; the strict probe only runs
    when the row lacks one, and a probe outage refuses rather than risk a
    second refund. (Split out of ``_refund_read_locked`` for the c901 ratchet;
    nothing here raises, so the route's published error list is unchanged.)
    """
    if not row.refunded:
        return None
    refund_tx_hash = (record.refund_tx_hash if record else None) or await _er._find_existing_refund(job_id, strict=True)
    if not refund_tx_hash:
        return None
    return {
        "success": True,
        "contract_id": "",
        "job_id": job_id,
        "message": "Escrow already refunded",
        "refund_tx_hash": refund_tx_hash,
    }


async def _cached_release_in_flight(mgr: _er.Any, job_id: str, contract_id: str) -> bool:
    """Probe chain truth behind a cache that claims RELEASED (#5003).

    The cached RELEASED mark is in-memory-only until the release leg seals
    (release_payment applies it before settlement). A leg admitted-then-dead
    leaves the ghost: the row is honestly unmarked, yet the cache would
    refuse the refund forever on a lie. A sealed ESCROW_RELEASE raises the
    honest 400 here (the same literal the row.released gate above carries, so
    the published spec keeps it); a still-pending leg returns True so the
    caller refuses with retry semantics (the leg may yet seal; the refund
    must not race it); neither means the cache is a ghost — evict it and let
    the refund proceed. strict=True turns a probe outage into a 503 rather
    than a refund settled on top of an unknown release state.
    """
    sealed_release = await _er._find_existing_release(job_id, strict=True)
    if sealed_release:
        raise _er.HTTPException(
            status_code=400,
            detail=f"Escrow for job_id={job_id} has already been released",
        )
    pending_release = await _er._find_pending_escrow_tx(job_id, "ESCROW_RELEASE", strict=True)
    if pending_release:
        return True
    _er._logger.warning(
        "Escrow %s for job %s is RELEASED in cache but not on-chain; "
        "the release leg never sealed — evicting the ghost and proceeding with the refund",
        contract_id,
        job_id,
    )
    mgr.evict_contract(contract_id)
    return False


async def _refund_settle_locked(
    mgr: _er.Any, job_id: str, plan: _er._RefundPlan, txn: _er.EscrowMutation
) -> dict[str, _er.Any]:
    """Settle the refund on-chain and record it, still holding the escrow's lock (#780).

    refund_contract marks the cached contract REFUNDED before settlement;
    any raise after that must not leave the mark, or the cache shows a
    refund the chain never saw (same class as #833). Evict on every error
    exit.
    """
    # #5111: refuse while the release leg is still in flight — an admission on
    # top of it strands one caller with an "admitted" lie (the chain refuses
    # the second leg at apply, never paying twice, but the admission answer
    # must be honest). The probe waits until the settle step so lock-deferred
    # refunds never depend on it, and the raise sits in this scan-visible body
    # deliberately (the spec floor reads no deeper); strict so a probe outage
    # fails closed rather than settling on an unknown cross-leg state.
    if await _er._find_pending_escrow_tx(job_id, "ESCROW_RELEASE", strict=True):
        raise _er.HTTPException(
            status_code=425,
            detail=(f"Escrow for job_id={job_id} has a release leg still in flight; retry when it settles"),
            headers={"Retry-After": "5"},
        )
    try:
        return await _er._refund_settle_locked_impl(mgr, job_id, plan, txn)
    except Exception:
        if plan.contract_id in mgr.escrow_contracts:
            mgr.evict_contract(plan.contract_id)
        raise


def _clamped_refund_amount(locked_units: int | None, refund_amount: _er.Decimal, job_id: str, contract_id: str) -> _er.Decimal:
    """Cap the refund at what the sealed lock says was locked (#4861 split for c901).

    The lock is the ceiling: this pays out of the node wallet, and the
    in-memory contract is a reconstruction of an on-chain fact rather
    than the fact itself. It has been wrong before -- by exactly the
    platform fee -- and a refund that overpays is money the operator
    cannot get back, so cap it at what the chain says was locked.
    """
    if locked_units is None:
        return refund_amount
    locked_ait = _er.units_to_ait(locked_units)
    if refund_amount <= locked_ait:
        return refund_amount
    _er._logger.error(
        "Refund for job_id=%s clamped from %s to the locked %s AIT (contract_id=%s)",
        job_id,
        refund_amount,
        locked_ait,
        contract_id,
    )
    return locked_ait


async def _refund_gate_terminal(
    mgr: _er.Any,
    contract_id: str,
    job_id: str,
    tx_hash: str,
    refund_amount: _er.Decimal,
    contract: _er.Any,
) -> dict[str, _er.Any] | None:
    """#4861 seal gate: the terminal result for a dead or pending leg, else None.

    The row marks only for a leg that sealed — the same gate the release
    path learned in #4491/#3502. Mempool admission is not settlement: a
    leg the apply side rejects must never leave ``refunded``/
    ``refund_tx_hash`` pointing at a dead hash, and a still-pending leg
    reports the truthful inflight result while the read path and the
    settlement sweeper promote the row from the sealed leg.
    """
    seal_gate = await _refund_seal_gate(tx_hash, job_id)
    if seal_gate == "unsettled":
        mgr.evict_contract(contract_id)
        _er._logger.error(
            "Escrow refund leg rejected before seal: contract_id=%s job_id=%s tx=%s buyer=%s amount=%s. "
            "The refund was rolled back so it can be retried.",
            contract_id,
            job_id,
            tx_hash,
            contract.client_address if contract else None,
            refund_amount,
        )
        return _refund_unsettled_result(contract_id, job_id)
    if seal_gate == "pending":
        return _refund_inflight_result(contract_id, job_id, tx_hash, refund_amount)
    return None


async def _refund_settle_locked_impl(
    mgr: _er.Any, job_id: str, plan: _er._RefundPlan, txn: _er.EscrowMutation
) -> dict[str, _er.Any]:
    contract_id = plan.contract_id
    reason = plan.reason
    locked_units = plan.locked_units
    # B: a refund is only final once the on-chain ESCROW_REFUND transaction lands.
    # Apply the in-memory state, then settle on-chain, then drop the cached contract if
    # settlement fails (the row is only written after it lands, so a rebuild reads it as it was).
    success, message = await mgr.refund_contract(contract_id, reason)
    if not success:
        raise _er.HTTPException(status_code=400, detail=message)
    contract = mgr.escrow_contracts.get(contract_id)
    refund_amount = _clamped_refund_amount(
        locked_units, contract.refunded_amount if contract else _er.Decimal(0), job_id, contract_id
    )
    tx_hash = await _er._submit_refund_tx(
        _er._to_canonical(contract.client_address) if contract else "",
        _er._to_canonical(contract.agent_address) if contract else "",
        refund_amount,
        job_id,
        contract_id,
    )
    if not tx_hash:
        mgr.evict_contract(contract_id)
        _er._logger.error(
            "Escrow refund NOT settled on-chain: contract_id=%s job_id=%s buyer=%s amount=%s. "
            "The refund was rolled back so it can be retried.",
            contract_id,
            job_id,
            contract.client_address if contract else None,
            refund_amount,
        )
        return _refund_unsettled_result(contract_id, job_id)

    terminal = await _refund_gate_terminal(mgr, contract_id, job_id, tx_hash, refund_amount, contract)
    if terminal is not None:
        return terminal

    refunded_at = _er.datetime.now(_er.UTC)
    try:

        def _write_refunded_row(session: _er.Session) -> None:
            record = session.get(_er.Escrow, job_id)
            if record:
                record.status = "refunded"
                record.state = _er.EscrowState.REFUNDED.value
                if record.contract_id is None:
                    record.contract_id = contract_id
                record.refunded_at = refunded_at
                record.refund_tx_hash = tx_hash
                # Record what moved, not just that something did; a NULL here
                # makes every reader fall back to reporting the whole lock.
                record.refunded_amount = _er.ait_to_units(refund_amount)

        await txn.write(_write_refunded_row)
    except _er._DB_PROBE_ERRORS as e:
        _er._logger.warning("Failed to update refunded_at for job %s: %s", job_id, e)
    _er._logger.info("Escrow refunded: contract_id=%s job_id=%s tx=%s", contract_id, job_id, tx_hash)
    return {
        "success": True,
        "contract_id": contract_id,
        "job_id": job_id,
        "message": message,
        "refund_tx_hash": tx_hash,
    }
