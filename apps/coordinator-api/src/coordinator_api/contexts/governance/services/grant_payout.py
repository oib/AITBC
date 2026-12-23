"""Treasury-signed on-chain payout for DAO grant disbursements (#4171).

``GrantService.disburse`` only moves DB counters; this service is the leg
that makes ``POST /v1/grants/{id}/disburse`` move real AIT: it signs a
``TRANSFER`` from the configured treasury account to the grantee's registered
wallet and waits for the transaction to seal before the caller is allowed to
mark the milestone PAID.

Configuration (all fail-closed — unset means disburse refuses, never a
silent accounting-only payout):

- ``GRANT_TREASURY_ADDRESS`` — EVM-style address of the funded treasury
  account. Validated strictly; a malformed value raises at service init.
- ``GRANT_TREASURY_PRIVATE_KEY`` — key for that account, resolved via
  ``aitbc.utils.resolve_secret`` (env or secret file). At init the derived
  address must match ``GRANT_TREASURY_ADDRESS`` or the key is dropped and
  every payout fails safe (same pattern as ``BOND_SLASH_PRIVATE_KEY``).
- ``GRANT_DISBURSE_TX_FEE`` — fee in compute-units (default 36).
- ``GRANT_DISBURSE_SEAL_WAIT_SECONDS`` / ``GRANT_DISBURSE_SEAL_POLL_SECONDS``
  — bounded seal probe (defaults 45s / 2s).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from decimal import Decimal
from typing import Any

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.exceptions import AITBCError, AmbiguousRequestError, NetworkError
from aitbc.network import AITBCHTTPClient
from aitbc.utils.chain_id import resolve_chain_id
from aitbc.utils.units import ait_to_units

from ....config import settings
from ....utils.rpc_parse import parse_account_nonce

logger = get_logger(__name__)

_MEMPOOL_PROBE_LIMIT = 100
# #4466: sealed-probe paging — sender+recipient TRANSFER history walked
# newest->oldest with the before_id cursor. A full page keeps walking; a
# short/empty page proves exhaustion; hitting the cap is "unknown".
_SEALED_SCAN_PAGE_SIZE = 100
_SEALED_SCAN_MAX_PAGES = 10
DEFAULT_TX_FEE = 36
DEFAULT_SEAL_WAIT_SECONDS = 45.0
DEFAULT_SEAL_POLL_SECONDS = 2.0

# Process-wide nonce cache, same scheme as bond_slashing: the chain nonce is
# the floor, the cached counter only ever moves forward, and a nonce refusal
# resets it so the retry re-reads chain + mempool. #5086: the cache carries
# the time its batch started — while fresh it protects the in-flight
# admitted-but-unlisted window of concurrent in-process signers, but once
# stale a downward-disagreeing read resyncs it. Without the resync a nonce
# whose tx silently died (evicted, dropped, node restart — no refusal, so
# #5054's drop never fires) keeps the cache marching above the hole forever,
# and no later payout can ever seal.
_payout_nonce: int | None = None
_payout_nonce_ts: float = 0.0
_payout_nonce_lock = asyncio.Lock()
# Generous bound on the in-flight window: the seal wait is 45s and the
# unlisted window is realistically milliseconds — 120s is far beyond either
# yet bounds a dead-cache stall to about one sweeper cycle.
_NONCE_CACHE_TTL_SECONDS = float(os.getenv("GRANT_PAYOUT_NONCE_CACHE_TTL_SECONDS", "120"))


class GrantPayoutError(RuntimeError):
    """The on-chain payout leg failed; the milestone reservation is released."""


class GrantPayoutNotConfigured(GrantPayoutError):
    """Treasury key/address is not configured — disburse must refuse."""


class GrantPayoutSubmittedUnsealed(GrantPayoutError):
    """The transfer was accepted into the mempool but did not confirm inside
    the bounded seal window. The tx hash is recorded on the milestone; the
    reservation stays DISBURSING — never release it to APPROVED, the tx may
    still land and a retry would double-pay."""

    def __init__(self, tx_hash: str) -> None:
        super().__init__(f"grant payout {tx_hash} submitted but not sealed within the wait window")
        self.tx_hash = tx_hash


class GrantPayoutAmbiguousSubmit(GrantPayoutError):
    """#4382: the submit failed *after* the request may have reached the
    node (post-send timeout/5xx — ``AmbiguousRequestError``). Whether a tx
    exists is unknown until ``reconcile_ambiguous_submit`` proves it; the
    milestone reservation must never be released on this error alone."""


def _env_evm_address(name: str) -> str:
    """Read an EVM address from the environment, strictly validated (mirrors
    bond_slashing._env_evm_address — a malformed value must fail loudly at
    the config boundary, not compare-fail silently downstream)."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return ""
    return canonical_address(raw, strict=True)


