"""``aitbc ai submit`` — job submission, payload/constraint builders, and the --wait poller."""

import os
import time
import uuid
from decimal import Decimal
from typing import Any, cast

import click

import aitbc_cli.commands.ai as _ai

from ...utils.http_client import get_logger

from ._group import ai

logger = get_logger(__name__.rpartition(".")[0])

_TERMINAL_STATES = {"COMPLETED", "FAILED", "CANCELED", "EXPIRED"}

# Statuses that mean "try again" rather than "the request was wrong": no
# response at all (DNS/TCP/timeout — the gateway or upstream is down), the
# whole 5xx range (gateway blips, upstream restarts), and the few 4xx that
# are explicitly transient (408 timeout, 425 too early, 429 rate limited).
_TRANSIENT_STATUSES = {408, 425, 429}

# Payment states after job completion that can no longer release to the
# provider, so --wait should surface the outcome instead of polling to timeout.
_PAYMENT_RELEASE_TERMINAL = {"refunded", "failed", "disputed", "settlement_failed"}

# zk_status values that still permit escrow release (mirrors the coordinator's
# _computation_is_correct). Anything else means the ZK gate already failed the
# job and the escrow is heading for a refund, not a release.
_ZK_CORRECT_STATUSES = {"verified", "not_required"}


def _is_transient_error(e: _ai.NetworkError) -> bool:
    """True when the failure is a gateway/network blip worth retrying."""
    status = _ai.http_response_status(e)
    return status is None or status >= 500 or status in _TRANSIENT_STATUSES


def _abort_network_error(ctx, e: _ai.NetworkError) -> None:
    """Label submit failures honestly: server answered vs unreachable.

    A 4xx/5xx means the coordinator evaluated and rejected the request —
    reporting that as "Network error" misleads operators into checking
    connectivity for what is a client-input problem (#2216).
    """
    if _ai.is_unauthorized(e):
        _ai.abort(ctx, _ai._login_hint(ctx))
    status = _ai.http_response_status(e)
    detail = _ai.http_error_detail(e)
    if status is not None:
        _ai.abort(ctx, f"Server rejected the request (HTTP {status}): {detail or e}", from_exception=e)
    _ai.abort(ctx, f"Network error: {detail or e}", from_exception=e)


def _accept_not_ready(e: _ai.NetworkError) -> bool:
    """True when the coordinator says the payment is not held for acceptance yet.

    #2952: ``payment_status=escrowed`` means the escrow is still sealing or a
    release is in flight — the accept endpoint only answers once the result
    moves the payment to ``pending_acceptance``. That 409 is a race, not a
    failure: the wait loop should poll again instead of warning once and
    never retrying.
    """
    return _ai.http_response_status(e) == 409 and "no payment awaiting acceptance" in (_ai.http_error_detail(e) or "").lower()


def _try_auto_accept(http_client: _ai.AITBCHTTPClient, job_id: str, accept_key: str) -> bool:
    """Attempt one idempotent accept; returns True if no retry is wanted."""
    try:
        _ai._post_idempotent(http_client, f"/v1/jobs/{job_id}/accept", idempotency_key=accept_key)
    except _ai.NetworkError as e:
        if _is_transient_error(e):
            # Gateway blip: retry the accept on the next poll — the
            # Idempotency-Key makes the replay safe.
            logger.warning("Transient error accepting job %s (will retry): %s", job_id, e)
            return False
        if _accept_not_ready(e):
            logger.info("Job %s payment not awaiting acceptance yet; will retry", job_id)
            return False
        logger.warning("Could not auto-accept job %s: %s", job_id, e)
    except _ai._OPS_ERRORS as e:
        logger.warning("Could not auto-accept job %s: %s", job_id, e)
    return True


