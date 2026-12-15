"""Cross-chain bridge transfer — Lock admission gates and ``initiate_transfer`` (mempool + pre-registered lock)."""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime
from typing import Any


from aitbc.utils.env import is_production
from sqlmodel import col, func, select

from ..chain_isolation_metrics import record_bridge_request_chain_mismatch
from ..config import settings
from ..logger import get_logger
from ..models import Account, Block, CrossChainTransfer, Transaction
from ..state.state_transition import block_scoped_preregistered_for_next_block, get_block_version_for_height
from ..state.bridge_credit import (
    BRIDGE_SIGNATURE_FIELD,
    bridge_credit_private_key,
    sign_bridge_credit,
    sign_bridge_lock,
)
from .bridge_base import BridgeBase
from .bridge_types import BRIDGE_LOCKS_PAUSED_DETAIL, BridgeLocksPausedError, BridgeStatus, BridgeTransfer

logger = get_logger(__name__)

# First block version whose apply rejects a BRIDGE_LOCK without a valid
# ``bridge_signature`` (the v9 authorization policy, state/v9_policy.py).
# Below it the signature check runs in shadow mode and unsigned locks still
# seal, so the key-less dev carve-out in ``_enforce_signing_key`` stays valid
# only while the next block resolves below this version.
BRIDGE_SIGNATURE_REQUIRED_VERSION = 9


def _local_mempool_reaches_producer(source_chain: str) -> bool:
    """True when a BRIDGE_LOCK queued on this process's mempool can reach a producer.

    The lock bypasses REST peer fan-out — its authority signature lives in
    ``bridge_signature``, which the gossip admission policy does not accept —
    so it seals only when the block producer reads this same mempool store:
    either a shared ``DatabaseMempool`` backend, or this process itself
    producing blocks for ``source_chain``. Any other combination debits the
    sender and strands the lock ``pending`` forever (#4034).
    """
    from ..mempool import DatabaseMempool, get_mempool, mempool_store_is_process_local

    pool = get_mempool()
    # #4053: a DatabaseMempool only counts as producer-reachable when its
    # store can actually be shared — sqlite :memory: is per-process, so the
    # lock would strand exactly like the in-memory case.
    if isinstance(pool, DatabaseMempool) and not mempool_store_is_process_local(pool):
        return True
    enabled = bool(getattr(settings, "enable_block_production", True))
    # Mirror app.py's effective-production override: the rpc unit disables
    # production via ENABLE_BLOCK_PRODUCTION while still listing the chain in
    # BLOCK_PRODUCTION_CHAINS, so the raw chain list alone is not proof this
    # process produces.
    for name in ("AITBC_FORCE_ENABLE_BLOCK_PRODUCTION", "ENABLE_BLOCK_PRODUCTION"):
        raw = os.getenv(name)
        if raw is not None:
            enabled = raw.strip().lower() in {"1", "true", "yes", "on"}
            break
    if not enabled:
        return False
    local_chains = [c.strip() for c in (getattr(settings, "block_production_chains", "") or "").split(",") if c.strip()]
    return not local_chains or source_chain in local_chains


def _bridge_supported_targets() -> list[str]:
    """Chain ids the bridge serves (``bridge_supported_chains``); [] when unset.

    An empty list means unconfigured — dev/test topologies may lock to any
    target. Once the operator sets the list every lock target must be on it.
    """
    return [c.strip() for c in (getattr(settings, "bridge_supported_chains", "") or "").split(",") if c.strip()]


def _enforce_supported_target(target_chain: str) -> None:
    """#4622: refuse lock targets the bridge does not serve.

    The same gate ``_lock_transfer`` applies on ``/swap`` and
    ``/cross-chain/bridge``. ``/bridge/lock`` reached ``initiate_transfer``
    without it, so a lock to a nonexistent or unserved target was admitted:
    nothing seals a ``BRIDGE_LOCK`` for it, the record stayed ``pending``
    forever while the sender was debited, and unlock refused because the
    lock never sealed.
    """
    supported_targets = _bridge_supported_targets()
    if supported_targets and target_chain not in supported_targets:
        raise ValueError(f"Target chain '{target_chain}' not in bridge_supported_chains (allowed: {supported_targets})")