def _is_nonce_refusal(exc: Exception) -> bool:
    """The node's nonce-refusal admission texts (see bond_slashing for the
    full drift note — #5054): 'nonce slot (...) already occupied', 'stale
    nonce for sender', 'nonce too far ahead for sender'; 'invalid nonce'
    stays as a legacy match for mixed-fleet nodes."""
    s = str(exc).lower()
    return "nonce slot" in s or "invalid nonce" in s or "stale nonce" in s or "nonce too far ahead" in s


async def _drop_cached_payout_nonce() -> None:
    """#5054: release the process-wide nonce cache after a submit that
    produced no hash. The allocated nonce may never have entered the
    mempool; marching the cache forward past it opens a permanent gap —
    later payouts queue behind a nonce that never exists and never apply.
    Dropping is safe in every case: the next ``_get_nonce`` re-reads
    chain+mempool, and the mempool probe sees the tx when it WAS admitted."""
    global _payout_nonce, _payout_nonce_ts
    async with _payout_nonce_lock:
        _payout_nonce = None
        _payout_nonce_ts = 0.0


class GrantPayoutService:
    """Submit treasury-signed TRANSFER payouts for grant milestones."""

    def __init__(self) -> None:
        self.treasury_address = _env_evm_address("GRANT_TREASURY_ADDRESS")
        from aitbc.utils import resolve_secret

        self.treasury_private_key = self._validated_key(resolve_secret("GRANT_TREASURY_PRIVATE_KEY"), self.treasury_address)
        self.blockchain_rpc_url = settings.blockchain_rpc_url
        self.chain_id = resolve_chain_id()
        self.tx_fee = int(os.getenv("GRANT_DISBURSE_TX_FEE", str(DEFAULT_TX_FEE)))
        self.seal_wait_seconds = float(os.getenv("GRANT_DISBURSE_SEAL_WAIT_SECONDS", str(DEFAULT_SEAL_WAIT_SECONDS)))
        self.seal_poll_seconds = float(os.getenv("GRANT_DISBURSE_SEAL_POLL_SECONDS", str(DEFAULT_SEAL_POLL_SECONDS)))

    @property
    def configured(self) -> bool:
        return bool(self.treasury_address and self.treasury_private_key)

    @staticmethod
    def _validated_key(private_key: str, authority: str) -> str:
        """Return the key only if it controls the configured treasury address;
        a mismatched key makes every payout fail-safe and logs the mismatch."""
        if not private_key or not authority:
            return private_key
        from eth_account import Account  # function-local: keeps the coincurve/eth-keys chain out of the import graph

        try:
            derived = Account.from_key(private_key).address
        except (TypeError, ValueError) as exc:
            logger.error("GRANT_TREASURY_PRIVATE_KEY is not a valid private key: %s", exc)
            return ""
        if derived.lower() != authority.lower():
            logger.error(
                "GRANT_TREASURY_PRIVATE_KEY does not match GRANT_TREASURY_ADDRESS: derived %s, expected %s",
                derived,
                authority,
            )
            return ""
        return private_key

    # ------------------------------------------------------------------
    # Payout
    # ------------------------------------------------------------------

    async def submit_transfer(
        self,
        *,
        to_address: str,
        amount_ait: Decimal,
        grant_id: str,
        milestone_id: str,
    ) -> str:
        """Sign and submit a treasury TRANSFER; returns the tx hash.

        Raises GrantPayoutNotConfigured when the treasury is unset and
        GrantPayoutError on transport/admission failures. The tx payload
        carries grant_id/milestone_id so a lost submit response can be
        reconciled against the chain (``find_submitted_transfer``).
        """
        if not self.configured:
            raise GrantPayoutNotConfigured("grant treasury payout is not configured")
        try:
            recipient = canonical_address(to_address, strict=True)
        except (TypeError, ValueError) as exc:
            raise GrantPayoutError(f"grantee wallet address is invalid: {exc}") from exc
        units = ait_to_units(amount_ait)
        tx = self._build_transfer_tx(recipient, units, grant_id, milestone_id)
        return await self._submit_with_nonce_retry(tx)

    @staticmethod
    def _transfer_row_matches(row: Any, *, milestone_id: str, units: int) -> str | None:
        """Return the row's tx hash when it is THIS milestone's payout."""
        if not isinstance(row, dict):
            return None
        payload = row.get("payload") or {}
        if isinstance(payload, dict) and payload.get("milestone_id") == milestone_id and payload.get("amount") == units:
            return str(row.get("tx_hash") or row.get("transaction_hash") or "") or None
        return None

    @staticmethod
    def _classify_sealed_row(row: Any, *, milestone_id: str, units: int) -> tuple[str, str, int | None] | None:
        """#5204: classify a matching history row — the node keeps refused
        transactions in the same list, and matching on payload alone read a
        REJECTED payout as paid (the milestone went PAID, the applicant got
        nothing, and a paid milestone cannot be disbursed again).

        Returns ``(class, tx_hash, nonce)`` where class is:

        - ``"confirmed"`` — status confirmed AND a block height: the only
          shape that counts as paid (the auditor's exact bar);
        - ``"anomalous"`` — confirmed without a block height: never payment
          evidence, but possibly the payout mid-indexing — blocks release;
        - ``"refused"`` — any other terminal status carrying a nonce: never
          payment; may allow release once the nonce slot is provably dead.

        ``None`` — the row is not this milestone's payout at all.
        """
        if not isinstance(row, dict):
            return None
        payload = row.get("payload") or {}
        if not (isinstance(payload, dict) and payload.get("milestone_id") == milestone_id and payload.get("amount") == units):
            return None
        tx_hash = str(row.get("tx_hash") or row.get("transaction_hash") or "") or None
        if tx_hash is None:
            return None
        nonce = row.get("nonce") if isinstance(row.get("nonce"), int) else None
        if row.get("status") == "confirmed":
            if row.get("block_height") is not None:
                return ("confirmed", tx_hash, nonce)
            return ("anomalous", tx_hash, nonce)
        return ("refused", tx_hash, nonce)

    async def find_submitted_transfer(
        self,
        *,
        to_address: str,
        amount_ait: Decimal,
        milestone_id: str,
    ) -> str | None:
        """Best-effort reconcile after a lost submit response: look for a
        recent treasury TRANSFER to this recipient whose payload names this
        milestone. Returns the tx hash or None — never raises."""
        try:
            recipient = canonical_address(to_address, strict=True)
        except (TypeError, ValueError):
            return None
        units = ait_to_units(amount_ait)
        state, found = await self._sealed_transfer_state(recipient=recipient, units=units, milestone_id=milestone_id)
        return found if state == "found" else None

    async def reconcile_ambiguous_submit(
        self,
        *,
        to_address: str,
        amount_ait: Decimal,
        milestone_id: str,
    ) -> tuple[str, str | None]:
        """#4382: three-state reconcile after ``GrantPayoutAmbiguousSubmit``.

        Returns ``(state, tx_hash_or_none)`` where state is:

        - ``"sealed"`` — a matching TRANSFER is visible via ``/rpc/transactions``;
        - ``"pending"`` — a matching TRANSFER sits in the mempool unsealed;
        - ``"absent"`` — both probes answered cleanly and show no match
          (the submit provably never landed — safe to release the reservation);
        - ``"unknown"`` — at least one probe failed or returned a malformed
          body, so absence cannot be proven (keep the reservation).

        A mempool hit wins over a sealed miss: a pooled tx is the strongest
        evidence the submit reached the node.
        """
        try:
            recipient = canonical_address(to_address, strict=True)
        except (TypeError, ValueError):
            return "unknown", None
        units = ait_to_units(amount_ait)

        # #5203: mempool first, sealed second. A transfer only ever moves in
        # one direction — pooled, then sealed — so at any instant it is
        # visibly in at least one of the two probes when read in this order:
        # the earlier mempool probe catches it while it is still pooled, and
        # if it confirmed in between, the later sealed probe sees it. The old
        # order missed exactly the transfer that confirmed between the two
        # lookups — in neither answer, released as "absent", disbursed twice.
        pending_state, pending_hash = await asyncio.to_thread(
            self._pending_transfer_probe,
            recipient=recipient,
            units=units,
            milestone_id=milestone_id,
        )
        sealed_state, sealed_hash = await self._sealed_transfer_state(
            recipient=recipient, units=units, milestone_id=milestone_id
        )
        if pending_state == "found":
            return "pending", pending_hash
        if sealed_state == "found":
            return "sealed", sealed_hash
        if sealed_state == "unknown" or pending_state == "unknown":
            return "unknown", None
        # Both cleanly absent — but a node-internal visibility gap (out of
        # the pool before the sealed query indexes the block) can still hide
        # a just-confirmed transfer. Before absence is concluded and money
        # released, the confirmed lookup is repeated once (#5203's second
        # direction). Only a twice-confirmed absence releases.
        sealed2_state, sealed2_hash = await self._sealed_transfer_state(
            recipient=recipient, units=units, milestone_id=milestone_id
        )
        if sealed2_state == "found":
            return "sealed", sealed2_hash
        if sealed2_state == "unknown":
            return "unknown", None
        return "absent", None

    def _collect_page_matches(
        self,
        rows: list[Any],
        *,
        milestone_id: str,
        units: int,
        refused: list[tuple[str, int | None]],
    ) -> tuple[str | None, bool]:
        """Classify one page's rows: returns ``(confirmed_hash_or_none,
        anomalous_seen)`` and appends refused envelopes to ``refused``.
        Extracted for the complexity ratchet, behavior unchanged."""
        found: str | None = None
        anomalous = False
        for row in rows:
            classified = self._classify_sealed_row(row, milestone_id=milestone_id, units=units)
            if classified is None:
                continue
            cls, tx_hash, nonce = classified
            if cls == "confirmed" and found is None:
                found = tx_hash
            elif cls == "anomalous":
                anomalous = True
            elif cls == "refused":
                refused.append((tx_hash, nonce))
        return found, anomalous

    async def _sealed_transfer_state(self, *, recipient: str, units: int, milestone_id: str) -> tuple[str, str | None]:
        """``("found", hash)`` / ``("absent")`` / ``("unknown")`` for the sealed probe.

        #4466: the probe pages sender+recipient history with the
        ``before_id`` cursor — the old single newest-20 page read a
        milestone payout older than 20 same-recipient TRANSFERs as
        "absent", which released the reservation and let a retry
        disburse twice. A short/empty page proves the history is
        exhausted; hitting the page cap is "unknown", never "absent".
        """
        client = AITBCHTTPClient(timeout=5.0)
        before_id: int | None = None
        refused: list[tuple[str, int | None]] = []
        anomalous_seen = False
        history_exhausted = False
        for _ in range(_SEALED_SCAN_MAX_PAGES):
            params: dict[str, Any] = {
                "transaction_type": "TRANSFER",
                "sender": self.treasury_address,
                "recipient": recipient,
                "limit": str(_SEALED_SCAN_PAGE_SIZE),
                "chain_id": self.chain_id,
            }
            if before_id is not None:
                params["before_id"] = str(before_id)
            try:
                rows = client.get_json(f"{self.blockchain_rpc_url}/rpc/transactions", params=params)
            except (AITBCError, TypeError, ValueError) as exc:
                logger.warning("Grant payout sealed reconcile probe failed: %s", exc)
                return "unknown", None
            if not isinstance(rows, list):
                return "unknown", None
            found, page_anomalous = self._collect_page_matches(rows, milestone_id=milestone_id, units=units, refused=refused)
            if found is not None:
                return "found", found
            anomalous_seen = anomalous_seen or page_anomalous
            if len(rows) < _SEALED_SCAN_PAGE_SIZE:
                history_exhausted = True
                break
            ids = [tid for r in rows if isinstance(r, dict) and isinstance((tid := r.get("transaction_id")), int)]
            if not ids:
                # A full page we cannot cursor past can never prove the
                # payout absent — older history may hold it.
                return "unknown", None
            before_id = min(ids)
        if not history_exhausted:
            # Every page was full and the cap stopped the walk — absence is
            # unproven, so the reservation must be kept.
            return "unknown", None
        return await self._exhausted_scan_outcome(refused, anomalous_seen=anomalous_seen, recipient=recipient)

    async def _exhausted_scan_outcome(
        self,
        refused: list[tuple[str, int | None]],
        *,
        anomalous_seen: bool,
        recipient: str,
    ) -> tuple[str, str | None]:
        """What a fully-paged scan with no confirmed match means — extracted
        for the complexity ratchet, behavior unchanged."""
        if anomalous_seen:
            # A confirmed-but-heightless row may be the payout mid-indexing
            # — never release on it, never paid either.
            return "unknown", None
        if refused:
            return await self._refused_payout_outcome(refused, recipient=recipient)
        return "absent", None

    async def _refused_payout_outcome(
        self, refused: list[tuple[str, int | None]], *, recipient: str
    ) -> tuple[str, str | None]:
        """#5204: the scan found only refused rows for the milestone. Release
        is safe exactly when every refused envelope's nonce slot is provably
        dead — a DIFFERENT confirmed treasury transfer occupies the same
        nonce. That witness is monotonic (once sealed it never un-seals), so
        it is race-free; the auditor's "once its nonce is used up". While any
        slot is unresolved the reservation stays, because a content-identical
        resubmission can still flip the row to confirmed (#2745) — releasing
        there is the double payment.
        """
        for tx_hash, nonce in refused:
            if nonce is None:
                # A refused row without a readable nonce can never be
                # proven dead — the reservation stays.
                return "unknown", None
            occupied = await self._nonce_slot_occupied_by_other(nonce, exclude_hash=tx_hash)
            if occupied is not True:
                return "unknown", None
        return "absent", None

    async def _nonce_slot_occupied_by_other(self, nonce: int, *, exclude_hash: str) -> bool | None:
        """True — a confirmed treasury TRANSFER at exactly ``nonce`` with a
        different hash is visible (the slot is dead for the excluded
        envelope). False — the sender history is exhausted with no such
        occupant. None — the scan could not prove either (probe failure,
        uncursorable page, cap hit).
        """
        client = AITBCHTTPClient(timeout=5.0)
        before_id: int | None = None
        for _ in range(_SEALED_SCAN_MAX_PAGES):
            params: dict[str, Any] = {
                "transaction_type": "TRANSFER",
                "sender": self.treasury_address,
                "limit": str(_SEALED_SCAN_PAGE_SIZE),
                "chain_id": self.chain_id,
            }
            if before_id is not None:
                params["before_id"] = str(before_id)
            try:
                rows = client.get_json(f"{self.blockchain_rpc_url}/rpc/transactions", params=params)
            except (AITBCError, TypeError, ValueError) as exc:
                logger.warning("Grant payout nonce-witness probe failed: %s", exc)
                return None
            if not isinstance(rows, list):
                return None
            for row in rows:
                if not isinstance(row, dict):
                    continue
                row_hash = str(row.get("tx_hash") or row.get("transaction_hash") or "")
                if (
                    row.get("status") == "confirmed"
                    and row.get("block_height") is not None
                    and row.get("nonce") == nonce
                    and row_hash
                    and row_hash != exclude_hash
                ):
                    return True
            if len(rows) < _SEALED_SCAN_PAGE_SIZE:
                return False
            ids = [tid for r in rows if isinstance(r, dict) and isinstance((tid := r.get("transaction_id")), int)]
            if not ids:
                return None
            before_id = min(ids)
        return None

    def _pending_transfer_probe(self, *, recipient: str, units: int, milestone_id: str) -> tuple[str, str | None]:
        """``("found", hash_or_none)`` / ``("absent")`` / ``("unknown")`` for
        the mempool probe. Mirrors ``_mempool_shows_pending_slash``: a probe
        failure is 'unknown', never 'absent'."""
        try:
            client = AITBCHTTPClient(timeout=5.0)
            row = client.get(
                f"{self.blockchain_rpc_url}/rpc/mempool",
                params={
                    "chain_id": self.chain_id,
                    "limit": _MEMPOOL_PROBE_LIMIT,
                    "sender": self.treasury_address,
                },
            )
        except (AITBCError, AttributeError, TypeError, ValueError) as exc:
            logger.warning("Grant payout mempool reconcile probe failed: %s", exc)
            return "unknown", None
        transactions = row.get("transactions") if isinstance(row, dict) else None
        if not isinstance(transactions, list):
            return "unknown", None
        for tx in transactions:
            if not isinstance(tx, dict) or tx.get("type") != "TRANSFER":
                continue
            sender = str(tx.get("from") or tx.get("sender") or "").lower()
            if sender != self.treasury_address.lower():
                continue
            payload = tx.get("payload") or {}
            if not isinstance(payload, dict):
                continue
            if payload.get("milestone_id") != milestone_id or payload.get("amount") != units:
                continue
            tx_hash = tx.get("tx_hash") or tx.get("transaction_hash") or tx.get("hash")
            return "found", str(tx_hash) if tx_hash else None
        # #4562: presence needed no completeness — a visible matching entry
        # proves itself wherever the window cut off. Absence does: the node
        # evicts sealed entries AFTER its limit slice, so a truncated raw
        # window can shrink below the cap post-eviction and read as a
        # complete short page. Only the pre-eviction metadata (#4553) proves
        # completeness: raw_window_truncated=False. True or missing (older
        # node) is unknown — 'absent' here would release the reservation
        # and a re-disburse would pay twice (#4425).
        if row.get("raw_window_truncated") is not False:
            return "unknown", None
        return "absent", None

    async def wait_for_seal(self, tx_hash: str) -> bool:
        """Poll ``GET /rpc/transaction/{hash}`` until the tx is confirmed in a
        block (same bar as the payments escrow seal probe: status confirmed +
        non-null block_height). Probe failures count as unsealed — bounded by
        ``seal_wait_seconds``."""
        client = AITBCHTTPClient(timeout=5.0)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.seal_wait_seconds
        while True:
            try:
                row = client.get(f"{self.blockchain_rpc_url}/rpc/transaction/{tx_hash}?chain_id={self.chain_id}")
            except (AITBCError, TypeError, ValueError) as exc:
                logger.warning("Grant payout seal probe failed for %s: %s", tx_hash, exc)
                row = None
            if isinstance(row, dict) and row.get("status") == "confirmed" and row.get("block_height") is not None:
                return True
            if loop.time() >= deadline:
                logger.warning("Grant payout %s did not seal within %.0fs", tx_hash, self.seal_wait_seconds)
                return False
            await asyncio.sleep(self.seal_poll_seconds)

    # ------------------------------------------------------------------
    # Signing / nonce / submit — mirrors bond_slashing.py
    # ------------------------------------------------------------------

    def _build_transfer_tx(self, recipient: str, units: int, grant_id: str, milestone_id: str) -> dict[str, Any]:
        return {
            "from": self.treasury_address,
            "to": recipient,
            "amount": units,
            "fee": self.tx_fee,
            "nonce": 0,
            "type": "TRANSFER",
            "chain_id": self.chain_id,
            "payload": {
                "to": recipient,
                "amount": units,
                "grant_id": grant_id,
                "milestone_id": milestone_id,
            },
        }

    async def _submit_with_nonce_retry(self, tx: dict[str, Any]) -> str:
        last_exc: Exception | None = None
        for attempt in (0, 1):
            tx["nonce"] = await self._get_nonce(self.treasury_address)
            signed = self._sign_tx(tx)
            try:
                return await self._submit_tx(tx, signed)
            except AmbiguousRequestError as exc:
                # Post-send failure: the tx may have been admitted — do not
                # retry and do not let the caller release the reservation.
                # #5054: drop the cached nonce either way — the mempool probe
                # sees the tx on the re-read when it was admitted, and the
                # cache must not march past a phantom slot when it was not.
                await _drop_cached_payout_nonce()
                raise GrantPayoutAmbiguousSubmit(f"grant payout submit outcome unknown: {exc}") from exc
            except NetworkError as exc:
                last_exc = exc
                if not _is_nonce_refusal(exc):
                    # #5054: a definitive refusal consumed no chain slot —
                    # drop the cached nonce so the next submit re-reads
                    # chain+mempool instead of signing past the gap.
                    await _drop_cached_payout_nonce()
                    raise GrantPayoutError(f"grant payout submit failed: {exc}") from exc
                if attempt == 1:
                    raise GrantPayoutError(f"grant payout refused on nonce twice: {exc}") from exc
                logger.warning("Grant payout nonce %s refused; re-reading chain+mempool and retrying once", tx["nonce"])
                await _drop_cached_payout_nonce()
            except GrantPayoutError:
                # #5054: the hashless/success=False refusals raised inside
                # _submit_tx never produced a hash — same cache drop.
                await _drop_cached_payout_nonce()
                raise
        raise GrantPayoutError(f"grant payout submit failed: {last_exc}")

    def _sign_tx(self, tx: dict[str, Any]) -> str:
        from aitbc.crypto.crypto import sign_transaction_hash
        from eth_utils import keccak

        tx_for_sign = {k: v for k, v in tx.items() if k != "signature"}
        canonical = json.dumps(tx_for_sign, sort_keys=True, separators=(",", ":")).encode()
        signing_hash = "0x" + keccak(canonical).hex()
        return sign_transaction_hash(signing_hash, self.treasury_private_key)

    async def _submit_tx(self, tx: dict[str, Any], signature: str) -> str:
        client = AITBCHTTPClient(timeout=10.0)
        body = {**tx, "signature": signature}
        result = await asyncio.to_thread(client.post, f"{self.blockchain_rpc_url}/rpc/transaction", json=body)
        if not isinstance(result, dict) or result.get("success") is False:
            raise GrantPayoutError(f"grant payout submit rejected: {result}")
        tx_hash = result.get("transaction_hash") or result.get("tx_hash")
        if not tx_hash:
            # A 200 without a hash is the same post-send ambiguity as a
            # transport failure — the tx may have been admitted. Route it
            # through the reconcile path, never release the reservation.
            raise GrantPayoutAmbiguousSubmit(f"grant payout submit returned no transaction hash: {result}")
        return str(tx_hash)

    async def _get_nonce(self, address: str) -> int:
        global _payout_nonce, _payout_nonce_ts
        chain_nonce: int | None = None
        try:
            client = AITBCHTTPClient(timeout=5.0)
            row = await asyncio.to_thread(client.get, f"{self.blockchain_rpc_url}/rpc/account/{address}")
            chain_nonce = parse_account_nonce(row)
        except (AITBCError, TypeError, ValueError) as exc:
            logger.warning("Failed to fetch grant treasury nonce for %s: %s", address, exc)

        # #5136: the probe walks up from the sealed floor — a hole before
        # the first waiting entry is the usual case and the only slot
        # that can land.
        pending = await asyncio.to_thread(self._pending_mempool_nonce, address, chain_nonce)
        if pending is not None:
            chain_nonce = pending if chain_nonce is None else max(chain_nonce, pending)

        if chain_nonce is None:
            raise GrantPayoutError(
                f"could not establish grant treasury nonce for {address}: "
                "account nonce read and mempool probe both unavailable"
            )

        async with _payout_nonce_lock:
            now = time.monotonic()
            if _payout_nonce is None or chain_nonce > _payout_nonce:
                _payout_nonce = chain_nonce
                _payout_nonce_ts = now
            elif now - _payout_nonce_ts < _NONCE_CACHE_TTL_SECONDS:
                # In-flight window: the read cannot see the just-signed batch
                # yet — march forward or concurrent signers collide on a slot.
                _payout_nonce += 1
            else:
                # #5086: stale cache — the entries accounting for its lead are
                # neither sealed (the read would have advanced) nor visible.
                # They are dead; the hole the read reports is the only slot
                # that can land. Resync downward and start a fresh window.
                _payout_nonce = chain_nonce
                _payout_nonce_ts = now
            return _payout_nonce

    def _pending_mempool_nonce(self, sender: str, floor: int | None = None) -> int | None:
        """Lowest gap in the treasury's pending-mempool nonce range (#5084);
        None when the probe fails or nothing is pending (caller degrades to
        the sealed nonce)."""
        try:
            client = AITBCHTTPClient(timeout=5.0)
            row = client.get(
                f"{self.blockchain_rpc_url}/rpc/mempool",
                params={
                    "chain_id": self.chain_id,
                    "limit": _MEMPOOL_PROBE_LIMIT,
                    "sender": sender,
                },
            )
        except (AITBCError, AttributeError, TypeError, ValueError) as exc:
            logger.warning("Grant payout mempool nonce probe failed for %s: %s", sender, exc)
            return None
        transactions = row.get("transactions") if isinstance(row, dict) else None
        # #4562: completeness comes from the pre-eviction metadata, not the
        # post-eviction page length — a raw window truncated at the cap can
        # shrink below it after sealed-entry eviction. raw_window_truncated
        # other than exactly False (truncated, or missing on older nodes)
        # degrades to the sealed floor like a probe failure rather than
        # signing into an occupied slot.
        if not isinstance(transactions, list) or row.get("raw_window_truncated") is not False:
            return None
        pending = [
            tx["nonce"]
            for tx in transactions
            if isinstance(tx, dict)
            and str(tx.get("from") or tx.get("sender") or "").lower() == sender.lower()
            and isinstance(tx.get("nonce"), int)
            and not isinstance(tx.get("nonce"), bool)
        ]
        if not pending:
            return None
        # #5084/#5136: the first free slot walking up from the sealed
        # account nonce, not from the lowest waiting one — a hole before
        # the first waiting entry is the usual case and the only slot that
        # can land. Without a floor (the account read failed) the lowest
        # waiting nonce is the best available start.
        from aitbc.crypto.nonce_selection import first_free_nonce

        start = floor if floor is not None else min(pending)
        return first_free_nonce(start, pending)