def _await_payment_release(
    ctx,
    http_client: _ai.AITBCHTTPClient,
    job_id: str,
    payment_id: str,
    status: dict[str, Any],
    state: str,
    timed_out,
    poll_interval: float,
) -> tuple[dict[str, Any], str]:
    """Wait briefly for the escrow release to land after job completion.

    For paid jobs, the miner triggers escrow release after submitting the
    result. Allow a short extra window for payment_status to flip; if the
    coordinator is holding the payment for customer acceptance, accept it
    on behalf of the customer so a --wait invocation runs end-to-end.
    """
    accept_attempted = False
    while status.get("payment_status") != "released":
        payment_status = status.get("payment_status")
        zk_status = status.get("zk_status")
        if payment_status in _PAYMENT_RELEASE_TERMINAL or (zk_status and zk_status not in _ZK_CORRECT_STATUSES):
            break
        if timed_out():
            _ai.abort(
                ctx,
                f"Job {job_id} completed but payment {payment_id} was not released within timeout",
            )
        # #2952: only pending_acceptance can be accepted — "escrowed" here is
        # seal/release latency, and POSTing accept for it only earns a 409.
        # #2951: bail early when the payment is already terminal or the ZK
        # gate failed the proof — polling to timeout would just waste time.
        # Each retry mints a fresh Idempotency-Key: a recorded 409 rejection
        # must not be replayed under the same key once the window opens.
        if not accept_attempted and payment_status == "pending_acceptance":
            accept_attempted = _try_auto_accept(http_client, job_id, _ai._new_idempotency_key(f"ai-accept-{job_id}"))
        time.sleep(min(poll_interval, 2.0))
        try:
            status = http_client.get(f"/v1/jobs/{job_id}")
        except _ai.NetworkError as e:
            if _is_transient_error(e):
                _ai.warning(f"Transient error polling job {job_id} (still waiting): {e}")
                continue
            _ai.abort(ctx, f"Network error while waiting for payment release: {e}", from_exception=e)
        state = status.get("state", state)
        if state != "COMPLETED":
            break
    return status, state


def _completed_job_payload(
    http_client: _ai.AITBCHTTPClient,
    job_id: str,
    payment_id: str | None,
    status: dict[str, Any],
    state: str,
) -> dict[str, Any]:
    """Fetch result and payment details for a completed job into the output dict."""
    try:
        result_data = http_client.get(f"/v1/jobs/{job_id}/result")
    except _ai.NetworkError as e:
        result_data = None
        logger.warning("Could not fetch result for %s: %s", job_id, e)

    escrow_tx_hash: str | None = None
    if payment_id and status.get("payment_status") == "released":
        try:
            payment = http_client.get(f"/v1/jobs/{job_id}/payment")
            # #2359: transaction_hash is the release tx; the lock hash is
            # escrow_tx_hash. Fall back for coordinators that predate the field.
            escrow_tx_hash = payment.get("escrow_tx_hash") or payment.get("transaction_hash")
        except _ai.NetworkError as e:
            logger.warning("Could not fetch payment for %s: %s", job_id, e)
        except _ai._OPS_ERRORS:
            logger.debug("Could not fetch payment for %s", job_id, exc_info=True)

    completed_at: str | None = None
    if isinstance((result_data or {}).get("receipt"), dict):
        completed_at = result_data["receipt"].get("timestamp")  # type: ignore[index]

    return {
        "job_id": job_id,
        "state": state,
        "payment_id": payment_id,
        "payment_status": status.get("payment_status"),
        "escrow_tx_hash": escrow_tx_hash,
        "result": result_data,
        "receipt": (result_data or {}).get("receipt"),
        "completed_at": completed_at,
        "status": status,
    }