class BridgeTransferIntakeMixin(BridgeBase):
    """Lock admission gates and ``initiate_transfer``."""

    # Protocol base declares the attributes the concrete CrossChainBridge sets.

    BRIDGE_FEE_BASIS_POINTS = 10

    def _enforce_lock_cap(self, amount: int) -> None:
        """Per-lock cap gate for ``initiate_transfer``.

        Fail-closed (BR-3): when locks are enabled and
        ``bridge_max_lock_amount`` is unset or 0 on a production node
        (``ENVIRONMENT``/``APP_ENV``/``NODE_ENV``), the lock is refused with
        an explicit error and a clear log line — an uncapped production node
        can never lock by accident. Development and test environments keep
        the historical "0 = unlimited" behaviour. With a positive cap the
        over-cap lock is refused in every environment.
        """
        max_amount = getattr(settings, "bridge_max_lock_amount", 0)
        if not max_amount:
            if is_production():
                logger.error(
                    "bridge lock refused: BRIDGE_MAX_LOCK_AMOUNT is unset or 0 "
                    "while locks are enabled in production (fail-closed)"
                )
                raise ValueError(
                    "Bridge locks refused: BRIDGE_MAX_LOCK_AMOUNT is unset or 0; "
                    "production nodes must set an explicit per-lock cap"
                )
            return
        if amount > max_amount:
            raise ValueError(f"Amount {amount} exceeds bridge max lock amount {max_amount}")

    def _enforce_signing_key(self, source_chain: str) -> None:
        """BRIDGE-INTAKE-KEY-1 (#675): admission gate on the release-signing key.

        A lock admitted on a host whose process cannot sign emits a
        signature-less ``BRIDGE_LOCK`` that drains-and-skips at apply
        (v9+) and can never sign the ``BRIDGE_RELEASE`` credit
        (v5+) — the Lock-A/Lock-B incidents: the intake looks accepted
        and the transfer silently stalls at release time. Check the key
        *before* any funds move: warn loudly everywhere, refuse the lock
        outright in production (same fail-closed posture as
        ``_enforce_lock_cap`` — a misdirected production intake must fail
        fast instead of vanishing) and on any chain whose next block
        enforces ``bridge_signature`` (v9+ — #4037: an unsigned lock there
        is rejected at apply every time, so admitting it only strands the
        transfer ``pending``). Development/test environments keep the
        warn-and-proceed behaviour only while the next block still runs
        pre-signature rules, so key-less single-node setups keep working
        below the signature heights.

        When an authority is configured (``bridge_release_authority`` /
        ``BRIDGE_RELEASE_AUTHORITY``, falling back to the escrow
        settlement address), the configured key must also derive to that
        address — a wrong key fails validation identically to a missing
        one.
        """
        key = bridge_credit_private_key()
        if key:
            from aitbc.crypto.signature_recovery import canonical_address

            from ..state.bridge_credit import bridge_release_authority_env

            authority = bridge_release_authority_env()
            if authority:
                try:
                    from aitbc.crypto.crypto import derive_ethereum_address

                    derived = canonical_address(derive_ethereum_address(key))
                except (ImportError, ValueError, TypeError, AttributeError) as e:
                    logger.warning(
                        "bridge lock on %s: could not derive address from the configured release signing key (%s); "
                        "the BRIDGE_LOCK/BRIDGE_RELEASE signatures may fail validation",
                        source_chain,
                        e,
                    )
                    return
                if derived != authority:
                    msg = (
                        f"bridge lock refused on {source_chain}: the configured release signing key derives to "
                        f"{derived}, not the bridge release authority {authority} "
                        "(BRIDGE_RELEASE_PRIVATE_KEY/ESCROW_RELEASE_PRIVATE_KEY mismatch); "
                        "locks admitted here would fail signature validation downstream"
                    )
                    if is_production() or self._bridge_signature_mandatory(source_chain):
                        logger.error(msg)
                        raise ValueError(msg)
                    logger.warning("%s — proceeding anyway (non-production, pre-signature rules)", msg)
            return
        msg = (
            f"bridge lock on {source_chain}: this process holds no bridge release signing key "
            "(BRIDGE_RELEASE_PRIVATE_KEY/ESCROW_RELEASE_PRIVATE_KEY); the BRIDGE_LOCK is emitted "
            "unsigned and the release credit can never be signed — the transfer will drain-and-skip "
            "at apply and stall at release time"
        )
        if is_production() or self._bridge_signature_mandatory(source_chain):
            logger.error("%s — refusing the lock (fail-closed)", msg)
            raise ValueError(
                "Bridge locks refused: no release signing key configured "
                "(BRIDGE_RELEASE_PRIVATE_KEY/ESCROW_RELEASE_PRIVATE_KEY); "
                "this node cannot sign the release for admitted locks"
            )
        logger.warning("%s — proceeding anyway (non-production, pre-signature rules)", msg)

    def _bridge_signature_mandatory(self, source_chain: str) -> bool:
        """True when the next block on ``source_chain`` enforces ``bridge_signature``.

        Resolves the version of the block at ``head + 1`` — the block that
        would seal an admitted lock — mirroring
        ``block_scoped_preregistered_for_next_block``. At v9+ apply rejects
        an unsigned or wrongly-signed ``BRIDGE_LOCK`` deterministically, so
        the lock is dead on arrival regardless of environment (#4037). Below
        v9 the signature check is shadow-mode and the lock still seals.
        """
        with self._session_for(source_chain) as session:
            head = session.exec(select(func.max(Block.height)).where(col(Block.chain_id) == source_chain)).first()
        return get_block_version_for_height((head or 0) + 1) >= BRIDGE_SIGNATURE_REQUIRED_VERSION

    def _sign_bridge_credit(
        self,
        credit: dict[str, Any],
        tx_hash: str,
        payload: dict[str, Any] | None = None,
        target_chain: str | None = None,
    ) -> None:
        """Attach the bridge authority signature to an issued credit (in place).

        Pre-registered ``Transaction`` rows keep it inside ``payload`` (the row
        has no signature column); flat mempool dicts carry it at top level.
        Consensus verifies it against the ``bridge_release_authority`` chain
        parameter from v5 — a credit issued with no signing key configured
        still records, but will be rejected once v5 is active.
        """
        key = bridge_credit_private_key(target_chain)
        if not key:
            logger.warning(
                "bridge credit issued without a signing key (BRIDGE_RELEASE_PRIVATE_KEY/ESCROW_RELEASE_PRIVATE_KEY); "
                "it will fail v5+ validation"
            )
            return
        signature = sign_bridge_credit(credit, tx_hash, key)
        if payload is not None:
            payload[BRIDGE_SIGNATURE_FIELD] = signature
        else:
            credit[BRIDGE_SIGNATURE_FIELD] = signature

    @staticmethod
    def _next_lock_nonce(source_chain: str, sender: str, sealed_nonce: int) -> int:
        """Pending-aware nonce floor for bridge locks (#2414).

        ``sender_account.nonce`` only reflects sealed state; locks already
        sitting in this node's mempool still claim their nonce. Reusing the
        sealed value gives every rapid swap/bridge the same nonce — at v27+
        the ``bridge_signature`` binds that nonce, so all but the first can
        never seal and stall the proposer's slot. The floor is the smallest
        nonce at or above ``sealed_nonce`` not already claimed by a pending
        entry for this sender; stale entries below the sealed nonce are
        ignored (they are dead regardless).
        """
        try:
            from ..mempool import _tx_nonce, _tx_sender, get_mempool

            pending = get_mempool().get_pending_transactions(source_chain, limit=10000)
        # the floor is best-effort; the sealed nonce remains the baseline
        except Exception:  # noqa: BLE001
            return sealed_nonce
        claimed = {
            nonce
            for entry in pending
            if _tx_sender(entry) == sender.lower() and (nonce := _tx_nonce(entry)) is not None and nonce >= sealed_nonce
        }
        nonce = sealed_nonce
        while nonce in claimed:
            nonce += 1
        return nonce

    def _maybe_debit_lock_account(
        self, session: Any, sender_account: Account, total_deduction: int, block_scoped: bool
    ) -> None:
        """Debit the sender for amount+fee on the pre-block-scoped path."""
        if not block_scoped:
            sender_account.balance -= total_deduction
            sender_account.nonce += 1
            session.add(sender_account)

    def _maybe_preregister_lock_tx(
        self,
        session: Any,
        *,
        source_chain: str,
        transfer_id: str,
        sender: str,
        recipient: str,
        target_chain: str,
        amount: int,
        fee: int,
        asset: str,
        lock_nonce: int,
        timestamp: datetime,
        lock_body: dict[str, Any],
        block_scoped: bool,
    ) -> None:
        """Pre-register the confirmed BRIDGE_LOCK row on the non-block-scoped path."""
        if block_scoped:
            return
        lock_tx = Transaction(
            chain_id=source_chain,
            tx_hash=transfer_id,
            sender=sender,
            recipient="bridge_lock",
            payload={
                "type": "BRIDGE_LOCK",
                "transfer_id": transfer_id,
                "target_chain": target_chain,
                "target_recipient": recipient,
                "amount": amount,
                "fee": fee,
                "asset": asset,
                **({BRIDGE_SIGNATURE_FIELD: lock_body[BRIDGE_SIGNATURE_FIELD]} if BRIDGE_SIGNATURE_FIELD in lock_body else {}),
            },
            value=amount,
            fee=fee,
            nonce=lock_nonce,
            timestamp=timestamp,
            block_height=None,
            status="confirmed",
            type="BRIDGE_LOCK",
        )
        session.add(lock_tx)

    def initiate_transfer(
        self,
        source_chain: str,
        target_chain: str,
        sender: str,
        recipient: str,
        amount: int,
        asset: str = "native",
        release_amount: int | None = None,
    ) -> BridgeTransfer:
        """
        Initiate a cross-chain transfer.

        Step 1: Lock funds on source chain

        ``release_amount`` optionally overrides the amount credited on the
        target chain (GAP-47 cross-chain swaps quote a converted amount).
        ``None`` releases the locked amount — the plain bridge behavior.
        """
        # Pause gate — the single chokepoint every lock request funnels
        # through (/bridge/lock, /swap, /cross-chain/bridge). Raising here
        # rather than only in the routes
        # covers internal callers too: while paused no new BRIDGE_LOCK
        # envelope is signed, so no valid lock can reach the mempool —
        # nothing downstream needs to refuse it for the pause to hold.
        if getattr(settings, "bridge_locks_paused", False):
            raise BridgeLocksPausedError(BRIDGE_LOCKS_PAUSED_DETAIL)
        if source_chain == target_chain:
            raise ValueError("Source and target chain must be different")
        _enforce_supported_target(target_chain)
        if release_amount is not None and release_amount < 0:
            raise ValueError("release_amount must be non-negative")

        self._enforce_lock_cap(amount)

        # BRIDGE-INTAKE-KEY-1 (#675): refuse/warn before any funds move when
        # this process cannot sign the lock (v9) or the release credit (v5).
        self._enforce_signing_key(source_chain)

        # v0.24.1: bridge locks must be initiated on the node that produces
        # the source chain. Initiating a lock on a follower would update the
        # local follower DB, which is then overwritten by the next state sync
        # from the producer, producing state-root mismatches and unlocked
        # source funds.  Single-node tests do not set a default peer, so the
        # guard is skipped when there is no upstream RPC to follow.
        has_peer = bool(getattr(settings, "default_peer_rpc_url", None))
        if has_peer:
            local_chains = [
                c.strip() for c in (getattr(settings, "block_production_chains", "") or "").split(",") if c.strip()
            ]
            if source_chain not in local_chains:
                # #4757: the request's source chain does not match the chains
                # this node produces — a misrouted lock (it belongs on the
                # source-chain producer). This is the bridge request-validation
                # boundary every lock route funnels through, so the mismatch
                # counter finally has an honest emitter for the
                # BridgeRequestChainMismatch alert.
                record_bridge_request_chain_mismatch(
                    source_chain=source_chain,
                    target_chain=target_chain,
                    node=settings.chain_id,
                )
                raise ValueError(
                    f"Source chain {source_chain} is not produced by this node; initiate the lock on the source chain producer"
                )

        # #4034: the lock bypasses peer fan-out, so it only seals when this
        # process's mempool store is reachable by a producer — a shared
        # database backend, or this process producing the source chain.
        # Otherwise the sender is debited and the lock strands ``pending``.
        if not _local_mempool_reaches_producer(source_chain):
            raise ValueError(
                f"Bridge lock for {source_chain} cannot reach a block producer from this process "
                "(per-process mempool and block production disabled); set MEMPOOL_BACKEND=database "
                "with a MEMPOOL_DB_URL shared with the producer, or submit on the producing node"
            )

        transfer_id = self._generate_transfer_id(source_chain, target_chain, sender, recipient, amount, int(time.time()))
        with self._session_for(source_chain) as session:
            sender_account = session.get(Account, (source_chain, sender))
            if not sender_account:
                raise ValueError(f"Sender account not found: {sender}")
            fee = amount * self.BRIDGE_FEE_BASIS_POINTS // 10000
            total_deduction = amount + fee
            if sender_account.balance < total_deduction:
                raise ValueError(f"Insufficient balance: {sender_account.balance} < {total_deduction}")
            lock_nonce = self._next_lock_nonce(source_chain, sender, sender_account.nonce)
            block_scoped = block_scoped_preregistered_for_next_block(session, source_chain)
            self._maybe_debit_lock_account(session, sender_account, total_deduction, block_scoped)

            # v0.7.3: put the bridge lock in the mempool so the next block
            # produced by this node will include it and anchor the event in a
            # real block header.
            from ..mempool import get_mempool

            timestamp = datetime.now(UTC)
            # v9: the lock carries the bridge authority's signature over its
            # semantic fields (state/bridge_credit.py) — a forged lock was a
            # theft of the target-chain credit. `chain_id` travels inside the
            # body because the signed message binds source_chain from it; the
            # pre-registered row's chain_id column produces the same field.
            lock_body = {
                "from": sender,
                "to": "bridge_lock",
                "amount": amount,
                "fee": fee,
                "type": "BRIDGE_LOCK",
                "transfer_id": transfer_id,
                "target_chain": target_chain,
                "target_recipient": recipient,
                "asset": asset,
                "nonce": lock_nonce,
                "chain_id": source_chain,
                "timestamp": timestamp.isoformat(),
            }
            lock_key = bridge_credit_private_key()
            if lock_key:
                lock_body[BRIDGE_SIGNATURE_FIELD] = sign_bridge_lock(lock_body, transfer_id, lock_key)
            else:
                logger.warning(
                    "BRIDGE_LOCK issued without a signing key (BRIDGE_RELEASE_PRIVATE_KEY/ESCROW_RELEASE_PRIVATE_KEY); "
                    "it will fail v9+ validation"
                )
            mempool = get_mempool()
            mempool.add(
                lock_body,
                chain_id=source_chain,
                tx_hash=transfer_id,
            )

            self._maybe_preregister_lock_tx(
                session,
                source_chain=source_chain,
                transfer_id=transfer_id,
                sender=sender,
                recipient=recipient,
                target_chain=target_chain,
                amount=amount,
                fee=fee,
                asset=asset,
                lock_nonce=lock_nonce,
                timestamp=timestamp,
                lock_body=lock_body,
                block_scoped=block_scoped,
            )
            # #2458: one lock_time for the DB row and the in-memory transfer —
            # two now() calls produced divergent status reads (locked vs
            # pending with different timestamps) depending on which store
            # answered. Reuse the signed lock timestamp so all three agree.
            transfer_record = CrossChainTransfer(
                transfer_id=transfer_id,
                source_chain=source_chain,
                target_chain=target_chain,
                sender=sender,
                recipient=recipient,
                amount=amount,
                asset=asset,
                status="pending",
                source_tx_hash=transfer_id,
                lock_time=timestamp,
                release_amount=release_amount,
            )
            session.add(transfer_record)
            session.commit()
            # #696: write-through register with the shared ledger service —
            # fire-and-log; a ledger outage never fails the lock and the
            # local row remains the fallback cache.
            self._ledger_register(transfer_record)
            transfer = BridgeTransfer(
                transfer_id=transfer_id,
                source_chain=source_chain,
                target_chain=target_chain,
                sender=sender,
                recipient=recipient,
                amount=amount,
                asset=asset,
                status=BridgeStatus.locked,
                source_tx_hash=transfer_id,
                target_tx_hash=None,
                lock_time=timestamp,
                confirm_time=None,
                proof=None,
            )
            self._pending_transfers[transfer_id] = transfer
            logger.info(
                "Bridge transfer initiated: %s... %s from %s to %s", transfer_id[:16], amount, source_chain, target_chain
            )
            return transfer
