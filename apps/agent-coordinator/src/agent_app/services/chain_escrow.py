"""On-chain escrow RPC client for task payments (v0.25 Phase 3).

Thin synchronous client for the blockchain node's escrow routes — the same
surface ``market/escrow.py`` uses:

* ``POST /rpc/escrow/create``            — buyer-signed ESCROW_LOCK settles the lock
* ``POST /rpc/escrow/{job_id}/release``  — settlement-key release to the provider
* ``POST /rpc/escrow/{job_id}/refund``   — settlement-key refund to the buyer

The escrow ``job_id`` is the task's ``task_id`` so the on-chain contract and
the coordinator's bookkeeping entry share one identifier. ``PaymentEscrow``
callbacks keep their ``(chain_id, from, to, amount) -> tx_hash`` signature;
the factories below close over the task-specific context (lock tx, reason)
that the four-argument signature cannot carry.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote

import httpx

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.payment_escrow import EscrowCallback, EscrowStatus
from aitbc.utils.units import units_to_ait

logger = get_logger(__name__)


class EscrowRPCError(RuntimeError):
    """Raised when the chain escrow RPC rejects or fails a submission.

    ``status_code``/``retry_after`` carry the HTTP answer through so the
    task-submit path can tell a retryable "lock not confirmed yet" (425 +
    Retry-After) from a permanent rejection instead of flattening both into
    the same 502.
    """

    def __init__(self, message: str, *, status_code: int | None = None, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


class EscrowReleaseInflight(EscrowRPCError):
    """The chain admitted the release leg but it has not sealed yet (#4506).

    A 202/inflight answer is neither success nor failure: the mutation is in
    flight exactly once and a re-drive dedups to the same hash chain-side.
    Raising here — instead of handing the in-flight hash back as a release
    hash — keeps the coordinator payment-escrow row LOCKED (non-terminal)
    until a later settle sees the sealed success, so the row never claims a
    settled release during the pre-seal window. ``tx_hash`` carries the
    in-flight hash for bookkeeping/dedup evidence.
    """

    def __init__(self, message: str, *, tx_hash: str | None = None, **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.tx_hash = tx_hash


from aitbc.island_deferral import IslandDegradedError as _IslandDegradedError


class EscrowDegradedError(_IslandDegradedError, EscrowRPCError):
    """Deferred submit under island-degraded — dual-typed below so existing
    `except EscrowRPCError` paths log + retry (that IS the deferral) while
    code that must distinguish catches IslandDegradedError."""


def _quote_job_id(job_id: str) -> str:
    """URL-quote an escrow job id for path interpolation (#3397).

    ``job_id`` is the task id — caller-influenced on legacy rows. Raw
    interpolation let ``J/refund?`` turn a release POST into a refund of
    job ``J``; quoting keeps every byte inside one path segment.
    """
    return quote(str(job_id), safe="")


class ChainEscrowClient:
    """Synchronous client for the blockchain escrow RPC.

    Args:
        base_url: Blockchain RPC base URL (``http://127.0.0.1:8202`` on hub).
        api_key: ``X-API-Key`` for the escrow routes (``BLOCKCHAIN_RPC_API_KEY``).
        settlement_api_key: ``X-Settlement-Key`` for release/refund only
            (``BLOCKCHAIN_RPC_SETTLEMENT_API_KEY``, #1917).
        timeout: Per-request timeout in seconds.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        timeout: float = 15.0,
        transport: httpx.BaseTransport | None = None,
        settlement_api_key: str | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        if self._base_url.endswith("/rpc"):
            self._base_url = self._base_url[: -len("/rpc")]
        headers = {"X-API-Key": api_key} if api_key else {}
        self._settlement_api_key = settlement_api_key
        self._transport = transport
        self._client = httpx.Client(base_url=self._base_url, headers=headers, timeout=timeout, transport=transport)

    def close(self) -> None:
        self._client.close()

    def _post(self, path: str, body: dict[str, Any], *, settlement: bool = False) -> dict[str, Any]:
        from aitbc.island_deferral import should_defer

        if should_defer("escrow-submit"):
            raise EscrowDegradedError(f"island-degraded: escrow submit deferred ({path})")
        # Release/refund additionally require the settlement node's dedicated
        # credential (X-Settlement-Key, #1917); create does not.
        headers = {"X-Settlement-Key": self._settlement_api_key} if settlement and self._settlement_api_key else None
        try:
            response = self._client.post(path, json=body, headers=headers)
        except httpx.HTTPError as e:
            raise EscrowRPCError(f"escrow RPC {path} unreachable: {e}") from e
        if response.status_code >= 400:
            retry_after = None
            raw_retry_after = response.headers.get("Retry-After")
            if raw_retry_after:
                try:
                    retry_after = float(raw_retry_after)
                except ValueError:
                    retry_after = None
            raise EscrowRPCError(
                f"escrow RPC {path} returned {response.status_code}: {response.text[:300]}",
                status_code=response.status_code,
                retry_after=retry_after,
            )
        try:
            data = response.json()
        except ValueError as e:
            raise EscrowRPCError(f"escrow RPC {path} returned non-JSON response") from e
        if not isinstance(data, dict):
            raise EscrowRPCError(f"escrow RPC {path} returned unexpected payload: {data!r}")
        return data

    def node_chain_info(self) -> dict[str, Any]:
        """``GET /rpc/proposer`` — the escrow node's primary ``chain_id`` and ``supported_chains``.

        The create route always settles on the node's primary chain
        (``_chain_id()`` — it takes no ``chain_id``), so this answer is the
        authority for which chain an escrow lock — and every later probe —
        actually addresses (#3394).
        """
        try:
            response = self._client.get("/rpc/proposer", timeout=10.0)
        except httpx.HTTPError as e:
            raise EscrowRPCError(f"escrow RPC /rpc/proposer unreachable: {e}") from e
        if response.status_code >= 400:
            raise EscrowRPCError(
                f"escrow RPC /rpc/proposer returned {response.status_code}: {response.text[:300]}",
                status_code=response.status_code,
            )
        try:
            data = response.json()
        except ValueError as e:
            raise EscrowRPCError("escrow RPC /rpc/proposer returned non-JSON response") from e
        return data if isinstance(data, dict) else {}

    def create(
        self,
        *,
        job_id: str,
        buyer: str,
        provider: str,
        amount_units: int,
        lock_tx: dict[str, Any] | None = None,
        lock_signature: str | None = None,
        lock_nonce: int | None = None,
        lock_fee: int | None = None,
        chain_id: str | None = None,
    ) -> dict[str, Any]:
        """Create the on-chain escrow; returns the RPC response dict.

        ``amount_units`` are compute-units (the ``PaymentEscrow`` convention);
        the chain endpoint prices escrows in AIT.
        """
        body: dict[str, Any] = {
            "job_id": job_id,
            "buyer": buyer,
            "provider": provider,
            "amount": str(units_to_ait(amount_units)),
        }
        if lock_tx:
            # The endpoint takes the lock_tx path when present — the signature
            # must be embedded in the tx or it is submitted unsigned.
            body["lock_tx"] = (
                {**lock_tx, "signature": lock_signature} if lock_signature and not lock_tx.get("signature") else lock_tx
            )
        if lock_signature:
            body["lock_signature"] = lock_signature
        if lock_nonce is not None:
            body["lock_nonce"] = lock_nonce
        if lock_fee is not None:
            body["lock_fee"] = lock_fee
        if chain_id:
            # #3394: declare the chain the escrow row was validated against —
            # the route ignores it today but the lock and later probes must
            # never diverge.
            body["chain_id"] = chain_id
        result = self._post("/rpc/escrow/create", body)
        logger.info(
            "On-chain escrow created: job_id=%s contract=%s lock_tx=%s",
            job_id,
            result.get("contract_id"),
            result.get("lock_tx_hash"),
        )
        return result

    def release(
        self,
        job_id: str,
        *,
        job_tx_hash: str | None = None,
        amount_units: int | None = None,
        auto_reinvest_pct: float | None = None,
    ) -> dict[str, Any]:
        """Release escrow to the provider; returns the RPC response dict.

        ``amount_units`` bills a partial amount (the chain refunds the unbilled
        remainder to the buyer); omitting it releases the whole lock.
        ``auto_reinvest_pct`` asks the chain to stake that share of the release
        for the escrow's recorded provider — the stake address is derived from
        the contract on the chain side, so it cannot be redirected from here.
        The response may then carry ``reinvest_stake_id``/``reinvest_amount``.
        """
        body: dict[str, Any] = {}
        if job_tx_hash:
            body["job_tx_hash"] = job_tx_hash
        if amount_units is not None:
            body["amount"] = str(units_to_ait(amount_units))
        if auto_reinvest_pct is not None:
            body["auto_reinvest_pct"] = str(auto_reinvest_pct)
        result = self._post(f"/rpc/escrow/{_quote_job_id(job_id)}/release", body, settlement=True)
        tx_hash = result.get("tx_hash") or result.get("release_tx_hash")
        logger.info("On-chain escrow released: job_id=%s tx=%s", job_id, tx_hash)
        return result

    def refund(self, job_id: str, *, reason: str = "timeout") -> str | None:
        """Refund escrow to the buyer; returns the refund tx hash."""
        result = self._post(f"/rpc/escrow/{_quote_job_id(job_id)}/refund", {"reason": reason}, settlement=True)
        tx_hash = result.get("refund_tx_hash") or result.get("tx_hash")
        logger.info("On-chain escrow refunded: job_id=%s tx=%s", job_id, tx_hash)
        return str(tx_hash) if tx_hash else None

    def get_escrow_record(self, job_id: str) -> dict[str, Any] | None:
        """Return the node's escrow record for ``job_id``; ``None`` on 404.

        The point-read is the reconciliation truth for the orphan sweeper
        (#2998): transport errors and non-404 refusals raise
        ``EscrowRPCError`` so a sweep never mistakes "could not tell" for
        "no escrow". The atask escrow's on-chain id IS the task id —
        ``make_lock_submitter`` submits ``job_id=task_id``.
        """
        try:
            response = self._client.get(f"/rpc/escrow/{_quote_job_id(job_id)}", timeout=10.0)
        except httpx.HTTPError as e:
            raise EscrowRPCError(f"escrow RPC get {job_id} unreachable: {e}") from e
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise EscrowRPCError(
                f"escrow RPC get {job_id} returned {response.status_code}: {response.text[:300]}",
                status_code=response.status_code,
            )
        try:
            data = response.json()
        except ValueError as e:
            raise EscrowRPCError(f"escrow RPC get {job_id} returned non-JSON response") from e
        return data if isinstance(data, dict) else None

    def transaction_status(self, tx_hash: str, chain_id: str | None = None) -> dict[str, Any] | None:
        """Return the chain's record for ``tx_hash``; ``None`` when unreadable.

        The answer carries ``status`` (``confirmed`` / ``rejected`` / the
        pending view) and, for apply-time rejections, ``rejected_reason`` /
        ``rejected_at_height``. A lookup failure is ``None`` — callers must
        treat unknown as "not proven dead", never as rejected.
        """
        params = {"chain_id": chain_id} if chain_id else None
        try:
            response = self._client.get(f"/rpc/transaction/{tx_hash}", params=params, timeout=5.0)
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        try:
            data = response.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    async def transaction_status_async(self, tx_hash: str, chain_id: str | None = None) -> dict[str, Any] | None:
        """Async variant of :meth:`transaction_status` for event-loop hot paths."""
        params = {"chain_id": chain_id} if chain_id else None
        client_kwargs: dict[str, Any] = {
            "base_url": self._base_url,
            "headers": self._client.headers,
            "timeout": 5.0,
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                response = await client.get(f"/rpc/transaction/{tx_hash}", params=params)
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        try:
            data = response.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def transaction_probe(self, tx_hash: str, chain_id: str | None = None) -> dict[str, Any] | None:
        """Probe ``/rpc/transaction/{tx_hash}`` distinguishing proven-absent from unreadable (#3026).

        Same endpoint as :meth:`transaction_status`, but a 404 is a *proven*
        absence — the node checked both the sealed ``transaction`` table and
        its mempool and has no record — returned as
        ``{"status": "absent", "state": "absent"}``. ``None`` still means the
        probe itself failed (transport error, non-200/404, non-JSON): unknown
        is never absent, and callers must not act on it as death.
        """
        params = {"chain_id": chain_id} if chain_id else None
        try:
            response = self._client.get(f"/rpc/transaction/{tx_hash}", params=params, timeout=5.0)
        except httpx.HTTPError:
            return None
        if response.status_code == 404:
            return {"tx_hash": tx_hash, "status": "absent", "state": "absent"}
        if response.status_code != 200:
            return None
        try:
            data = response.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def list_transactions(
        self,
        *,
        transaction_type: str,
        job_id: str,
        chain_id: str | None = None,
        limit: int = 50,
        before_id: int | None = None,
    ) -> list[dict[str, Any]] | None:
        """Query sealed transactions filtered by type + ``payload.job_id`` (#3085).

        The attestation release sweep discovers a buyer's sealed
        ``software_job`` record by job id — the same index the chain's own
        escrow dedupe lookups use — instead of depending on the provider
        executor's volatile quote state or a delivered ``task_attest``
        message. Returns the row list, or ``None`` when the probe itself
        failed (transport error, non-200, non-list answer): unknown is
        never "no attestation".
        """
        params: dict[str, Any] = {
            "transaction_type": transaction_type,
            "job_id": job_id,
            "limit": limit,
        }
        if chain_id:
            params["chain_id"] = chain_id
        if before_id is not None:
            params["before_id"] = before_id
        try:
            response = self._client.get("/rpc/transactions", params=params, timeout=10.0)
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        try:
            data = response.json()
        except ValueError:
            return None
        return data if isinstance(data, list) else None

    def node_wallet(self) -> str | None:
        """Return the settlement node's wallet address (escrow custodian).

        Read from the RPC ``/health`` endpoint — the same source
        ``get_node_wallet`` uses. Older nodes report only ``proposer_id``.
        """
        try:
            response = self._client.get("/health")
            if response.status_code != 200:
                return None
            data = response.json()
            if isinstance(data, dict):
                wallet = data.get("node_wallet") or data.get("proposer_id")
                return str(wallet) if wallet else None
        except (httpx.HTTPError, ValueError):
            pass
        return None


def _addr_eq(recorded: Any, local: Any) -> bool:
    """Case-insensitive address compare for record↔row binding (#3381)."""
    return bool(recorded) and bool(local) and str(recorded).strip().lower() == str(local).strip().lower()


def record_matches_entry(record: dict[str, Any] | None, entry: Any) -> bool:
    """#3381: does the chain escrow record name THIS row's parties and amount?

    The on-chain escrow id is the caller-chosen ``task_id`` and every chain
    path (adopt, refund, release, expire, fail) addresses
    ``/rpc/escrow/{task_id}`` — so a row must prove the record it is about
    to act on is its own before any settle runs. Compares buyer↔requester,
    provider↔agent, amount (AIT on-chain vs units locally) and, when the
    row already recorded a lock hash, the record's ``lock_tx_hash``.

    A ``None`` record is NOT a match — callers decide what "no record"
    means (the settle submitters let the chain's own state machine answer
    the POST; the orphan sweeper treats it as not-stranded).
    """
    if not isinstance(record, dict):
        return False
    if not _addr_eq(record.get("buyer"), getattr(entry, "requester", None)):
        return False
    if not _addr_eq(record.get("provider"), getattr(entry, "agent", None)):
        return False
    try:
        recorded_amount = Decimal(str(record.get("amount")))
    except (InvalidOperation, ValueError, TypeError):
        return False
    if recorded_amount != units_to_ait(int(getattr(entry, "amount", 0) or 0)):
        return False
    local_lock = getattr(entry, "tx_hash_lock", None)
    if local_lock is not None and str(record.get("lock_tx_hash") or "") != str(local_lock):
        return False
    return True


def _verify_record_binding(client: ChainEscrowClient, task_id: str, entry: Any) -> None:
    """Refuse to settle when the chain record is a DIFFERENT escrow (#3381).

    A point-read that finds no record passes through — there is no foreign
    escrow to act on and the settle POST's own state machine answers for
    itself. A record that exists but names different parties/amount/lock
    raises ``EscrowRPCError`` so the caller's entry stays put.
    """
    try:
        record = client.get_escrow_record(task_id)
    except EscrowRPCError:
        raise
    except Exception as e:
        raise EscrowRPCError(f"escrow record probe for {task_id} failed: {e}") from e
    if record is None:
        return
    if not record_matches_entry(record, entry):
        raise EscrowRPCError(
            f"escrow record for {task_id} does not match the local row "
            f"(record buyer={record.get('buyer')} provider={record.get('provider')} "
            f"amount={record.get('amount')} lock={record.get('lock_tx_hash')}) — refusing to settle a foreign escrow (#3381)"
        )


def make_lock_submitter(
    client: ChainEscrowClient,
    task_id: str,
    lock_tx: dict[str, Any] | None,
    lock_signature: str | None,
    expected_lock_hash: str | None = None,
) -> EscrowCallback:
    """Build a ``PaymentEscrow``-compatible submitter that locks on-chain.

    Returns ``(chain_id, from, to, amount) -> tx_hash``; the escrow contract id
    is stored in the response the router can stash on the entry's metadata.

    ``expected_lock_hash`` is the lock hash the local row already recorded
    (#3381): a ``duplicate: True`` create answer is accepted ONLY when it
    returns that same hash — the chain's idempotent path skips lock-material
    verification, so an unverified duplicate would adopt a foreign escrow's
    lock onto this row. Any other duplicate is a conflict.
    """
    last_response: dict[str, Any] = {}

    def _submit(chain_id: str, from_addr: str, to_addr: str, amount: int) -> str:
        result = client.create(
            job_id=task_id,
            buyer=from_addr,
            provider=to_addr,
            amount_units=amount,
            lock_tx=lock_tx,
            lock_signature=lock_signature,
            chain_id=chain_id,
        )
        last_response.update(result)
        if result.get("duplicate"):
            returned_hash = result.get("lock_tx_hash") or result.get("tx_hash")
            if not expected_lock_hash or str(returned_hash or "") != str(expected_lock_hash):
                raise EscrowRPCError(
                    f"escrow create for {task_id} returned a duplicate lock {returned_hash} this row never recorded "
                    f"(expected {expected_lock_hash}) — refusing to adopt a foreign escrow (#3381)"
                )
        tx_hash = result.get("lock_tx_hash") or result.get("tx_hash")
        if not tx_hash:
            raise EscrowRPCError(f"escrow create for {task_id} returned no lock tx hash: {result}")
        return str(tx_hash)

    _submit.last_response = last_response  # type: ignore[attr-defined]
    return _submit


def make_release_submitter(
    client: ChainEscrowClient,
    task_id: str,
    job_tx_hash: str | None = None,
    amount_units: int | None = None,
    auto_reinvest_pct: float | None = None,
    entry: Any = None,
) -> EscrowCallback:
    """Build a submitter that releases the on-chain escrow for ``task_id``.

    Returns ``(chain_id, from, to, amount) -> tx_hash``; like
    ``make_lock_submitter`` the chain's full response is kept on
    ``last_response`` so the router can read the reinvest outcome
    (``reinvest_stake_id``/``reinvest_amount``) off it.

    ``entry`` binds the settle to the local row (#3381): the chain record
    must name the same buyer/provider/amount/lock before the release POST
    is sent, so a foreign escrow can never be settled through this row.
    """
    last_response: dict[str, Any] = {}

    def _submit(chain_id: str, from_addr: str, to_addr: str, amount: int) -> str:
        if entry is not None:
            _verify_record_binding(client, task_id, entry)
        result = client.release(
            task_id, job_tx_hash=job_tx_hash, amount_units=amount_units, auto_reinvest_pct=auto_reinvest_pct
        )
        last_response.update(result)
        if result.get("inflight"):
            # #4506: a 202 inflight payload carries the in-flight hash in
            # ``tx_hash`` — handing it back as the release hash would mark the
            # payment-escrow row terminally RELEASED during the pre-seal
            # window. Raise instead: the row stays LOCKED and the caller's
            # retry path re-drives (chain dedups to the same leg).
            inflight_hash = result.get("tx_hash")
            raise EscrowReleaseInflight(
                f"escrow release for {task_id} admitted but not sealed (inflight)",
                tx_hash=str(inflight_hash) if inflight_hash else None,
            )
        tx_hash = result.get("tx_hash") or result.get("release_tx_hash")
        if not tx_hash:
            raise EscrowRPCError(f"escrow release for {task_id} returned no tx hash")
        return str(tx_hash)

    _submit.last_response = last_response  # type: ignore[attr-defined]
    return _submit


def reconcile_rejected_lock(escrow_rpc: ChainEscrowClient | None, entry: Any, mgr: Any) -> bool:
    """Mark ``entry`` REJECTED when its lock transaction is dead on-chain (#2744).

    ``PaymentEscrow.lock`` records LOCKED on mempool admission, not on seal —
    an apply-time rejection (bad nonce, failed gate) leaves the bookkeeping
    claiming funds that never moved. This probes the chain's tx record:
    ``status == "rejected"`` flips the entry to the terminal REJECTED state
    with the reason in ``metadata["lock_rejected_reason"]``. Unknown answers
    (probe failure, still pending, confirmed) leave the entry untouched —
    only a proven rejection reconciles.

    The probe runs outside the manager lock but the verdict is applied
    through ``mgr.apply_lock_tx_probe`` — an attempt-scoped CAS (#3390): a
    concurrent transition or a replacement lock hash between probe and
    apply loses instead of letting a stale rejection clobber newer
    bookkeeping. Returns ``True`` only when the REJECTED flip committed.
    """
    if escrow_rpc is None or getattr(entry, "status", None) != EscrowStatus.LOCKED:
        return False
    tx_hash = getattr(entry, "tx_hash_lock", None)
    if not tx_hash:
        return False
    # #3453: a sealed lock tx can never be apply-rejected — stamp it once and
    # stop re-probing every sweep pass. The stamp stores the tx hash, so a
    # replacement lock attempt (new hash) probes again on its own.
    if entry.metadata.get("lock_tx_confirmed") == str(tx_hash):
        return False
    info = _settle_tx_info(escrow_rpc, tx_hash, getattr(entry, "chain_id", None))
    if _tx_sealed_forever(info):
        mgr.apply_lock_tx_probe(entry, expected_lock_tx_hash=tx_hash, sealed=True)
        return False
    # The endpoint's mempool fallback tags pending views with state="pending";
    # only a durable rejected row (no pending marker) proves the lock is dead.
    if info is None or info.get("status") != "rejected" or info.get("state") == "pending":
        return False
    reason = str(info.get("rejected_reason") or "lock transaction rejected on-chain")
    return bool(mgr.apply_lock_tx_probe(entry, expected_lock_tx_hash=tx_hash, sealed=False, reason=reason))


def _settle_tx_info(escrow_rpc: ChainEscrowClient, tx_hash: Any, chain_id: Any) -> dict[str, Any] | None:
    """Probe the settle/lock tx record once; ``None`` for no hash or a failed read."""
    if not tx_hash:
        return None
    info = escrow_rpc.transaction_status(str(tx_hash), chain_id=chain_id)
    return info if isinstance(info, dict) else None


def _settle_tx_rejected_reason(info: dict[str, Any] | None) -> str | None:
    """Return the rejection reason from a probed tx record.

    ``None`` for every non-proof: probe failure (``info is None``), still
    pending/confirmed, or a mempool-pending view (``state == "pending"``) —
    only a durable rejected row settles the question, same rule as
    ``reconcile_rejected_lock``.
    """
    if info is None or info.get("status") != "rejected" or info.get("state") == "pending":
        return None
    return str(info.get("rejected_reason") or "settlement transaction rejected on-chain")


def _tx_sealed_forever(info: dict[str, Any] | None) -> bool:
    """True only for a durably sealed tx — the same proof bar as ``lock_tx_sealed``.

    A sealed transaction can never be apply-rejected later, so once this
    answers True the reconcile question for that tx hash is settled forever
    (#3453): the caller stamps ``metadata[<leg>_tx_confirmed] = tx_hash`` and
    later passes skip the probe. A replacement attempt records a new hash and
    the stamp stops matching, so probing resumes on its own.
    """
    return (
        info is not None
        and info.get("status") == "confirmed"
        and info.get("block_height") is not None
        and info.get("state") != "pending"
    )


def reconcile_rejected_release(escrow_rpc: ChainEscrowClient | None, entry: Any, mgr: Any) -> bool:
    """Revert a RELEASED entry to LOCKED when its release tx died on-chain (#2926).

    ``PaymentEscrow.release`` records RELEASED on mempool admission, not on
    seal — an apply-time rejection leaves the bookkeeping claiming the
    provider was paid while the funds stay locked in the escrow contract,
    stranded forever (the sweeper only touches LOCKED rows). A proven
    rejection restores LOCKED — the honest pre-settle state — clears
    ``released_at``, and records ``metadata["release_rejected_reason"]`` so
    the expire sweep can refund or an operator can retry the release. The
    dead ``tx_hash_release`` is kept for audit; a later successful release
    overwrites it.

    The probe runs outside the manager lock; the verdict lands through
    ``mgr.demote_unsealed_settle`` — the #3035 attempt-scoped CAS (#3390).
    A settle cycle that replaced ``tx_hash_release`` (or moved the row off
    RELEASED) between probe and apply loses the CAS instead of letting the
    stale "old release died" verdict demote the newer attempt. Returns
    ``True`` only when the demote committed.
    """
    if escrow_rpc is None or getattr(entry, "status", None) != EscrowStatus.RELEASED:
        return False
    tx_hash = getattr(entry, "tx_hash_release", None)
    if not tx_hash:
        return False
    # #3453: skip legs already proven sealed — the stamp is the tx hash, so a
    # replacement release attempt (new hash) probes again on its own.
    if entry.metadata.get("release_tx_confirmed") == str(tx_hash):
        return False
    info = _settle_tx_info(escrow_rpc, tx_hash, getattr(entry, "chain_id", None))
    if _tx_sealed_forever(info):
        mgr.stamp_terminal(
            entry,
            {"release_tx_confirmed": str(tx_hash)},
            expected_status=EscrowStatus.RELEASED,
            expected_settle_tx_hash=tx_hash,
        )
        return False
    reason = _settle_tx_rejected_reason(info)
    if reason is None:
        return False
    return bool(
        mgr.demote_unsealed_settle(
            entry,
            expected_status=EscrowStatus.RELEASED,
            expected_settle_tx_hash=tx_hash,
            reason=reason,
            evidence={"settle_tx_hash": str(tx_hash), "rejected_reason": reason},
            metadata_updates={"release_rejected_reason": reason},
        )
    )


def reconcile_rejected_refund(escrow_rpc: ChainEscrowClient | None, entry: Any, mgr: Any) -> bool:
    """Revert a REFUNDED entry to LOCKED when its refund tx died on-chain (#2926).

    Same mempool-admission asymmetry as the release path: a proven-rejected
    refund means the buyer was never made whole and the funds remain locked.
    Restoring LOCKED hands the row back to the expire sweep (which retries
    the refund) and to operator inspection. ``metadata["refund_rejected_reason"]``
    carries the chain's reason; ``tx_hash_refund`` is kept for audit.

    Same #3390 contract as the release leg: the probe runs outside the
    manager lock and the verdict lands through
    ``mgr.demote_unsealed_settle`` — attempt-scoped, so a replacement
    refund attempt between probe and apply is never demoted by a stale
    rejection. Returns ``True`` only when the demote committed.
    """
    if escrow_rpc is None or getattr(entry, "status", None) != EscrowStatus.REFUNDED:
        return False
    tx_hash = getattr(entry, "tx_hash_refund", None)
    if not tx_hash:
        return False
    # #3453: same sealed-forever skip as the release leg.
    if entry.metadata.get("refund_tx_confirmed") == str(tx_hash):
        return False
    info = _settle_tx_info(escrow_rpc, tx_hash, getattr(entry, "chain_id", None))
    if _tx_sealed_forever(info):
        mgr.stamp_terminal(
            entry,
            {"refund_tx_confirmed": str(tx_hash)},
            expected_status=EscrowStatus.REFUNDED,
            expected_settle_tx_hash=tx_hash,
        )
        return False
    reason = _settle_tx_rejected_reason(info)
    if reason is None:
        return False
    return bool(
        mgr.demote_unsealed_settle(
            entry,
            expected_status=EscrowStatus.REFUNDED,
            expected_settle_tx_hash=tx_hash,
            reason=reason,
            evidence={"settle_tx_hash": str(tx_hash), "rejected_reason": reason},
            metadata_updates={"refund_rejected_reason": reason},
        )
    )


def lock_tx_sealed(escrow_rpc: ChainEscrowClient | None, tx_hash: Any, chain_id: Any) -> bool | None:
    """True when ``tx_hash`` is sealed on-chain, False when proven unsealed, None when unknown (#3080).

    ``PaymentEscrow.lock`` records LOCKED on mempool admission — a lock the
    buyer can still replace-by-fee evict before it seals. Work must gate on
    the sealed state, so the escrow status endpoints expose this probe and
    the provider executor refuses to start on anything less than ``True``.
    ``None`` means "could not tell" (no RPC client, no hash, probe failure):
    callers must treat it as not-sealed, never as sealed.
    """
    if escrow_rpc is None or not tx_hash:
        return None
    try:
        info = escrow_rpc.transaction_status(str(tx_hash), chain_id=chain_id)
    # a probe failure is "unknown", never "sealed"
    except Exception:  # noqa: BLE001
        logger.debug("lock_tx_sealed probe failed for %s", tx_hash, exc_info=True)
        return None
    if not isinstance(info, dict):
        return None
    # The pending mempool view carries state="pending" and no block_height;
    # only a durable confirmed row with a seal height proves the lock landed.
    return info.get("status") == "confirmed" and info.get("block_height") is not None and info.get("state") != "pending"


def make_refund_submitter(
    client: ChainEscrowClient, task_id: str, reason: str = "timeout", entry: Any = None
) -> EscrowCallback:
    """Build a submitter that refunds the on-chain escrow for ``task_id``.

    ``entry`` binds the refund to the local row (#3381): the chain record
    must name the same buyer/provider/amount/lock before the refund POST
    is sent, so a foreign escrow can never be refunded through this row.
    """

    def _submit(chain_id: str, from_addr: str, to_addr: str, amount: int) -> str:
        if entry is not None:
            _verify_record_binding(client, task_id, entry)
        tx_hash = client.refund(task_id, reason=reason)
        if not tx_hash:
            raise EscrowRPCError(f"escrow refund for {task_id} returned no tx hash")
        return tx_hash

    return _submit