def _wait_for_job(
    ctx,
    http_client: _ai.AITBCHTTPClient,
    job_id: str,
    payment_id: str | None,
    timeout: float,
    poll_interval: float,
    output_format: str,
) -> None:
    """Poll job status until terminal, then wait for payment release if needed."""
    click.echo(f"Waiting for job {job_id} (timeout: {timeout}s, poll: {poll_interval}s)")
    started = time.time()
    status: dict[str, Any] = {}
    state = "QUEUED"

    def _timed_out() -> bool:
        return time.time() - started >= timeout

    try:
        while state not in _TERMINAL_STATES:
            if _timed_out():
                _ai.abort(ctx, f"Timed out waiting for job {job_id}; last state: {state}")
            time.sleep(poll_interval)
            try:
                status = http_client.get(f"/v1/jobs/{job_id}")
            except _ai.NetworkError as e:
                if _is_transient_error(e):
                    # A gateway 502/timeout must not abandon --wait: the job
                    # may still be sealing. Keep polling until the timeout.
                    _ai.warning(f"Transient error polling job {job_id} (still waiting): {e}")
                    continue
                _ai.abort(ctx, f"Network error while waiting for job {job_id}: {e}", from_exception=e)
            state = status.get("state", state)

        if payment_id and state == "COMPLETED":
            status, state = _await_payment_release(
                ctx, http_client, job_id, payment_id, status, state, _timed_out, poll_interval
            )

        if state == "COMPLETED":
            _ai.output(
                _completed_job_payload(http_client, job_id, payment_id, status, state),
                output_format,
                title=f"Job completed: {job_id}",
            )
        else:
            _ai.output(
                {
                    "job_id": job_id,
                    "state": state,
                    "payment_id": payment_id,
                    "payment_status": status.get("payment_status"),
                    "status": status,
                },
                output_format,
                title=f"Job finished with {state}",
            )
    except KeyboardInterrupt:
        click.echo(f"\nInterrupted; cancelling job {job_id} if still active...")
        try:
            _ai._post_idempotent(
                http_client,
                f"/v1/jobs/{job_id}/cancel",
                idempotency_key=_ai._new_idempotency_key(f"ai-cancel-{job_id}"),
            )
        except _ai._OPS_ERRORS as e:
            logger.warning("Could not cancel job %s after interrupt: %s", job_id, e)
        _ai.abort(ctx, f"Wait for job {job_id} cancelled by user")


def _fill_media_payload(
    payload: dict[str, Any], http_client: _ai.AITBCHTTPClient, input_url, model, output_format, prompt
) -> None:
    """Fill transcribe/reencode payload fields, uploading local input first."""
    if input_url:
        media_url, filename = _ai._media_url(input_url, http_client)
        if media_url:
            payload["url"] = media_url
        if filename:
            payload["filename"] = filename
    if model:
        payload["model"] = model
    if output_format:
        payload["output_format"] = output_format
    if prompt:
        payload["prompt"] = prompt


def _submit_payload(
    http_client: _ai.AITBCHTTPClient,
    job_type: str,
    prompt: str | None,
    model: str | None,
    input_url: str | None,
    output_format: str | None,
) -> dict[str, Any]:
    """Build the job payload in the shape the coordinator expects per job type."""
    payload: dict[str, Any] = {"type": job_type}
    if job_type == "inference":
        payload["prompt"] = prompt or ""
        if model:
            payload["model"] = model
    elif job_type in ("transcribe", "reencode"):
        _fill_media_payload(payload, http_client, input_url, model, output_format, prompt)
    else:
        if prompt:
            payload["prompt"] = prompt
        if model:
            payload["model"] = model
    return payload


def _require_media_input(ctx, job_type: str, input_url: str | None) -> None:
    """#2988: transcribe/reencode cannot execute without an input URL/path —
    a paid submit missing it would lock escrow for a job no worker can run."""
    if job_type in ("transcribe", "reencode") and not input_url:
        _ai.abort(ctx, f"--input/--url is required for --type {job_type}")


def _apply_compliance(ctx, constraints: dict[str, Any], compliance_framework, classification) -> None:
    """Validate and apply the data-classification constraint for a framework."""
    if not compliance_framework:
        return
    policy = _ai.load_policy_template(compliance_framework)
    if not classification:
        _ai.abort(ctx, f"--classification is required when --compliance-framework is set ({compliance_framework})")
    label = _ai.normalize_classification(classification)
    if not policy.allows_classification(label):
        _ai.abort(ctx, f"Classification '{label.value}' is not allowed by framework '{compliance_framework}'")
    constraints["data_classification"] = label.value


def _apply_simple_constraints(
    constraints: dict[str, Any],
    *,
    min_reputation,
    zk_proof_required,
    bond_required,
    min_bond_amount,
    deterministic_decoding,
    decode_seed,
    acceptance_window,
) -> None:
    """Copy the flag/value options into the job's constraints dict."""
    if min_reputation is not None:
        constraints["min_reputation"] = min_reputation
    if zk_proof_required:
        constraints["zk_proof_required"] = True
    if bond_required:
        constraints["bond_required"] = True
    if min_bond_amount is not None:
        constraints["min_bond_amount"] = min_bond_amount
    if deterministic_decoding:
        constraints["deterministic_decoding"] = True
        if decode_seed is not None:
            constraints["decode_seed"] = decode_seed
    if acceptance_window is not None:
        constraints["acceptance_window_seconds"] = acceptance_window


