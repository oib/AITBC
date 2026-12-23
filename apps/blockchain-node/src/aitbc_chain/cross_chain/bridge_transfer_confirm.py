"""Cross-chain bridge transfer — Confirm/refund/release flows, batch confirm, and transfer queries."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import select


from ..config import settings
from ..state.state_transition import block_scoped_preregistered_for_next_block
from ..logger import get_logger
from ..models import Account, CrossChainTransfer, Transaction
from .bridge_base import BridgeBase, _OPS_ERRORS
from .bridge_transfer_reconcile import _parse_iso8601, _remote_api_headers
from .bridge_types import BridgeStatus, BridgeTransfer

logger = get_logger(__name__)


class BridgeTransferConfirmMixin(BridgeBase):
    def _refund_release_evidence(
        self, session: Any, record: CrossChainTransfer, transfer_id: str
    ) -> tuple[bool, str | None, datetime | None]:
        """(released, tx_hash, confirm_time) — the target chain's view of a
        transfer for the refund guard (#2486).

        Local target store: the sealed ``BRIDGE_RELEASE`` index. Store-less
        host: the shared bridge ledger first (#4949 — the mesh-wide record
        of relay state a source node can always reach), then the target
        chain's own bridge API via ``CHAIN_SYNC_SOURCES``. An armed-but-
        unreadable ledger fails closed for every status — the release
        state is unknowable, and a ``pending`` local row proves nothing
        about a release relayed and completed elsewhere. An unreachable
        peer fails closed for ``confirmed`` rows (post-finality is exactly
        when a lost release writeback hurts) and stays time-gated for
        ``pending``/``locked``; no configured source keeps the documented
        store-less time gates.
        """
        if self._chain_db_ready(record.target_chain):
            released = self._sealed_transfer_index(record.target_chain, "BRIDGE_RELEASE", {transfer_id})
            if transfer_id in released:
                return True, released[transfer_id][0], None
            return False, None, None
        # #4949: without the target store or a sync source the ledger is
        # the only evidence a store-less source node has — a released
        # transfer refunded here pays the sender twice.
        from . import bridge_ledger

        ledger_kind, ledger_row = bridge_ledger.fetch_transfer_verdict(transfer_id)
        if ledger_kind == "unreachable":
            raise ValueError(
                f"Cannot verify whether transfer {transfer_id} was released on {record.target_chain}: "
                "the shared bridge ledger is unreachable — refusing refund fail-closed"
            )
        if ledger_kind == "found" and ledger_row is not None:
            ledger_hit = self._ledger_release_hit(session, record, ledger_row)
            if ledger_hit is not None:
                return ledger_hit
        verdict, row = self._remote_release_verdict(record.target_chain, transfer_id)
        if verdict == "released" and row is not None:
            tx_hash = row.get("target_tx_hash")
            return True, tx_hash if isinstance(tx_hash, str) else None, _parse_iso8601(row.get("confirm_time"))
        if verdict == "unreachable" and record.status == "confirmed":
            raise ValueError(
                f"Cannot verify whether transfer {transfer_id} was released on {record.target_chain}: "
                "the target chain's bridge API is unreachable — refusing refund fail-closed for a confirmed transfer"
            )
        return False, None, None

    def _ledger_release_hit(
        self, session: Any, record: CrossChainTransfer, row: dict[str, Any]
    ) -> tuple[bool, str | None, datetime | None] | None:
        """Map a shared-ledger row onto the refund evidence verdict (#4949).

        ``completed`` is a released transfer — return the released-hit
        tuple so the caller reconciles the local row to ``completed`` and
        refuses. ``refunded`` is terminal on the ledger: mirror it onto the
        local row and refuse, so the row cannot be retried into a
        different outcome. ``confirmed`` means relayed but not proven
        sealed — mirror the status and anchors onto the local row so the
        confirmed-row gates (post-finality age, release liveness) apply
        instead of the pending-row time gates, then keep consulting the
        remaining evidence. Anything else (``pending``, ``locked``,
        ``failed``, unknown) is not release evidence.
        """
        # #5006: a live release claim means the release lane is emitting or
        # has emitted this transfer's only spend — refuse the refund out of
        # its way even before any sealed evidence exists. This is the
        # advance notice the pre-claim design never had; the claim mutex is
        # what the release lane itself takes, so a refund refused here can
        # only be racing a real release.
        claim_kind = row.get("claim_kind")
        if claim_kind == "release":
            raise ValueError(
                f"Transfer {record.transfer_id} is claimed for release on the shared ledger "
                "— refusing refund while the release lane holds the mutex"
            )
        status = str(row.get("status") or "")
        if status == "completed":
            tx_hash = row.get("target_tx_hash")
            return True, tx_hash if isinstance(tx_hash, str) else None, _parse_iso8601(row.get("confirm_time"))
        if status == "refunded":
            record.status = "refunded"
            session.add(record)
            session.commit()
            raise ValueError(f"Transfer {record.transfer_id} is already refunded on the shared ledger — refusing refund")
        if status == "confirmed":
            changed = record.status != "confirmed"
            record.status = "confirmed"
            confirm_time = _parse_iso8601(row.get("confirm_time"))
            if record.confirm_time is None and confirm_time is not None:
                record.confirm_time = confirm_time
                changed = True
            tx_hash = row.get("target_tx_hash")
            if record.target_tx_hash is None and isinstance(tx_hash, str):
                record.target_tx_hash = tx_hash
                changed = True
            proof_hash = row.get("proof_hash")
            if record.proof_hash is None and isinstance(proof_hash, str):
                record.proof_hash = proof_hash
                changed = True
            if changed:
                session.add(record)
                session.commit()
        return None

    def _target_chain_from_proof(self, transfer_id: str, proof: dict[str, Any]) -> str:
        """Determine the target chain for a confirm from the proof or record."""
        # v0.7.3: Multi-chain bridge. The proof may carry an explicit target_chain.
        target_chain: str | None = proof.get("target_chain")
        if target_chain:
            return target_chain
        # Fall back to the default chain's transfer record, then the local chain.
        with self._session_for() as session:
            record = session.get(CrossChainTransfer, transfer_id)
            if record:
                return record.target_chain
        return str(getattr(settings, "chain_id", "") or "")

    def _lock_record_from_source(
        self, transfer_id: str, proof: dict[str, Any], target_chain: str
    ) -> CrossChainTransfer | None:
        """Target-chain copy of the lock record this node wrote on the source chain.

        When the node hosts the source chain in a separate store (the relayer
        case), the record ``initiate_transfer`` wrote there is node-authored
        and is the trusted source of the payout fields. Returns None when the
        lock is not known locally.
        """
        source_chain = proof.get("source_chain")
        if not source_chain or source_chain == target_chain or not self._chain_db_ready(source_chain):
            return None
        with self._session_for(source_chain) as src_session:
            src = src_session.get(CrossChainTransfer, transfer_id)
            if src is None or src.source_chain != source_chain or src.target_chain != target_chain:
                return None
            return CrossChainTransfer(
                transfer_id=src.transfer_id,
                source_chain=src.source_chain,
                target_chain=src.target_chain,
                sender=src.sender,
                recipient=src.recipient,
                amount=src.amount,
                asset=src.asset,
                status=src.status,
                source_tx_hash=src.source_tx_hash,
                lock_time=src.lock_time,
                release_amount=src.release_amount,
            )

    def _resolve_confirm_record(
        self, session: Any, transfer_id: str, proof: dict[str, Any], target_chain: str
    ) -> tuple[CrossChainTransfer, bool]:
        """Load the target-chain transfer record for a confirm, or build it.

        Returns ``(record, proof_built_record)``. F1: the fields a release
        pays out on (amount, recipient, target chain) must come from a record
        this node wrote when it served the lock, or be bound by the proof's
        Merkle leaf. A record built from the proof alone used to be checked
        against itself. When no local record exists the lock is on another
        node; the record is materialised from the proof (v0.7.3
        mint-and-release pattern for cross-island bridges), but only
        persisted once the proof verifies.
        """
        record = session.get(CrossChainTransfer, transfer_id)
        if not record:
            record = self._lock_record_from_source(transfer_id, proof, target_chain)
        if record:
            return record, False
        proof_built_record = CrossChainTransfer(
            transfer_id=transfer_id,
            source_chain=proof.get("source_chain", ""),
            target_chain=target_chain,
            sender=proof.get("sender", ""),
            recipient=proof.get("recipient", ""),
            amount=proof.get("amount", 0),
            asset=proof.get("asset", "native"),
            status="pending",
            source_tx_hash=transfer_id,
            lock_time=datetime.now(UTC),
        )
        return proof_built_record, True

    def _release_nonce_for_mode(
        self, session: Any, record: CrossChainTransfer, release_amount: int, block_scoped: bool
    ) -> int:
        """Credit the recipient (and bridge release account) on the legacy path.

        Returns the nonce to anchor the release row/credit on; 0 when
        block-scoped preregistered transactions are in effect.
        """
        if block_scoped:
            return 0
        recipient_account: Account | None = session.get(Account, (record.target_chain, record.recipient))
        if not recipient_account:
            recipient_account = Account(chain_id=record.target_chain, address=record.recipient, balance=0, nonce=0)
            session.add(recipient_account)
        recipient_account.balance += release_amount
        release_nonce = recipient_account.nonce
        recipient_account.nonce += 1
        session.add(recipient_account)
        # Create a bridge release account with enough balance to satisfy
        # the MESSAGE state transition (fee=0, value=0).  The recipient
        # is already credited here; the block proposer will record the
        # MESSAGE in a block and advance the bridge release nonce.
        bridge_release_addr = "bridge_release"
        bridge_release_account: Account | None = session.get(Account, (record.target_chain, bridge_release_addr))
        if not bridge_release_account:
            bridge_release_account = Account(
                chain_id=record.target_chain, address=bridge_release_addr, balance=release_amount, nonce=0
            )
            session.add(bridge_release_account)
        release_nonce = bridge_release_account.nonce
        return release_nonce

    def _apply_legacy_release_row(
        self,
        session: Any,
        record: CrossChainTransfer,
        transfer_id: str,
        proof_hash: str,
        release_amount: int,
        release_nonce: int,
        target_tx_hash: str,
        block_scoped: bool,
    ) -> None:
        """Pre-register the signed BRIDGE_RELEASE row on the legacy path."""
        if block_scoped:
            return
        release_payload = {
            "type": "BRIDGE_RELEASE",
            "transfer_id": transfer_id,
            "source_chain": record.source_chain,
            "source_sender": record.sender,
            "target_chain": record.target_chain,
            "amount": release_amount,
            "asset": record.asset,
            "proof": proof_hash,
        }
        # v5+ consensus requires the bridge authority signature over
        # the credit's semantic fields — sign the row-shaped view the
        # proposer sweep will rebuild (value=0: the credit already
        # happened above; the row anchors the record).
        self._sign_bridge_credit(
            {
                "type": "BRIDGE_RELEASE",
                "to": record.recipient,
                "value": 0,
                "fee": 0,
                "nonce": release_nonce,
                "payload": release_payload,
            },
            target_tx_hash,
            payload=release_payload,
            target_chain=record.target_chain,
        )
        release_tx = Transaction(
            chain_id=record.target_chain,
            tx_hash=target_tx_hash,
            sender="bridge_release",
            recipient=record.recipient,
            payload=release_payload,
            value=0,
            fee=0,
            nonce=release_nonce,
            timestamp=datetime.now(UTC),
            block_height=None,
            status="confirmed",
            type="BRIDGE_RELEASE",
        )
        session.add(release_tx)

    def _submit_release_mempool_credit(
        self,
        record: CrossChainTransfer,
        transfer_id: str,
        proof_hash: str,
        release_amount: int,
        release_nonce: int,
        target_tx_hash: str,
        block_scoped: bool,
    ) -> None:
        """Submit the signed BRIDGE_RELEASE credit to the mempool (block-scoped path)."""
        if not block_scoped:
            return
        from ..mempool import get_mempool

        mempool = get_mempool()
        # Semantic fields go inside ``payload`` — the same shape the
        # pre-registered Transaction row carries. The sealer persists
        # ``tx_data["payload"]`` and ``/rpc/blocks-range`` serves the
        # row, so a flat dict would drop bridge_signature (and
        # lock_tx_hash) from everything range-synced validators see:
        # at v5+ a bulk-synced node would fail the signature check and
        # silently skip the credit while gossip-fed nodes apply it.
        # ``bridge_credit_message`` reads payload-first, so the signed
        # bytes are identical to the old flat shape.
        credit_payload = {
            "type": "BRIDGE_RELEASE",
            "transfer_id": transfer_id,
            "source_chain": record.source_chain,
            "source_sender": record.sender,
            "target_chain": record.target_chain,
            "amount": release_amount,
            "asset": record.asset,
            "proof": proof_hash,
        }
        credit_dict = {
            "from": "bridge_release",
            "to": record.recipient,
            "amount": release_amount,
            "fee": 0,
            "type": "BRIDGE_RELEASE",
            "nonce": release_nonce,
            "timestamp": (record.confirm_time or datetime.now(UTC)).isoformat(),
            "payload": credit_payload,
        }
        self._sign_bridge_credit(credit_dict, target_tx_hash, payload=credit_payload, target_chain=record.target_chain)
        mempool.add(
            credit_dict,
            chain_id=record.target_chain,
            tx_hash=target_tx_hash,
        )

    def _mark_source_record_confirmed(
        self, record: CrossChainTransfer, transfer_id: str, target_tx_hash: str, proof_hash: str
    ) -> None:
        """Mirror the confirmed state onto the source-chain transfer record."""
        # Also mark the source-chain transfer record completed so bridge
        # health and query endpoints reflect the finalised state.
        try:
            with self._session_for(record.source_chain) as src_session:
                src_record = src_session.get(CrossChainTransfer, transfer_id)
                if src_record:
                    src_record.status = "confirmed"
                    src_record.target_tx_hash = target_tx_hash
                    src_record.proof_hash = proof_hash
                    src_record.confirm_time = record.confirm_time
                    src_session.add(src_record)
                    src_session.commit()
        except (SQLAlchemyError, OSError):
            logger.exception("Failed to update source-chain bridge record for %s", transfer_id)

    def _release_credit_admitted(self, session: Any, target_chain: str, transfer_id: str) -> str | None:
        """#4430: the ``tx_hash`` of this transfer's already-admitted
        ``BRIDGE_RELEASE`` credit, or ``None`` when no live credit exists.

        The dedup is on ``transfer_id`` inside the payload, not on
        ``tx_hash``: a credit minted under a different hash (pre-#4430
        time-based hashes, a foreign relayer's confirm) still counts, so a
        retry can never mint a second credit for the same transfer — and
        the returned hash is the one that actually exists, so the record's
        ``target_tx_hash`` always resolves to a real row for the finalizer
        (#4430 respin, auditor c118693 point 2).

        ``status='rejected'`` rows do NOT count (c118693 point 1): a
        drained credit the apply path refused is dead — resubmitting the
        same deterministic hash is supported, ``_persist_rejected_txs``
        flips the row back to ``confirmed`` when it seals. Sealed rows
        (``block_height`` set) win over unsealed ones.
        """
        tid_col = Transaction.payload["transfer_id"].as_string()
        rows = session.exec(
            select(Transaction.tx_hash, Transaction.block_height).where(
                Transaction.chain_id == target_chain,
                Transaction.type == "BRIDGE_RELEASE",
                Transaction.status != "rejected",
                tid_col == transfer_id,
            )
        ).all()
        if rows:
            sealed = sorted(str(h) for h, height in rows if height is not None)
            if sealed:
                return sealed[0]
            return str(sorted(str(h) for h, _ in rows)[0])
        try:
            from ..mempool import get_mempool

            mempool = get_mempool()
            for entry in mempool.list_transactions(chain_id=target_chain):
                content = getattr(entry, "content", None)
                if not isinstance(content, dict):
                    continue
                payload = content.get("payload")
                if not isinstance(payload, dict):
                    payload = content
                if content.get("type") == "BRIDGE_RELEASE" and payload.get("transfer_id") == transfer_id:
                    return str(entry.tx_hash)
        except _OPS_ERRORS:
            # The deterministic hash still dedups our own retry via
            # mempool.add's tx_hash check — a mempool read failure must not
            # stall confirms on the legacy path, which never touches it.
            logger.debug("Mempool release-dedup probe failed for %s", transfer_id, exc_info=True)
        return None

    def confirm_transfer(self, transfer_id: str, proof: dict[str, Any]) -> BridgeTransfer:
        """
        Confirm a cross-chain transfer on target chain.

        Step 2: Validate proof and release funds on target chain.
        v0.7.3: If the transfer record does not yet exist on the target chain,
        it is materialised from the proof (mint-and-release pattern for
        cross-island bridges).
        """
        proof_hash = hashlib.sha256(json.dumps(proof, sort_keys=True).encode()).hexdigest()
        if proof_hash in self._processed_proofs:
            raise ValueError("Proof already processed (double-spend attempt)")

        target_chain = self._target_chain_from_proof(transfer_id, proof)
        if not target_chain:
            raise ValueError("Cannot confirm: target chain not known (proof missing target_chain and no CHAIN_ID configured)")

        with self._session_for(target_chain) as session:
            # Persistent replay protection: the in-memory set is lost on
            # restart; a recorded proof_hash is not.
            persisted_proof = session.exec(
                select(CrossChainTransfer.transfer_id).where(CrossChainTransfer.proof_hash == proof_hash)
            ).first()
            if persisted_proof is not None:
                raise ValueError("Proof already processed (double-spend attempt)")
            record, proof_built_record = self._resolve_confirm_record(session, transfer_id, proof, target_chain)
            if record.status != "pending":
                raise ValueError(f"Transfer already processed: {record.status}")
            if not self._validate_proof(proof, record, require_leaf_binding=proof_built_record):
                raise ValueError("Invalid transfer proof")
            session.add(record)
            # GAP-47: cross-chain swaps may release a converted amount that
            # differs from the locked amount; plain bridges release `amount`.
            release_amount = record.release_amount if record.release_amount is not None else record.amount
            block_scoped = block_scoped_preregistered_for_next_block(session, target_chain)
            # #4430: the credit hash is deterministic per transfer — the old
            # int(time.time()) salt made every retry mint a NEW hash that
            # nothing deduped, so a retry after a failed commit or kill
            # credited the recipient twice.
            target_tx_hash = hashlib.sha256(f"{transfer_id}:{record.target_chain}".encode()).hexdigest()
            # #5006: before the release leg is emitted, claim the transfer in
            # the shared ledger — the first-claim-wins mutex that keeps a
            # refunded transfer from being released (sender and recipient
            # both paid). A conflict means the refund lane holds it or the
            # transfer is terminal: refuse. An unreachable ledger fails
            # closed — the relayer re-drives every pass, so a false refusal
            # self-heals while a false emission double-pays. Unconfigured
            # keeps the pre-ledger behaviour.
            self._claim_lane_or_raise(transfer_id, "release", target_tx_hash)
            admitted_hash = self._release_credit_admitted(session, target_chain, transfer_id)
            if admitted_hash is not None:
                # A previous attempt already admitted this transfer's release
                # (sealed row, preregistered credit, or pending mempool
                # entry) — finalize the bookkeeping only; re-crediting
                # double-pays. Store the hash that actually exists: a credit
                # admitted under a different hash (pre-#4430 time-based,
                # foreign relayer) must not leave target_tx_hash pointing at
                # a row that never seals (#4430 respin, c118693 point 2).
                target_tx_hash = admitted_hash
                logger.info(
                    "Bridge release for %s already admitted on %s as %s — finalizing record only",
                    transfer_id[:16],
                    target_chain,
                    admitted_hash[:16],
                )
            else:
                release_nonce = self._release_nonce_for_mode(session, record, release_amount, block_scoped)
                self._apply_legacy_release_row(
                    session, record, transfer_id, proof_hash, release_amount, release_nonce, target_tx_hash, block_scoped
                )
                self._submit_release_mempool_credit(
                    record, transfer_id, proof_hash, release_amount, release_nonce, target_tx_hash, block_scoped
                )
            record.status = "confirmed"
            # #4460: stamp the release path on the record itself — the
            # finalizer's re-drive guard must not depend on the chain's
            # CURRENT mode, which can differ from the mode this confirm ran
            # under (a legacy-confirmed record evaluated after the chain
            # moved to block-scoped would otherwise be re-driven as a real
            # credit and double-pay).
            record.release_path = "block_scoped" if block_scoped else "legacy"
            record.target_tx_hash = target_tx_hash
            record.proof_hash = proof_hash
            record.confirm_time = datetime.now(UTC)
            session.add(record)
            session.commit()
            self._mark_source_record_confirmed(record, transfer_id, target_tx_hash, proof_hash)
            self._processed_proofs.add(proof_hash)
            transfer = self._pending_transfers.get(transfer_id)
            if transfer:
                transfer.status = BridgeStatus.confirmed
                transfer.target_tx_hash = target_tx_hash
                transfer.confirm_time = datetime.now(UTC)
                transfer.proof = proof
            logger.info(
                "Bridge transfer confirmed (release pending): %s... released %s to %s...",
                transfer_id[:16],
                release_amount,
                record.recipient[:20],
            )
            return transfer or self._build_transfer_from_record(record, proof)

    def get_transfer(self, transfer_id: str, chain_id: str | None = None) -> BridgeTransfer | None:
        """Get transfer by ID.

        #2458: the DB row is the source of truth — the in-memory entry is a
        write-cache that disagrees with it (``locked`` vs ``pending``) and is
        lost on restart, which made repeated status reads flap. Consult the
        row first; the cache answers only when no row exists locally.
        """
        with self._session_for(chain_id or str(getattr(settings, "chain_id", "") or "")) as session:
            record = session.get(CrossChainTransfer, transfer_id)
            if record:
                return self._build_transfer_from_record(record)
        return self._pending_transfers.get(transfer_id)

    def list_pending_transfers(self, chain_id: str | None = None) -> list[BridgeTransfer]:
        """List all pending transfers."""
        with self._session_for(chain_id or str(getattr(settings, "chain_id", "") or "")) as session:
            query = select(CrossChainTransfer).where(CrossChainTransfer.status == "pending")
            if chain_id:
                query = query.where(
                    (CrossChainTransfer.source_chain == chain_id) | (CrossChainTransfer.target_chain == chain_id)
                )
            records = session.exec(query).all()
            return [self._build_transfer_from_record(r) for r in records]

    def _check_refund_lock_sealed(self, session: Any, record: CrossChainTransfer, transfer_id: str) -> None:
        """#703 emission-before-seal guard: the apply-side v6 gate binds the
        refund to a SEALED BRIDGE_LOCK row — a refund emitted while its
        lock is still unsealed can never apply and strands the amount.
        """
        source_hash = (record.source_tx_hash or "").strip()
        if not source_hash:
            raise ValueError(
                f"Transfer {transfer_id} has no recorded source tx — refund refused until the lock is recorded (pre-#669 row)"
            )
        lock_tx = session.exec(
            select(Transaction).where(
                Transaction.chain_id == record.source_chain,
                Transaction.tx_hash == source_hash,
            )
        ).first()
        if lock_tx is None or lock_tx.block_height is None:
            height = lock_tx.block_height if lock_tx else "unsealed"
            raise ValueError(
                f"Lock {source_hash} not yet sealed (height {height}) — refund refused; retry after the lock seals"
            )

    def _check_refund_delay(self, record: CrossChainTransfer) -> None:
        """Enforce ``bridge_refund_delay_seconds`` since the lock was recorded."""
        refund_delay = getattr(settings, "bridge_refund_delay_seconds", 0)
        if refund_delay:
            lock_time = record.lock_time or record.confirm_time or datetime.now(UTC)
            elapsed = (datetime.now(UTC) - lock_time).total_seconds()
            if elapsed < refund_delay:
                raise ValueError(f"Refund not allowed yet: {elapsed:.0f}s since lock, minimum delay is {refund_delay}s")

    def _check_refund_postfinality_age(self, record: CrossChainTransfer) -> None:
        """Enforce ``bridge_refund_postfinality_min_age_seconds`` on confirmed transfers (#2289).

        #4459: the age is counted from ``max(confirm_time,
        release_last_attempt_at)`` — a rejected BRIDGE_RELEASE is re-driven
        for up to ``bridge_release_redrive_max_attempts`` spaced attempts,
        and ``_refund_release_evidence`` sees only SEALED releases, so a
        refund admitted while a re-driven credit is still pending can
        double-pay with it. Each re-drive re-arms the gate: while attempts
        keep firing the last-attempt stamp stays fresher than the age gate
        and the refund stays refused; once the credit seals the sealed-
        release evidence check refuses it outright.
        """
        min_age = int(getattr(settings, "bridge_refund_postfinality_min_age_seconds", 3600))
        if min_age <= 0:
            return
        confirmed_at = record.confirm_time or record.lock_time or datetime.now(UTC)
        if confirmed_at.tzinfo is None:
            confirmed_at = confirmed_at.replace(tzinfo=UTC)
        last_attempt = self._freshest_release_attempt_at(record)
        if last_attempt is not None:
            if last_attempt.tzinfo is None:
                last_attempt = last_attempt.replace(tzinfo=UTC)
            confirmed_at = max(confirmed_at, last_attempt)
        elapsed = (datetime.now(UTC) - confirmed_at).total_seconds()
        if elapsed < min_age:
            raise ValueError(
                f"Transfer confirmed too recently to refund: {elapsed:.0f}s since confirm, minimum age is {min_age}s"
            )

    def _freshest_release_attempt_at(self, record: CrossChainTransfer) -> datetime | None:
        """#4459: freshest BRIDGE_RELEASE re-drive stamp visible to this node.

        The re-drive stamps live on the TARGET-chain row; the source row
        only carries them via the finalizer's best-effort mirror. When this
        node also hosts the target store, read the stamp directly so a
        failed or not-yet-run mirror cannot reopen the double-pay window.
        Store errors propagate — same fail-closed posture as the sealed-
        release evidence check that runs immediately after this gate.
        """
        freshest = record.release_last_attempt_at
        target = record.target_chain
        if not target or not self._chain_db_ready(target):
            return freshest
        with self._session_for(target) as t_session:
            t_record = t_session.get(CrossChainTransfer, record.transfer_id)
        t_last = t_record.release_last_attempt_at if t_record is not None else None
        if t_last is None:
            return freshest

        def _norm(dt: datetime) -> datetime:
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)

        if freshest is None or _norm(t_last) > _norm(freshest):
            return t_last
        return freshest

    def _fetch_remote_tx(self, base_url: str, target: str, tx_hash: str) -> dict[str, Any] | str | None:
        """GET ``{base}/rpc/transaction/{hash}?chain_id={target}``.

        Returns the row dict, ``"absent"`` on a definitive HTTP 404 (the
        target's own node has neither a sealed row nor a pooled entry),
        or None on any other failure — unreachable and unparseable are
        "cannot tell", never "absent".
        """
        import httpx

        try:
            with httpx.Client(timeout=5.0, headers=_remote_api_headers()) as client:
                resp = client.get(
                    f"{base_url}/rpc/transaction/{tx_hash}",
                    params={"chain_id": target},
                )
        # remote evidence is strictly best-effort
        except Exception:  # noqa: BLE001
            return None
        if resp.status_code == 404:
            return "absent"
        if resp.status_code != 200:
            return None
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001
            return None
        return data if isinstance(data, dict) else None

    def _remote_release_tx_verdict(self, base: str, target: str, tx_hash: str) -> str:
        """Remote half of the liveness probe: ``"live"`` / ``"clear"`` / ``"unknown"``.

        ``"absent"`` (definitive 404 on the target's own node) and a sealed
        row both clear the *liveness* probe — the sealed-evidence check owns
        the sealed verdict. ``None`` from the fetch is "cannot tell".
        """
        row = self._fetch_remote_tx(base, target, tx_hash)
        if row == "absent":
            return "clear"
        if row is None:
            return "unknown"
        if isinstance(row, dict) and (row.get("state") == "pending" or str(row.get("status") or "").lower() == "rejected"):
            return "live"
        return "clear"

    def _local_release_tx_live(self, target: str, tx_hash: str) -> str:
        """``"live"`` / ``"clear"`` / ``"unknown"`` from this node's gossip-fed mempool."""
        try:
            from ..mempool import compute_tx_hash, get_mempool

            for entry in get_mempool().list_transactions(chain_id=target):
                entry_hash = getattr(entry, "tx_hash", None)
                if entry_hash == tx_hash:
                    return "live"
                content = getattr(entry, "content", entry)
                if entry_hash is None and isinstance(content, dict) and compute_tx_hash(content) == tx_hash:
                    return "live"
        except _OPS_ERRORS:
            return "unknown"
        return "clear"

    def _target_release_tx_live(self, target: str, tx_hash: str, hosted: bool) -> str:
        """``"live"`` / ``"clear"`` / ``"unknown"`` for the deterministic release hash.

        The surfaces every host shares: the target chain's own tx view
        (``/rpc/transaction/{hash}`` via ``CHAIN_SYNC_SOURCES`` — pending or
        rejected each mean the credit is alive or re-drivable) and, when
        this node hosts the target, its gossip-fed mempool. ``"unknown"``
        is reserved for store-less hosts whose remote lookup failed — a
        store-ful host keeps its local evidence and answers ``"clear"``.
        """
        base = self._remote_transfer_base(target)
        if base:
            remote = self._remote_release_tx_verdict(base, target, tx_hash)
            if remote == "live" or not hosted:
                return remote
            # hosted + clear/unknown: the local mempool is still authoritative.
        elif not hosted:
            # No mapping: the documented store-less time gates apply.
            return "clear"
        return self._local_release_tx_live(target, tx_hash)

    def _check_refund_release_liveness(self, record: CrossChainTransfer) -> None:
        """#4459 rework: refuse while the deterministic release credit may
        still seal — on evidence every host shares, not node-local stamps.

        ``cross_chain_transfer`` rows and ``release_*`` stamps are
        node-local: host A's re-drive never reaches host B's stores, and
        once the re-driven hash is gossip-visible every OTHER host's
        finalizer returns before stamping its own row — so in the normal
        multi-host outcome only the re-driving host carries fresh stamps
        and B's age gate counted from ``confirm_time`` alone. The refund
        gate therefore probes what the fleet shares:

        - the target chain's own tx view (``/rpc/transaction/{hash}`` via
          ``CHAIN_SYNC_SOURCES``, or this node's gossip-fed mempool when it
          hosts the target): ``pending`` or ``rejected`` means the credit
          is live or re-drivable;
        - this node's target-store record: a non-terminal row whose release
          path can still re-drive with attempts remaining means the retry
          program is still armed — every host runs its own finalizer, so
          B's own armed state is the fleet-relevant lower bound. The
          path guard mirrors the finalizer's (#4460): a ``legacy`` stamp —
          or a pre-stamp row whose BRIDGE_RELEASE anchor persisted
          ``value=0`` — is never re-driven, so a dead legacy credit stays
          gauge-only rather than wedging the refund.
        """
        target = record.target_chain
        tx_hash = record.target_tx_hash
        if not target or not tx_hash:
            return
        hosted = self._chain_db_ready(target)
        live = self._target_release_tx_live(target, tx_hash, hosted)
        if live == "live":
            raise ValueError(
                f"Transfer {record.transfer_id} has a live BRIDGE_RELEASE credit on {target} "
                "(pending or previously rejected) — refusing refund that could double-pay"
            )
        if live == "unknown":
            raise ValueError(
                f"Cannot verify release liveness for transfer {record.transfer_id} on {target}: "
                "the target chain's tx view is unreachable — refusing refund fail-closed"
            )
        if not hosted:
            return
        with self._session_for(target) as t_session:
            t_record = t_session.get(CrossChainTransfer, record.transfer_id)
            if t_record is None or t_record.status in ("completed", "failed", "refunded"):
                return
            if self._release_redrive_armed(t_session, target, tx_hash, t_record):
                raise ValueError(
                    f"Transfer {record.transfer_id} release re-drive program is still armed on {target} "
                    f"({int(t_record.release_attempts or 0)}/"
                    f"{int(getattr(settings, 'bridge_release_redrive_max_attempts', 5))} attempts)"
                    " — refusing refund that could double-pay"
                )

    @staticmethod
    def _release_redrive_armed(t_session: Any, target: str, tx_hash: str, t_record: CrossChainTransfer) -> bool:
        """True while the target record's re-drive program can still fire.

        Mirrors the finalizer's eligibility guards (#4460): a ``legacy``
        stamp — or a pre-stamp row whose BRIDGE_RELEASE anchor persisted
        ``value=0`` — is never re-driven; the chain must currently run
        block-scoped preregistered transactions; attempts must remain.
        """
        if t_record.release_path == "legacy":
            return False
        if t_record.release_path is None:
            anchor = t_session.exec(
                select(Transaction.value).where(
                    Transaction.chain_id == target,
                    Transaction.tx_hash == tx_hash,
                )
            ).first()
            if anchor == 0:
                return False
        if not block_scoped_preregistered_for_next_block(t_session, target):
            return False
        attempts = int(t_record.release_attempts or 0)
        max_attempts = int(getattr(settings, "bridge_release_redrive_max_attempts", 5))
        return attempts < max_attempts

    @staticmethod
    def _enforce_refund_signing_key(record: CrossChainTransfer, transfer_id: str, block_scoped: bool) -> None:
        """#5008: refuse a block-scoped refund this host cannot sign.

        A host that cannot sign the credit emits a refund that v5+
        consensus can never seal — yet the row used to be marked 'refunded'
        all the same, stranding the sender's lock with no recovery (the
        keyless shape on node0/node2). Refuse before anything mutates —
        including before the ledger claim, so a refused refund never holds
        the mutex: the row keeps its prior status and the sender can refund
        from a keyed host. The legacy path needs no refusal — it moves the
        balance synchronously, so no strand can occur there.
        """
        if not block_scoped:
            return
        from ..state.bridge_credit import bridge_credit_private_key

        if not bridge_credit_private_key(record.source_chain):
            raise ValueError(
                f"Transfer {transfer_id} cannot be refunded on this host: no bridge credit signing key "
                "(BRIDGE_RELEASE_PRIVATE_KEY/BRIDGE_RELEASE_KEYS_JSON/ESCROW_RELEASE_PRIVATE_KEY) — "
                "the refund would be rejected at apply and strand the lock; refund from a keyed host"
            )

    def _refund_credit_legacy_nonce(self, session: Any, record: CrossChainTransfer, block_scoped: bool) -> int:
        """Return the locked amount to the sender on the legacy path.

        The fee was already deducted at lock time. Returns the nonce to
        anchor the refund row/credit on; 0 when block-scoped preregistered
        transactions are in effect.
        """
        if block_scoped:
            return 0
        sender_account: Account | None = session.get(Account, (record.source_chain, record.sender))
        if not sender_account:
            sender_account = Account(chain_id=record.source_chain, address=record.sender, balance=0, nonce=0)
            session.add(sender_account)
        sender_account.balance += record.amount
        refund_nonce = sender_account.nonce
        sender_account.nonce += 1
        session.add(sender_account)
        return refund_nonce

    def _apply_legacy_refund_row(
        self,
        session: Any,
        record: CrossChainTransfer,
        transfer_id: str,
        refund_tx_hash: str,
        refund_nonce: int,
        block_scoped: bool,
    ) -> None:
        """Pre-register the signed BRIDGE_REFUND row on the legacy path."""
        if block_scoped:
            return
        refund_payload = {
            "type": "BRIDGE_REFUND",
            "transfer_id": transfer_id,
            # v6: consensus binds the refund to the sealed BRIDGE_LOCK it
            # repays — the lock's tx_hash on this (source) chain.
            "lock_tx_hash": record.source_tx_hash or transfer_id,
            "source_chain": record.source_chain,
            "target_chain": record.target_chain,
            "amount": record.amount,
            "asset": record.asset,
        }
        # v5+ consensus requires the bridge authority signature; and
        # like the release row, value=0 — the sender was already
        # credited above, the sealed row only anchors the record
        # (a nonzero value would double-credit at apply).
        self._sign_bridge_credit(
            {
                "type": "BRIDGE_REFUND",
                "to": record.sender,
                "value": 0,
                "fee": 0,
                "nonce": refund_nonce,
                "payload": refund_payload,
            },
            refund_tx_hash,
            payload=refund_payload,
            target_chain=record.source_chain,
        )
        refund_tx = Transaction(
            chain_id=record.source_chain,
            tx_hash=refund_tx_hash,
            sender="bridge_refund",
            recipient=record.sender,
            payload=refund_payload,
            value=0,
            fee=0,
            nonce=refund_nonce,
            timestamp=datetime.now(UTC),
            block_height=None,
            status="confirmed",
            type="BRIDGE_REFUND",
        )
        session.add(refund_tx)

    def _submit_refund_mempool_credit(
        self,
        record: CrossChainTransfer,
        transfer_id: str,
        refund_tx_hash: str,
        refund_nonce: int,
        block_scoped: bool,
    ) -> None:
        """Submit the signed BRIDGE_REFUND credit to the mempool (block-scoped path)."""
        if not block_scoped:
            return
        from ..mempool import get_mempool

        mempool = get_mempool()
        # Same payload-shaping as the release above: lock_tx_hash must
        # survive into the persisted row — the v6 refund-binding probe
        # reads prior.payload["lock_tx_hash"], and validators that see
        # only the row (blocks-range sync) need bridge_signature in it.
        credit_payload = {
            "type": "BRIDGE_REFUND",
            "transfer_id": transfer_id,
            "lock_tx_hash": record.source_tx_hash or transfer_id,
            "source_chain": record.source_chain,
            "target_chain": record.target_chain,
            "amount": record.amount,
            "asset": record.asset,
        }
        credit_dict = {
            "from": "bridge_refund",
            "to": record.sender,
            "amount": record.amount,
            "fee": 0,
            "type": "BRIDGE_REFUND",
            "nonce": refund_nonce,
            "timestamp": datetime.now(UTC).isoformat(),
            "payload": credit_payload,
        }
        self._sign_bridge_credit(credit_dict, refund_tx_hash, payload=credit_payload, target_chain=record.source_chain)
        mempool.add(
            credit_dict,
            chain_id=record.source_chain,
            tx_hash=refund_tx_hash,
        )

    def _claim_lane_or_raise(self, transfer_id: str, lane: str, leg_tx_hash: str) -> None:
        """Acquire the ledger claim mutex for ``lane`` or refuse the emission (#5006).

        A conflict means the other lane holds the mutex or the transfer is
        terminal — emitting anyway is the double-pay this row exists to
        prevent. An unreachable ledger fails closed: both lanes are retried
        by their own machinery, so a false refusal self-heals while a false
        emission cannot be unpayed. Unconfigured keeps pre-ledger behaviour.
        """
        from . import bridge_ledger as _bl

        verb = "released" if lane == "release" else "refunded"
        retry = "the relayer will retry" if lane == "release" else "retry when it recovers"
        claim_verdict, claim_row = _bl.claim_transfer(transfer_id, lane, tx_hash=leg_tx_hash)
        if claim_verdict == "conflict":
            raise ValueError(
                f"Transfer {transfer_id} cannot be {verb}: the shared ledger shows it "
                f"claimed for {(claim_row or {}).get('claim_kind') or 'the other lane'} "
                f"(status {(claim_row or {}).get('status')}) — refusing a {lane} that could double-pay"
            )
        if claim_verdict == "unreachable":
            raise ValueError(
                f"Cannot claim transfer {transfer_id} for {lane}: the shared bridge ledger is "
                f"unreachable — refusing {lane} fail-closed; {retry}"
            )

    def refund_transfer(self, transfer_id: str, sender: str, chain_id: str | None = None) -> BridgeTransfer:
        """Refund a pending bridge transfer — return locked funds to sender.

        Only transfers in 'pending', 'locked' or 'confirmed' status can be
        refunded; a confirmed transfer must also outlive
        ``bridge_refund_postfinality_min_age_seconds`` so a sender cannot
        refund out from under an in-flight release. All other statuses
        (completed/refunded/failed/...) cannot be refunded.

        v0.7.0 §B2: Added as the backend for the ``POST /bridge/unlock`` endpoint.
        The refund returns the locked amount (minus the fee already deducted at
        lock time) to the sender's balance. The fee is NOT refunded — it was
        consumed when the lock transaction was created.

        v0.7.3: chain_id selects the source-chain DB.
        """
        with self._session_for(chain_id or str(getattr(settings, "chain_id", "") or "")) as session:
            record = session.get(CrossChainTransfer, transfer_id)
            if not record:
                raise ValueError(f"Transfer not found: {transfer_id}")
            if record.status not in ("pending", "locked", "confirmed"):
                raise ValueError(f"Transfer cannot be refunded in status '{record.status}'")
            if record.sender != sender:
                raise ValueError("Only the original sender can refund this transfer")

            self._check_refund_lock_sealed(session, record, transfer_id)
            self._check_refund_delay(record)

            # #2459/#2486: a sealed BRIDGE_RELEASE for this transfer on the
            # target chain means the payout already happened — refunding
            # would pay the sender twice. Reconcile the local row to
            # completed from chain evidence and refuse. When this node holds
            # no target-chain store the target chain's own bridge API is
            # asked via CHAIN_SYNC_SOURCES; an unreachable peer fails closed
            # for confirmed rows and stays time-gated for pending/locked.
            if record.target_chain:
                released_hit, release_hash, release_confirmed_at = self._refund_release_evidence(session, record, transfer_id)
                if released_hit:
                    record.status = "completed"
                    if release_hash and not record.target_tx_hash:
                        record.target_tx_hash = release_hash
                    if record.confirm_time is None:
                        record.confirm_time = release_confirmed_at or datetime.now(UTC)
                    session.add(record)
                    session.commit()
                    logger.error(
                        "Bridge transfer %s already released on %s (tx %s) — refusing refund that would double-pay",
                        transfer_id,
                        record.target_chain,
                        release_hash,
                    )
                    raise ValueError(f"Transfer {transfer_id} already released on target chain {record.target_chain}")

            if record.status == "confirmed":
                self._check_refund_postfinality_age(record)
                self._check_refund_release_liveness(record)

            # Return the locked amount to the sender (fee was already deducted at lock time)
            block_scoped = block_scoped_preregistered_for_next_block(session, record.source_chain)
            self._enforce_refund_signing_key(record, transfer_id, block_scoped)
            refund_nonce = self._refund_credit_legacy_nonce(session, record, block_scoped)

            # Create a BRIDGE_REFUND transaction record. #5008: the hash is
            # deterministic (like the release credit's) so a re-drive is
            # indistinguishable from the original submission — mempool.add
            # dedups by hash and _persist_rejected_txs flips a rejected row
            # back when the resubmission seals. The claim below then anchors
            # the exact credit hash as its death-proof input.
            refund_tx_hash = hashlib.sha256(f"{transfer_id}:refund:{record.source_chain}".encode()).hexdigest()
            # #5006: before the refund leg is emitted, claim the transfer in
            # the shared ledger — the same first-claim-wins mutex the release
            # lane takes. A conflict means a release is claimed or the
            # transfer already settled terminally: refuse rather than pay the
            # sender on top of a recipient payout. Unreachable fails closed
            # (the refund can be retried; a double-pay cannot be unpayed).
            self._claim_lane_or_raise(transfer_id, "refund", refund_tx_hash)
            self._apply_legacy_refund_row(session, record, transfer_id, refund_tx_hash, refund_nonce, block_scoped)
            self._submit_refund_mempool_credit(record, transfer_id, refund_tx_hash, refund_nonce, block_scoped)
            # #5008: block-scoped credits move the funds only when the refund
            # SEALS at apply — the row is 'refunding' until the finalizer sees
            # the sealed tx (or re-drives a dead one). The legacy path already
            # moved the sender balance above, so it keeps the terminal mark.
            record.status = "refunding" if block_scoped else "refunded"
            session.add(record)
            session.commit()

            transfer = self._pending_transfers.pop(transfer_id, None)
            if transfer:
                transfer.status = BridgeStatus.refunding if block_scoped else BridgeStatus.refunded
            else:
                transfer = self._build_transfer_from_record(record)
            logger.info(
                "Bridge transfer refunded: %s... returned %s to %s",
                transfer_id[:16],
                record.amount,
                record.sender[:20],
            )
            return transfer

    def get_bridge_balance(self, chain_id: str | None = None) -> dict[str, int]:
        """Get total locked amount per chain (sum of pending/locked transfers).

        Returns a dict mapping chain_id → total locked amount for that chain.
        If ``chain_id`` is provided, returns a single-key dict for that chain.
        """
        with self._session_for(chain_id or str(getattr(settings, "chain_id", "") or "")) as session:
            query = select(CrossChainTransfer).where(CrossChainTransfer.status.in_(["pending", "locked"]))  # type: ignore[attr-defined]
            if chain_id:
                query = query.where(CrossChainTransfer.source_chain == chain_id)
            records = session.exec(query).all()
            balances: dict[str, int] = {}
            for r in records:
                balances[r.source_chain] = balances.get(r.source_chain, 0) + r.amount
            if chain_id and chain_id not in balances:
                balances[chain_id] = 0
            return balances

    def batch_confirm(self, confirmations: list[dict[str, Any]]) -> list[BridgeTransfer | dict[str, Any]]:
        """Batch confirm multiple transfers.

        Each confirmation dict must contain: transfer_id, proof.
        Optional: confirmer, signature.

        Returns a list of results. Successful confirmations return BridgeTransfer;
        failures return a dict with 'transfer_id' and 'error' keys.
        """
        results: list[BridgeTransfer | dict[str, Any]] = []
        for c in confirmations:
            transfer_id = c.get("transfer_id", "")
            try:
                transfer = self.confirm_transfer(transfer_id, c["proof"])
                results.append(transfer)
            except _OPS_ERRORS as e:
                logger.warning("Batch confirm failed for transfer %s: %s", transfer_id, e)
                results.append({"transfer_id": transfer_id, "error": str(e)})
        return results
