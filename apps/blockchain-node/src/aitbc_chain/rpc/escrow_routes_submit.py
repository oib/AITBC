"""Market-signed submission paths (payment, refund, receipt claim, fee sweep) for the escrow RPC split (#1867 pure-move).

Import ``aitbc_chain.rpc.escrow_routes`` first (it wires these
modules into the ``escrow_routes`` facade); this module is not meant to be
imported directly. All facade-owned names are reached via ``_er.`` so
monkeypatching ``escrow_routes.<name>`` stays visible."""

from __future__ import annotations

from . import escrow_routes as _er


def _upstream_error_detail(resp: _er.Any) -> str:
    """Best-effort detail from a rejected chain submission response."""
    try:
        body = resp.json()
    except (TypeError, ValueError):
        body = None
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, str) and detail:
            return detail[:300]
    return (resp.text or "")[:300]


async def _existing_settlement_tx_hash(job_id: str, tx_type: str) -> str | None:
    """Hash of an already-settled or in-flight settlement tx for ``job_id``.

    Checks sealed transactions first, then the proposer mempool: a submit
    whose response was lost after mempool admission is invisible to the
    sealed lookup, and resubmitting it produces a duplicate the apply-time
    obligation check rejects (#2376).
    """
    # #4404: strict probes — a lookup outage must not read as "no existing
    # settlement" or the submit below signs a duplicate leg.
    sealed_lookup = _er._find_existing_release if tx_type == "ESCROW_RELEASE" else _er._find_existing_refund
    existing = await sealed_lookup(job_id, strict=True)
    if existing:
        _er._logger.info("%s already settled for job_id=%s (%s); not resubmitting", tx_type, job_id, existing)
        return existing
    pending = await _er._find_pending_escrow_tx(job_id, tx_type, strict=True)
    if pending:
        _er._logger.info("%s already pending in mempool for job_id=%s (%s); not resubmitting", tx_type, job_id, pending)
    return pending


async def _recover_ambiguous_submit(job_id: str, label: str, lookup: _er.Any, exc: BaseException) -> str | None:
    """Chain-truth probe after a transport failure mid-submit (#3981).

    A ReadTimeout/transport error after the request was sent is ambiguous:
    the server may have admitted the tx to the mempool before the response
    was lost — the row-3 sweeper incident settled exactly this way. Reporting
    that as definitive failure ("NOT paid on-chain") lies in the dangerous
    direction. Probe sealed+mempool truth instead:

    - found → the leg is live; return its hash as a successful submit
    - not found → outcome genuinely unknown; the caller reports *pending*,
      never failure, and the settlement passes re-drive it (the deterministic
      payload makes the re-drive hash-identical, so mempool dedups it)
    """
    try:
        found = await lookup()
    # probe failure keeps the outcome unknown
    except Exception as probe_exc:  # noqa: BLE001
        _er._logger.warning(
            "%s submit for job_id=%s hit %s and the truth probe failed too (%s) — outcome unknown, treated as pending",
            label,
            job_id,
            type(exc).__name__,
            probe_exc,
        )
        return None
    if found:
        _er._logger.warning(
            "%s submit for job_id=%s hit %s after the server accepted the leg (%s) — recovered as submitted",
            label,
            job_id,
            type(exc).__name__,
            found,
        )
        return str(found)
    _er._logger.warning(
        "%s submit for job_id=%s outcome unknown after %s — treated as pending, not failed; settlement passes re-drive it",
        label,
        job_id,
        type(exc).__name__,
    )
    return None


async def _recover_refund_or_raise(job_id: str, exc: BaseException) -> str | None:
    """#3981 refund-side recovery: probe chain truth after a transport
    failure; return the live leg's hash or re-raise when the chain shows
    nothing (extracted to keep ``_submit_refund_tx`` under the c901 gate)."""
    recovered = await _recover_ambiguous_submit(
        job_id, "ESCROW_REFUND", lambda: _existing_settlement_tx_hash(job_id, "ESCROW_REFUND"), exc
    )
    if recovered:
        return recovered
    raise exc