def _reject_auto_reinvest(ctx, auto_reinvest_pct) -> None:
    """#4534: fail closed — chain-side AUTO_STAKE emission was retired (v9,
    the type is in DEAD_RECORD_TYPES and consensus-unsealable), so accepting
    the flag would report a ``scheduled`` reinvestment that never happens."""
    if auto_reinvest_pct is not None:
        _ai.abort(
            ctx,
            "--auto-reinvest-pct is not supported: chain-side auto-stake emission was removed "
            "(AUTO_STAKE is consensus-unsealable, see #4534) and no reinvestment would ever happen",
        )


def _reject_confidential(ctx, confidential: bool) -> None:
    """#2474: fail closed — the coordinator rejects confidential/TEE
    constraints since #2375 removed attestation; sending one anyway
    would dispatch the job as an ordinary, non-confidential job."""
    if confidential:
        _ai.abort(
            ctx,
            "--confidential is not supported: TEE attestation was removed in #2375 "
            "and the coordinator rejects confidential/TEE job constraints",
        )


def _apply_payment_fields(
    ctx,
    job_data: dict[str, Any],
    *,
    payment,
    currency,
    buyer_address,
    wallet_address,
    provider_address,
    offer_id,
    offer_quantity,
) -> None:
    """Attach offer reference and escrow fields for paid/bought jobs."""
    if offer_id:
        job_data["offer_id"] = offer_id
        if offer_quantity is not None:
            job_data["offer_quantity"] = str(offer_quantity)
    if not (payment or offer_id):
        return
    if not buyer_address and wallet_address:
        buyer_address = wallet_address
    if not buyer_address:
        _ai.abort(ctx, "buyer_address is required for paid jobs: set --wallet, --buyer-address, or CUSTOMER_WALLET_ADDRESS")
    job_data["buyer_address"] = buyer_address
    if payment:
        job_data["payment_amount"] = str(Decimal(str(payment)))
    job_data["payment_currency"] = currency or "AITBC"
    resolved_provider = provider_address or os.environ.get("SHOP_WALLET_ADDRESS")
    if resolved_provider:
        job_data["provider_address"] = resolved_provider
    elif not offer_id:
        # A paid job without an offer has no server-side provider
        # resolution — it would be created and queue forever.
        _ai.abort(
            ctx,
            "provider_address is required for paid jobs without --offer-id: set --provider-address or SHOP_WALLET_ADDRESS",
        )


def _attach_shop_access(ctx, job_data: dict[str, Any], *, payment=None, offer_id=None) -> str | None:
    """Mint shop-gate credentials for gated-shop job types (#2316, #2321, #2322).

    ``ai submit --type transcribe`` lands on the miner's whisper call, which
    is gated by per-job tokens only the market service can verify — and only
    the buyer-side CLI holds the user-tier key that registers them
    (``POST /v1/market/jobs``). Embed the credential triple in the payload so
    the miner forwards it verbatim (#1612). The market job id is deliberately
    distinct from the coordinator job id: it is a pure token record whose
    escrow binding can never alias the coordinator escrow — the real escrow
    key travels separately as ``payload.escrow_job_id`` when the market job
    is registered after submission (#2322). Returns the ``market_job_id``
    for that deferred registration, or None for non-gated job types.

    Paid submissions only (#2321): an unpaid transcribe job is dispatchable
    (``_payment_blocks_dispatch`` returns None when no payment is priced),
    so minting here would hand a free job a valid shop token. The predicate
    ``payment or offer_id`` matches the escrow path — an offer-bound submit
    is priced from the quote server-side — and mirrors the pre-flight check
    at the call site. The plaintext ``access_secret`` must stay in the
    payload: the miner has no market credential of its own and forwards the
    triple verbatim to the gated endpoint, which verifies it against the
    market service; the market row stores only the digest.
    """
    if job_data["payload"].get("type") != "transcribe":
        return None
    if not (payment or offer_id):
        return None
    import secrets

    market_job_id = f"ai_job_{uuid.uuid4().hex[:16]}"
    payload = job_data["payload"]
    payload["access_key"] = secrets.token_urlsafe(16)
    payload["access_secret"] = secrets.token_urlsafe(32)
    payload["market_job_id"] = market_job_id
    return market_job_id


def _register_shop_access_if_paid(
    ctx,
    job_data: dict[str, Any],
    market_job_id: str | None,
    coordinator_job_id: str,
    *,
    model,
    payment,
    escrow_amount,
    private_key=None,
) -> bool:
    """#2322: register the deferred market job once the coordinator job id —
    the on-chain escrow key the market verify endpoint checks — is known.
    One POST; a failure costs the gated-shop token. No-op for unpaid
    submits (``market_job_id`` is None — #2321). Returns False when a paid
    gated submit's registration failed — #4450: the market now refuses
    offerless token records, and a job whose token cannot verify is doomed
    at the shop, so the caller must not lock its escrow.
    """
    if market_job_id is None:
        return True
    return _register_shop_access_job(
        ctx,
        job_data,
        market_job_id,
        coordinator_job_id,
        model=model,
        payment=payment,
        escrow_amount=escrow_amount,
        private_key=private_key,
    )


def _register_shop_access_job(
    ctx,
    job_data: dict[str, Any],
    market_job_id: str,
    coordinator_job_id: str,
    *,
    model,
    payment,
    escrow_amount,
    private_key=None,
) -> bool:
    """Register the deferred market job once the coordinator job id is known.

    #2322: the market verify endpoint binds the token to on-chain escrow at
    call time; for ``ai submit`` that escrow is keyed by the coordinator job
    id, so it is recorded as ``payload.escrow_job_id`` on the token record.
    The payment amount mirrors what the coordinator will actually lock
    (``result.payment_amount``), falling back to ``--payment``.
    """
    from ..market.jobs import _register_paid_market_job, _shop_gate_offer

    payload = job_data["payload"]
    try:
        amount = (
            Decimal(str(escrow_amount)) if escrow_amount is not None else (Decimal(str(payment)) if payment else Decimal("0"))
        )
    except ArithmeticError:
        amount = Decimal("0")
    # #4450: the token must name the offer it bills against — verify answers
    # provider_address/service_type/model from the offer's service row, so
    # an offerless registration mints a token the shop gate 403s.
    offer = _shop_gate_offer(
        offer_id=job_data.get("offer_id"),
        provider_address=job_data.get("provider_address"),
        service_type="whisper",
        model=model,
    )
    return (
        _register_paid_market_job(
            ctx,
            market_job_id,
            offer or {"model": model or ""},
            str(job_data.get("buyer_address") or ""),
            str(job_data.get("provider_address") or ""),
            "whisper",
            amount,
            access_key=payload["access_key"],
            access_secret=payload["access_secret"],
            escrow_job_id=coordinator_job_id,
            signer_key=private_key,
        )
        is not None
    )


def _register_shop_access_or_abort(
    ctx,
    job_data: dict[str, Any],
    market_job_id: str | None,
    coordinator_job_id: str,
    *,
    model,
    payment,
    escrow_amount,
    private_key=None,
) -> None:
    """#4450: register the deferred shop token and refuse to escrow a job
    whose token cannot verify — the gated endpoint would 401/403 after the
    lock, so the accepted job is left unpaid and expires instead."""
    if _register_shop_access_if_paid(
        ctx,
        job_data,
        market_job_id,
        coordinator_job_id,
        model=model,
        payment=payment,
        escrow_amount=escrow_amount,
        private_key=private_key,
    ):
        return
    _ai.abort(
        ctx,
        f"Job {coordinator_job_id} was accepted but its shop access token could not be "
        "registered with the market — the gated endpoint would refuse it. "
        "No escrow was locked; resubmit once the market is reachable and "
        "the provider's offer resolves.",
    )