async def _submit_payment_tx(
    buyer: str, provider: str, amount: _er.Decimal, job_id: str, contract_id: str, billed_units: int | None = None
) -> str | None:
    """Submit an ESCROW_RELEASE transaction to the blockchain so payment is on-chain.

    ``billed_units`` is the gross billing this leg settles (#3946): carried in
    the signed payload so the fee/change proofs can recompute the route's fee
    rule from chain truth alone. Without it the billed gross exists only in
    release-request scope — a row write that never lands (seal-gate early
    return, DB failure, crash) leaves the sealed leg unprovable forever."""
    if amount <= 0:
        return None
    # The chain denominates value in whole compute-units.  Any positive
    # release that rounds down to zero units would otherwise leave the provider
    # unpaid, so round up to the smallest transferable unit (1 compute-unit).
    amount_int = max(_er.ait_to_units(amount), 1)
    try:
        # Never pay a job twice: if it already settled, hand back that transaction.
        existing_release = await _existing_settlement_tx_hash(job_id, "ESCROW_RELEASE")
        if existing_release:
            return existing_release

        settlement_key = _er._get_settlement_key()
        if not settlement_key:
            _er._logger.warning("ESCROW_RELEASE TX skipped: no settlement private key configured")
            return None

        settlement_address = _er._get_settlement_address()
        if not settlement_address:
            _er._logger.warning("ESCROW_RELEASE TX skipped: could not resolve settlement address")
            return None

        sender = settlement_address

        # v0.25.5: do not call POST /register-account.  The block proposer and
        # state transition now auto-create the recipient account on first credit,
        # so provider releases are deterministic and do not require direct RPC
        # writes outside consensus.

        # Re-resolve after creation; use canonical 0x form for the state layer.
        # Never fall back to the node wallet: a missing or unresolvable provider
        # means the release has no valid payee, and paying the node wallet would
        # be a custody bug.
        recipient = _er._resolve_chain_account(provider)
        if not recipient:
            _er._logger.error("ESCROW_RELEASE TX skipped: could not resolve recipient (provider=%s)", provider)
            return None

        tx = {
            "from": sender,
            "to": recipient,
            "amount": amount_int,
            "fee": max(36, amount_int // 100),
            "type": "ESCROW_RELEASE",
            "chain_id": _er._chain_id(),
            "payload": {
                "action": "escrow_release",
                "job_id": job_id,
                "contract_id": contract_id,
                "buyer_escrow_addr": buyer,
                "provider_escrow_addr": provider,
                # #3946: the settlement authority signs value and payload in one
                # envelope, so the chain-carried gross is exactly as trustworthy
                # as the leg value itself. Consensus reads only job_id from this
                # payload — the extra key is inert on every node version.
                **({"billed": billed_units} if isinstance(billed_units, int) and billed_units > 0 else {}),
            },
        }
        # The payload carries no wall-clock timestamp on purpose: an identical retry
        # must hash identically so the mempool deduplicates it (mempool.add returns the
        # existing hash for a duplicate). Two concurrent release attempts would otherwise
        # build two different transactions sharing one nonce, and admission validates the
        # nonce against the account -- which has not advanced while the first is pending --
        # so both would be admitted and the provider paid twice. Settlement time is
        # recoverable from the including block; the local escrow row keeps released_at.
        # Sign with the configured non-genesis settlement key (or genesis as fallback).
        # #781: nonce is assigned per attempt at sealed+mempool lookahead
        # (_settlement_signing_nonce): two concurrent signers can no longer take
        # the same sealed nonce, and on a "nonce slot"/"Invalid nonce" refusal
        # the tx is re-signed (the nonce is inside the signature) and resubmitted
        # exactly once before the release reports unsettled.
        resp, _nonce = await _er._submit_market_signed(
            tx, sender=sender, settlement_key=settlement_key, job_id=job_id, label="ESCROW_RELEASE"
        )
        if resp is None:
            return None
        if resp.status_code in (200, 201):
            result = resp.json()
            raw_tx_hash = result.get("transaction_hash")
            actual_tx_hash: str | None = str(raw_tx_hash) if raw_tx_hash else None
            _er._logger.info(
                "ESCROW_RELEASE TX submitted: hash=%s amount=%s from=%s to=%s",
                actual_tx_hash,
                amount_int,
                sender,
                recipient,
            )
            return actual_tx_hash
        _er._logger.error(
            "ESCROW_RELEASE TX rejected %s for job_id=%s (provider %s was NOT paid on-chain): %s",
            resp.status_code,
            job_id,
            provider,
            resp.text[:200],
        )
    except _er._HTTP_PROBE_ERRORS_WITH_IMPORTS as e:
        return await _recover_ambiguous_submit(
            job_id, "ESCROW_RELEASE", lambda: _existing_settlement_tx_hash(job_id, "ESCROW_RELEASE"), e
        )
    return None


async def _submit_refund_tx(buyer: str, provider: str, amount: _er.Decimal, job_id: str, contract_id: str) -> str | None:
    """Submit an ESCROW_REFUND transaction to the blockchain so a refund is on-chain."""
    if amount <= 0:
        return None
    # The chain denominates value in whole compute-units. Round up to the
    # smallest transferable unit so a small refund is not lost.
    amount_int = max(_er.ait_to_units(amount), 1)
    try:
        existing_refund = await _existing_settlement_tx_hash(job_id, "ESCROW_REFUND")
        if existing_refund:
            return existing_refund

        settlement_key = _er._get_settlement_key()
        if not settlement_key:
            _er._logger.warning("ESCROW_REFUND TX skipped: no settlement private key configured")
            return None

        settlement_address = _er._get_settlement_address()
        if not settlement_address:
            _er._logger.warning("ESCROW_REFUND TX skipped: could not resolve settlement address")
            return None

        sender = settlement_address

        # v0.25.5: do not call POST /register-account.  Buyer and provider
        # accounts are created deterministically when the refund transaction is
        # mined.

        # Refunding the node wallet is a custody bug: it would pay the operator
        # instead of the buyer. Refuse and let the caller handle it.
        if _er._to_canonical(buyer) == _er._to_canonical(_er._NODE_WALLET):
            _er._logger.error("ESCROW_REFUND TX skipped: refund buyer is the node wallet (buyer=%s)", buyer)
            return None

        # Re-resolve after creation; use canonical 0x form for the state layer.
        # Never fall back to the node wallet; a missing buyer account is a bug.
        recipient = _er._resolve_chain_account(buyer)
        if not recipient:
            _er._logger.error("ESCROW_REFUND TX skipped: buyer account does not exist (buyer=%s)", buyer)
            return None

        tx = {
            "from": sender,
            "to": recipient,
            "amount": amount_int,
            "fee": max(36, amount_int // 100),
            "type": "ESCROW_REFUND",
            "chain_id": _er._chain_id(),
            "payload": {
                "action": "escrow_refund",
                "job_id": job_id,
                "contract_id": contract_id,
                "buyer_escrow_addr": buyer,
                "provider_escrow_addr": provider,
            },
        }
        # Identical retry must hash identically; no wall-clock timestamp in the payload.
        # #781: sealed+mempool nonce per attempt, one re-sign+resubmit on a nonce refusal.
        resp, _nonce = await _er._submit_market_signed(
            tx, sender=sender, settlement_key=settlement_key, job_id=job_id, label="ESCROW_REFUND"
        )
        if resp is None:
            return None
        if resp.status_code in (200, 201):
            result = resp.json()
            raw_tx_hash = result.get("transaction_hash")
            actual_tx_hash: str | None = str(raw_tx_hash) if raw_tx_hash else None
            _er._logger.info(
                "ESCROW_REFUND TX submitted: hash=%s amount=%s from=%s to=%s",
                actual_tx_hash,
                amount_int,
                sender,
                recipient,
            )
            return actual_tx_hash
        _er._logger.error(
            "ESCROW_REFUND TX rejected %s for job_id=%s (buyer %s was NOT refunded on-chain): %s",
            resp.status_code,
            job_id,
            buyer,
            resp.text[:200],
        )
        # #2270: a chain-side rejection (e.g. the settlement authority's float
        # cannot cover amount+fee at admission) must reach the caller, not
        # collapse into a generic success:false the coordinator reports as
        # "Failed to refund payment". The upstream detail is our own chain's
        # bounded error body (already logged above), not exception internals.
        detail = f"ESCROW_REFUND transaction rejected by the chain for job_id={job_id}: {_upstream_error_detail(resp)}"
        raise _er.HTTPException(status_code=503, detail=detail)
    # recovered via chain-truth probe or re-raised in the helper
    except Exception as e:  # noqa: BLE001
        # #3981: a transport failure after the request was sent is ambiguous —
        # the server may have admitted the tx before the response was lost.
        return await _recover_refund_or_raise(job_id, e)


async def _escrow_custody_balance(job_id: str) -> int | None:
    """On-chain balance of the job's derived custody account, or None when it
    cannot be proven (RPC failure / unknown account) — callers must skip rather
    than guess."""
    from ..state.pure_state_transition import _escrow_address

    try:
        r = await _er.SharedHttpClient.get(f"{_er._HUB_RPC_URL}/accounts/{_escrow_address(job_id)}")
        if r.status_code == 200:
            return int(r.json().get("balance", 0))
    # probe containment: unproven balance means skip, never guess
    except Exception as e:  # noqa: BLE001
        _er._logger.warning("ESCROW_FEE_SWEEP: custody balance lookup failed for job_id=%s: %s", job_id, e)
    return None


async def _fee_sweep_preflight(job_id: str) -> tuple[bool, str | None]:
    """Pre-signing guard chain for the fee sweep (#5085): already-settled and
    in-flight probes. Returns ``(proceed, early)`` — when ``proceed`` is false
    the caller returns ``early`` without signing: the existing or in-flight
    hash when one is found, None when the sweep must skip.

    #5085: the sealed scan alone is not enough — a sweep still pending
    in the mempool is invisible to it, so a release replay (or the
    sweeper pass re-driving) before the first seals signs a SECOND
    sweep and the residue moves twice. Match the in-flight entry
    exactly like the release/refund legs do (#2376). Strict: a probe
    that cannot tell (full window, unreachable) is uncertainty over
    money — skip the sweep, it re-drives on the next settlement pass;
    never sign into an unknowable window.
    """
    existing = await _er._find_existing_fee_sweep(job_id)
    if existing:
        _er._logger.info(
            "ESCROW_FEE_SWEEP already settled for job_id=%s (%s); not resubmitting",
            job_id,
            existing,
        )
        return False, existing
    try:
        in_flight = await _er._find_pending_escrow_tx(job_id, "ESCROW_FEE_SWEEP", strict=True)
    # probe-uncertain: skip, never sign into an unknowable window.
    except Exception as pend_exc:  # noqa: BLE001
        _er._logger.warning(
            "ESCROW_FEE_SWEEP skipped for job_id=%s: pending-probe cannot tell whether one is in flight (%s)",
            job_id,
            pend_exc,
        )
        _er.escrow_fee_sweep_total.labels(result="skipped").inc()
        return False, None
    if in_flight:
        _er._logger.info(
            "ESCROW_FEE_SWEEP already in flight for job_id=%s (%s); not signing a second",
            job_id,
            in_flight,
        )
        return False, in_flight
    return True, None


async def _submit_fee_sweep_tx(job_id: str, contract_id: str, residue_units: int) -> str | None:
    """Submit an ESCROW_FEE_SWEEP draining ``residue_units`` from the job's
    custody account to the fee recipient. Returns the tx hash, an existing
    hash when the job was already swept, or None — never raises, the release
    it follows is authoritative and must not see a sweep error."""
    if residue_units <= 0:
        return None
    try:
        proceed, early = await _fee_sweep_preflight(job_id)
        if not proceed:
            return early
        recipient = _er._fee_sweep_recipient()
        if not recipient:
            _er._logger.warning(
                "ESCROW_FEE_SWEEP skipped for job_id=%s: ESCROW_FEE_RECIPIENT is not configured "
                "(consensus requires the escrow_fee_recipient chain parameter)",
                job_id,
            )
            _er.escrow_fee_sweep_total.labels(result="skipped").inc()
            return None
        settlement_key = _er._get_settlement_key()
        settlement_address = _er._get_settlement_address()
        if not settlement_key or not settlement_address:
            _er._logger.warning("ESCROW_FEE_SWEEP skipped for job_id=%s: settlement key/address not configured", job_id)
            _er.escrow_fee_sweep_total.labels(result="skipped").inc()
            return None

        tx = {
            "from": settlement_address,
            "to": recipient,
            "amount": residue_units,
            "fee": _er._fee_for(residue_units),
            "type": "ESCROW_FEE_SWEEP",
            "chain_id": _er._chain_id(),
            "payload": {
                "action": "escrow_fee_sweep",
                "job_id": job_id,
                "contract_id": contract_id,
            },
        }
        # Same rule as release/refund: no wall-clock in the payload, an
        # identical retry at the same nonce must hash identically.
        # #781: sealed+mempool nonce per attempt, one re-sign+resubmit on a nonce refusal.
        resp, _nonce = await _er._submit_market_signed(
            tx,
            sender=settlement_address,
            settlement_key=settlement_key,
            job_id=job_id,
            label="ESCROW_FEE_SWEEP",
        )
        if resp is None:
            _er.escrow_fee_sweep_total.labels(result="error").inc()
            return None
        if resp.status_code in (200, 201):
            result = resp.json()
            raw_tx_hash = result.get("transaction_hash")
            actual_tx_hash: str | None = str(raw_tx_hash) if raw_tx_hash else None
            _er._logger.info(
                "ESCROW_FEE_SWEEP TX submitted: hash=%s residue=%s from=%s to=%s job_id=%s",
                actual_tx_hash,
                residue_units,
                settlement_address,
                recipient,
                job_id,
            )
            _er.escrow_fee_sweep_total.labels(result="submitted").inc()
            return actual_tx_hash
        _er._logger.error(
            "ESCROW_FEE_SWEEP TX rejected %s for job_id=%s residue=%s — release stands, sweep retries "
            "on the next settlement call: %s",
            resp.status_code,
            job_id,
            residue_units,
            resp.text[:200],
        )
        _er.escrow_fee_sweep_total.labels(result="rejected").inc()
    # submission failure must not fail the release; sweep retries
    except Exception as e:  # noqa: BLE001
        # #3981: probe chain truth before reporting — the response may have
        # been lost after admission.
        recovered = await _recover_ambiguous_submit(
            job_id, "ESCROW_FEE_SWEEP", lambda: _er._find_existing_fee_sweep(job_id), e
        )
        if recovered:
            _er.escrow_fee_sweep_total.labels(result="submitted").inc()
            return recovered
        _er._logger.warning(
            "ESCROW_FEE_SWEEP TX submission outcome unknown for job_id=%s residue=%s — pending, sweep "
            "re-drives on the next settlement call: %s",
            job_id,
            residue_units,
            e,
        )
        _er.escrow_fee_sweep_total.labels(result="error").inc()
    return None


async def _submit_market_signed(
    tx: dict[str, _er.Any],
    *,
    sender: str,
    settlement_key: str,
    job_id: str,
    label: str,
) -> tuple[_er.Any | None, int | None]:
    """Assign _settlement_signing_nonce, sign and POST /transactions/market.

    On a "nonce slot"/"Invalid nonce" refusal the nonce is re-read, the tx is
    re-signed (the nonce is inside the signature) and resubmitted exactly once
    (#781). Returns (response, nonce-used) — the caller decides what a
    rejection means; response is None on transport error which the caller's
    existing except path reports."""
    resp = None
    for attempt in (0, 1):
        nonce = await _er._settlement_signing_nonce(sender)
        if nonce is None:
            _er._logger.error("%s TX skipped for job_id=%s: account nonce probe failed", label, job_id)
            return None, None
        tx["nonce"] = nonce
        tx["signature"] = _er.sign_transaction_hash(_er._compute_tx_signing_hash(tx), settlement_key)
        resp = await _er.SharedHttpClient.post(f"{_er._HUB_RPC_URL}/transactions/market", json=tx, timeout=5.0)
        if resp.status_code in (200, 201):
            return resp, nonce
        if attempt == 0 and _er._is_nonce_refusal(resp):
            _er._logger.warning(
                "%s nonce %s refused for job_id=%s; re-reading chain+mempool and retrying once",
                label,
                nonce,
                job_id,
            )
            continue
        return resp, nonce
    return resp, nonce


async def _submit_receipt_claim_tx(
    receipt: dict[str, _er.Any] | None, job_id: str, contract_id: str, provider: str
) -> str | None:
    """Submit the RECEIPT_CLAIM that seals the job's signed receipt on-chain (#687).

    The claim carries the receipt's issuance record in ``payload.receipt``, so
    apply materialises the ``receipt`` row deterministically on every node —
    no service-local row is needed for the claim to validate, and the carried
    record never mints (``minted_amount`` stays NULL). Best-effort like the
    fee sweep: every failure logs and returns None; the release stands.
    """
    if not isinstance(receipt, dict):
        return None
    receipt_id = str(receipt.get("receipt_id") or "")
    signature = receipt.get("signature")
    attestations = receipt.get("attestations")
    if not receipt_id:
        _er._logger.warning("RECEIPT_CLAIM skipped for job_id=%s: supplied receipt has no receipt_id", job_id)
        return None
    if not isinstance(signature, dict) or not signature or not isinstance(attestations, list) or not attestations:
        _er._logger.warning(
            "RECEIPT_CLAIM skipped for job_id=%s: receipt %s is unsigned or carries no coordinator attestation",
            job_id,
            receipt_id,
        )
        return None
    try:
        existing = await _er._find_existing_receipt_claim(job_id)
        if existing:
            _er._logger.info(
                "RECEIPT_CLAIM already settled for job_id=%s (%s); not resubmitting",
                job_id,
                existing,
            )
            return existing
        settlement_key = _er._get_settlement_key()
        settlement_address = _er._get_settlement_address()
        if not settlement_key or not settlement_address:
            _er._logger.warning("RECEIPT_CLAIM skipped for job_id=%s: settlement key/address not configured", job_id)
            return None

        recipient = _er._resolve_chain_account(provider) or settlement_address
        nonce = await _er._settlement_signing_nonce(settlement_address)
        if nonce is None:
            _er._logger.warning("RECEIPT_CLAIM skipped for job_id=%s: account nonce probe failed", job_id)
            return None
        record_payload = {k: v for k, v in receipt.items() if k not in ("signature", "attestations")}
        tx = {
            "from": settlement_address,
            "to": recipient,
            "amount": 0,
            "fee": _er._fee_for(0),
            "nonce": nonce,
            "type": "RECEIPT_CLAIM",
            "chain_id": _er._chain_id(),
            "payload": {
                "action": "receipt_claim",
                "job_id": job_id,
                "contract_id": contract_id,
                "receipt_id": receipt_id,
                "receipt": {
                    "receipt_id": receipt_id,
                    "job_id": job_id,
                    "provider": provider,
                    "payload": record_payload,
                    "miner_signature": signature,
                    "coordinator_attestations": attestations,
                },
            },
        }
        # Same rule as release/refund/sweep: no wall-clock in the payload, an
        # identical retry at the same nonce must hash identically.
        signing_hash = _er._compute_tx_signing_hash(tx)
        tx["signature"] = _er.sign_transaction_hash(signing_hash, settlement_key)

        resp = await _er.SharedHttpClient.post(f"{_er._HUB_RPC_URL}/transactions/market", json=tx, timeout=5.0)
        if resp.status_code in (200, 201):
            result = resp.json()
            raw_tx_hash = result.get("transaction_hash")
            actual_tx_hash: str | None = str(raw_tx_hash) if raw_tx_hash else None
            _er._logger.info(
                "RECEIPT_CLAIM TX submitted: hash=%s receipt_id=%s from=%s job_id=%s",
                actual_tx_hash,
                receipt_id,
                settlement_address,
                job_id,
            )
            return actual_tx_hash
        _er._logger.error(
            "RECEIPT_CLAIM TX rejected %s for job_id=%s receipt_id=%s — release stands, claim retries "
            "on the next settlement call: %s",
            resp.status_code,
            job_id,
            receipt_id,
            resp.text[:200],
        )
    # submission failure must not fail the release; claim retries
    except Exception as e:  # noqa: BLE001
        # #3981: probe chain truth before reporting — the response may have
        # been lost after admission.
        recovered = await _recover_ambiguous_submit(
            job_id, "RECEIPT_CLAIM", lambda: _er._find_existing_receipt_claim(job_id), e
        )
        if recovered:
            return recovered
    return None


async def _retry_sweep_released_escrow(job_id: str, record: _er.Escrow, session) -> str | None:
    """Re-offer the sweep for an already-released job — the retry surface.

    The residue is derived from *sealed chain legs*, never the row's amount
    columns: a refund the row claims but that never sealed cannot poison the
    sum, and a NULL ``refunded_amount`` column simply means "no sealed
    refund" rather than "ambiguous, skip" (F2). The same fee-only proof the
    periodic pass applies gates the submit (D11): residue beyond the provable
    withheld platform fee is owed buyer change — a released-marked row whose
    release leg is dead while the change refund sealed produces exactly that
    shape, and custody equality alone cannot tell fee from change. Custody
    equality still gates too: a balance above the derived residue means an
    owed leg is still pending, below it means the account was touched; either
    way the job is skipped, never guessed."""
    if not _er._fee_sweep_enabled():
        return None
    from ..contracts.escrow import DEFAULT_FEE_BPS, recompute_release_proofs, settlement_legs_from_chain

    try:
        legs = settlement_legs_from_chain(session, job_id)
    # lookup failure defers the retry, never raises into release
    except Exception as e:  # noqa: BLE001
        _er._logger.warning("ESCROW_FEE_SWEEP retry: sealed-leg lookup failed for job_id=%s: %s", job_id, e)
        legs = None
    if not legs:
        _er.escrow_fee_sweep_total.labels(result="skipped").inc()
        return None
    # Same floor the pass applies (A4d): a settlement leg below the fork
    # height makes the residue a pre-fork census matter — an operator
    # decision, not the retry's. NULL height fails closed: unproven is
    # unreadable, never assumed post-floor.
    min_height = legs.get("min_settlement_height")
    if legs.get("null_settlement_height") or min_height is None or min_height < _er.settings.escrow_fee_sweep_pass_min_height:
        _er._logger.info(
            "ESCROW_FEE_SWEEP deferred for job_id=%s: settlement leg below floor (min height %s < %s) — "
            "pre-fork residue is an operator decision",
            job_id,
            min_height,
            _er.settings.escrow_fee_sweep_pass_min_height,
        )
        _er.escrow_fee_sweep_total.labels(result="skipped").inc()
        return None
    lock_units = int(legs.get("locked_amount") or 0)
    expected = lock_units - int(legs.get("released_amount") or 0) - int(legs.get("refunded_amount") or 0)
    if expected <= 0:
        return None
    bps = record.energy_fee_basis_points if record.energy_fee_basis_points is not None else DEFAULT_FEE_BPS
    proof = recompute_release_proofs(
        legs.get("release_legs") or [],
        record.billed_legs,
        fee_bps=bps,
        protected=bool(record.protected),
        credit_units=record.energy_provider_credit_units,
        net_floor_units=record.energy_net_floor_units,
        lock_units=lock_units,
    )
    fee_bound = proof[1] if proof else None
    if fee_bound is None or expected > fee_bound:
        _er._logger.info(
            "ESCROW_FEE_SWEEP deferred for job_id=%s: residue %s exceeds provable fee bound %s — "
            "owed change is not treasury money",
            job_id,
            expected,
            fee_bound,
        )
        _er.escrow_fee_sweep_total.labels(result="skipped").inc()
        return None
    custody = await _er._escrow_custody_balance(job_id)
    if custody is None or custody != expected:
        if custody is not None:
            _er._logger.info(
                "ESCROW_FEE_SWEEP deferred for job_id=%s: custody %s != residue %s — an owed leg may still be pending",
                job_id,
                custody,
                expected,
            )
        _er.escrow_fee_sweep_total.labels(result="skipped").inc()
        return None
    return await _er._submit_fee_sweep_tx(job_id, job_id, expected)