def _secure_escrow(
    ctx,
    http_client: _ai.AITBCHTTPClient,
    rpc_url: str,
    result: dict[str, Any],
    job_id: str,
    *,
    currency,
    buyer_address,
    provider_address,
    private_key,
    chain_id,
    offer_id,
    offer_quantity,
    idempotency_key=None,
    buyer_agent_id=None,
    provider_agent_id=None,
    market_job_id=None,
):
    """If the coordinator priced the job but did not secure an escrow, sign the
    ESCROW_LOCK tx and create the payment in a second step."""
    payment_id = result.get("payment_id")
    if payment_id or not result.get("payment_amount") or not private_key:
        return payment_id
    node_wallet_addr = result.get("node_wallet_address")
    if not node_wallet_addr:
        _ai.abort(ctx, "coordinator did not return node_wallet_address; cannot build ESCROW_LOCK")
    payment_amount = result.get("payment_amount")
    if payment_amount is None:
        _ai.abort(ctx, "coordinator did not return payment_amount")
    payment_token = str(result.get("payment_token") or currency or "AITBC")
    # Resolve the chain id in its own try: only this failure gets the
    # CHAIN_ID hint; other errors (amount, nonce, coordinator) get the bare
    # recovery hint. Resolution stays lazy — it runs only when an escrow is
    # actually needed, never for already-paid submissions.
    try:
        resolved_chain_id = chain_id or _ai.resolve_chain_id(ctx, rpc_url)
    except _ai.CLIError as e:
        _ai.abort(
            ctx,
            f"{e} — job {job_id} was accepted but its escrow could not be secured; "
            f"set CHAIN_ID and fund it with 'aitbc ai pay --job-id {job_id}'",
            from_exception=e,
        )
    try:
        payment_result = _ai._create_escrow_payment(
            ctx,
            http_client,
            rpc_url,
            job_id,
            str(payment_amount),
            payment_token,
            buyer_address,
            str(result.get("provider_address") or provider_address or os.environ.get("SHOP_WALLET_ADDRESS") or ""),
            private_key,
            str(node_wallet_addr),
            resolved_chain_id,
            offer_id,
            offer_quantity,
            idempotency_key=idempotency_key,
            buyer_agent_id=buyer_agent_id,
            provider_agent_id=provider_agent_id,
            market_job_id=market_job_id,
        )
    except _ai.CLIError as e:
        # The job was already accepted by the coordinator; name it so the
        # operator can fund it instead of resubmitting.
        _ai.abort(
            ctx,
            f"{e} — job {job_id} was accepted but its escrow could not be secured; fund it with 'aitbc ai pay --job-id {job_id}'",
            from_exception=e,
        )
    payment_id = payment_result.get("payment_id")
    _ai._report_escrow_outcome(ctx, job_id, payment_result)
    return payment_id


@ai.command(
    epilog="""Examples:

  aitbc ai submit --prompt 'transcribe audio'

  aitbc ai submit --prompt 'generate summary' --model gpt-4o --wallet genesis"""
)
@click.option("--wallet", help="Wallet name")
@click.option("--type", "job_type", help="Job type")
@click.option("--prompt", help="Job prompt")
@click.option("--model", help="Ollama model to use")
@click.option("--payment", type=float, help="Payment amount")
@click.option("--currency", default=None, help="Payment currency (default: AITBC)")
@click.option("--buyer-address", callback=_ai._party_option_value, help="Customer wallet address for escrow")
@click.option("--provider-address", callback=_ai._party_option_value, help="Provider wallet address for escrow")
@click.option(
    "--buyer-agent-id",
    callback=_ai._party_option_value,
    help="Buyer agent id; payment address resolved via coordinator",
)
@click.option(
    "--provider-agent-id",
    callback=_ai._party_option_value,
    help="Provider agent id; payment address resolved via coordinator",
)
@click.option("--offer-id", help="Market offer this job is bought against")
@click.option("--offer-quantity", type=Decimal, default=None, help="How many of the offer's price units to buy (default: 1)")
@click.option(
    "--acceptance-window", type=int, default=None, help="Seconds after completion before payment auto-releases (default: 0)"
)
@click.option("--min-reputation", type=float, help="Minimum provider reputation score (0-1) required for this job")
@click.option(
    "--zk-proof-required/--no-zk-proof-required", default=False, help="Require a ZK receipt proof before escrow release"
)
@click.option(
    "--confidential",
    is_flag=True,
    help="Mark this job as confidential (unsupported: rejected — TEE attestation removed in #2375)",
)
@click.option(
    "--auto-reinvest-pct",
    type=float,
    default=None,
    help="Percentage of released payment to auto-stake (unsupported: rejected — the AUTO_STAKE emitters were removed and the type is consensus-unsealable, see #4534)",
)
@click.option(
    "--bond-required/--no-bond-required",
    default=False,
    help="Require the provider to have an active performance bond",
)
@click.option("--min-bond-amount", type=float, default=None, help="Minimum bond amount required for provider eligibility")
@click.option(
    "--deterministic-decoding/--no-deterministic-decoding",
    default=False,
    help="Use deterministic decoding for reproducible verification",
)
@click.option("--decode-seed", type=int, default=None, help="Seed for deterministic decoding (auto-assigned if unset)")
@click.option("--input", "--url", "input_url", help="Input URL or path for transcribe/reencode jobs")
@click.option("--output-format", default=None, help="Output format for reencode jobs (e.g. mp4, mp3)")
@click.option("--classification", default=None, help="Data classification label (e.g. public, pii, phi)")
@click.option(
    "--compliance-framework", default=None, envvar="AITBC_COMPLIANCE_FRAMEWORK", help="Compliance framework to enforce"
)
@_ai.wallet_password_options
@click.option("--chain-id", help="Chain ID")
@click.option("--rpc-url", help="RPC URL")
@click.option("--coordinator-url", help="Coordinator URL")
@click.option("--wait", is_flag=True, help="Wait for the job to reach a terminal state")
@click.option("--timeout", type=float, default=300, help="Maximum seconds to wait for a terminal state (default: 300)")
@click.option("--poll-interval", type=float, default=5, help="Seconds between status polls (default: 5)")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def submit(
    ctx,
    wallet,
    job_type,
    prompt,
    model,
    payment,
    currency,
    buyer_address,
    provider_address,
    buyer_agent_id,
    provider_agent_id,
    offer_id,
    offer_quantity,
    acceptance_window,
    min_reputation,
    zk_proof_required,
    confidential,
    auto_reinvest_pct,
    bond_required,
    min_bond_amount,
    deterministic_decoding,
    decode_seed,
    input_url,
    output_format,
    classification,
    compliance_framework,
    password,
    password_file,
    password_stdin,
    chain_id,
    rpc_url,
    coordinator_url,
    wait,
    timeout,
    poll_interval,
    format,
):
    """Submit a new AI job to the coordinator with a prompt and optional model."""
    config = _ai.get_config()

    try:
        _require_media_input(ctx, job_type or "inference", input_url)
        _reject_confidential(ctx, confidential)
        _reject_auto_reinvest(ctx, auto_reinvest_pct)

        # Get coordinator URL
        coord_url = _ai._coordinator_base_url(ctx, coordinator_url)
        if not coord_url:
            _ai.abort(ctx, "Coordinator URL not configured")

        rpc_url = rpc_url or config.blockchain_rpc_url or "http://localhost:8202"
        if not rpc_url:
            _ai.abort(ctx, "RPC URL not configured")

        wallet_address, private_key, _ = _ai.load_wallet_for_payment(
            ctx, wallet_name=wallet, password=password, password_file=password_file, password_stdin=password_stdin
        )
        # Resolve the buyer once: the job POST and the escrow lock must pay
        # from the same address, so the lock falls back to the wallet the
        # same way _apply_payment_fields does for the POST.
        buyer_address = buyer_address or wallet_address

        if buyer_agent_id or provider_agent_id:
            if not (payment or offer_id):
                _ai.abort(ctx, "--buyer-agent-id / --provider-agent-id require a paid submission (--payment or --offer-id)")
            bind_chain = chain_id or _ai.resolve_chain_id(ctx, rpc_url)
            buyer_address, provider_address, buyer_agent_id, provider_agent_id = _ai.resolve_escrow_parties(
                ctx,
                buyer=buyer_address,
                provider=provider_address or os.environ.get("SHOP_WALLET_ADDRESS"),
                buyer_agent_id=buyer_agent_id,
                provider_agent_id=provider_agent_id,
                chain_id=bind_chain,
            )

        # Auth once and reuse for media upload and job submission.
        headers = _ai._require_auth_headers(ctx)
        # #2426: breaker off — slow coordinator calls (the escrow POST can
        # legitimately run for minutes while the lock seals) must not open
        # the breaker and kill the --wait poll path mid-submission. Same
        # precedent as the market escrow/host payment clients.
        http_client = _ai.AITBCHTTPClient(base_url=coord_url, timeout=30, headers=headers, enable_circuit_breaker=False)

        # Prepare job data in the JobCreate shape expected by coordinator-api
        job_type = job_type or "inference"
        job_data: dict[str, Any] = {
            "payload": _submit_payload(http_client, job_type, prompt, model, input_url, output_format),
            "constraints": {},
            "ttl_seconds": 900,
        }
        _apply_compliance(ctx, job_data["constraints"], compliance_framework, classification)
        _apply_simple_constraints(
            job_data["constraints"],
            min_reputation=min_reputation,
            zk_proof_required=zk_proof_required,
            bond_required=bond_required,
            min_bond_amount=min_bond_amount,
            deterministic_decoding=deterministic_decoding,
            decode_seed=decode_seed,
            acceptance_window=acceptance_window,
        )
        _apply_payment_fields(
            ctx,
            job_data,
            payment=payment,
            currency=currency,
            buyer_address=buyer_address,
            wallet_address=wallet_address,
            provider_address=provider_address,
            offer_id=offer_id,
            offer_quantity=offer_quantity,
        )
        market_job_id = _attach_shop_access(ctx, job_data, payment=payment, offer_id=offer_id)

        # Pre-flight the chain round-trips the escrow step needs anyway when
        # we will sign it ourselves: an unreachable RPC or a missing buyer
        # account aborts here, before the coordinator holds an
        # accepted-but-unfunded job until TTL.
        if (payment or offer_id) and private_key:
            chain_id = chain_id or _ai.resolve_chain_id(ctx, rpc_url)
            _ai.get_buyer_nonce(ctx, rpc_url, buyer_address)

        # Submit to coordinator. The Idempotency-Key binds every retry of
        # this submission to one server-side operation (CLI-IDEMPOTENCY-1):
        # a gateway 502 after the job landed replays the recorded response
        # instead of creating a duplicate job.
        submit_key = _ai._new_idempotency_key("ai-submit")
        result = _ai._post_idempotent(http_client, "/v1/jobs", json=job_data, idempotency_key=submit_key)

        job_id = cast(str, result.get("job_id"))
        _ai.success(f"Job submitted: {job_id}")

        _register_shop_access_or_abort(
            ctx,
            job_data,
            market_job_id,
            job_id,
            model=model,
            payment=payment,
            escrow_amount=result.get("payment_amount"),
            private_key=private_key,
        )

        payment_id = _secure_escrow(
            ctx,
            http_client,
            rpc_url,
            result,
            job_id,
            currency=currency,
            buyer_address=buyer_address,
            provider_address=provider_address,
            private_key=private_key,
            chain_id=chain_id,
            offer_id=offer_id,
            offer_quantity=offer_quantity,
            idempotency_key=f"{submit_key}-escrow",
            buyer_agent_id=buyer_agent_id,
            provider_agent_id=provider_agent_id,
            market_job_id=market_job_id,
        )

        # A paid job whose escrow could not be secured can never be dispatched --
        # the coordinator holds it out of the queue until TTL expiry. Surface
        # that as a failure instead of letting it look like a normal submission.
        # Deliberately-unpaid jobs (no --payment/--offer-id) still succeed.
        if not payment_id and (payment or offer_id or result.get("payment_amount")):
            _ai.abort(
                ctx,
                f"Job {job_id} was accepted but its escrow could not be secured "
                f"(payment_status={result.get('payment_status', 'pending')}); it "
                "would never be dispatched. Resubmit with --provider-address and "
                f"a signing --wallet, or fund it with 'aitbc ai pay --job-id {job_id}'.",
            )

        if not wait:
            _ai.output(result, _ai.resolve_output_format(ctx, format))
            return

        _wait_for_job(
            ctx,
            http_client,
            job_id,
            payment_id,
            timeout,
            poll_interval,
            _ai.resolve_output_format(ctx, format),
        )

    except _ai.NetworkError as e:
        _abort_network_error(ctx, e)
    except _ai._OPS_ERRORS as e:
        _ai.abort(ctx, f"Error submitting job: {e}", from_exception=e)
