"""Cross-chain bridge transfer — Chain-header sync, relayer worklist, finalizer loop, and ledger write-back."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import raiseload
from sqlmodel import select


from ..config import settings
from ..logger import get_logger
from ..metrics import metrics_registry
from ..models import Block, BridgeBlockHeader, CrossChainTransfer, Transaction
from ..state.state_transition import block_scoped_preregistered_for_next_block
from .bridge_base import BridgeBase, _OPS_ERRORS
from .bridge_types import BridgeStatus, BridgeTransfer

logger = get_logger(__name__)

# Share of ``bridge_finalizer_pass_timeout`` given to a pass's cooperative
# deadline. The deadline must fire *inside* the wait_for watchdog: equal
# budgets meant a pass that stopped on its own deadline still tripped the
# watchdog and was logged and counted as abandoned (BRIDGE-FINALIZER-
# DEADLINE-MARGIN-1). The watchdog stays the backstop for a pass that
# ignores the deadline entirely (wedged on a sqlite lock, say).
_FINALIZER_DEADLINE_FRACTION = 0.8


class BridgeTransferFinalizerMixin(BridgeBase):
    def _finalize_confirmed_transfers(self, chain_id: str, deadline: float | None = None) -> int:
        """Move 'confirmed' transfers to 'completed' once the release tx is in a block.

        A transfer is only considered finalised when the BRIDGE_RELEASE
        transaction has been sealed into a produced block on the target chain.
        """
        finalized = 0
        unsealed = 0
        with self._session_for(chain_id) as session:
            records = session.exec(
                select(CrossChainTransfer).where(
                    CrossChainTransfer.target_chain == chain_id,
                    CrossChainTransfer.status == "confirmed",
                    CrossChainTransfer.target_tx_hash.is_not(None),  # type: ignore[union-attr]
                )
            ).all()
            for record in records:
                if deadline is not None and time.monotonic() >= deadline:
                    logger.info(
                        "Bridge finalize for %s hit the pass deadline after %s finalized; deferring the rest",
                        chain_id,
                        finalized,
                    )
                    break
                tx = session.exec(
                    select(Transaction).where(
                        Transaction.chain_id == chain_id,
                        Transaction.tx_hash == record.target_tx_hash,
                        Transaction.block_height.is_not(None),  # type: ignore[union-attr]
                    )
                ).first()
                if not tx:
                    # #4443: heal records whose admitted credit carries a
                    # different hash than target_tx_hash (pre-#4430 time-based
                    # hashes, foreign relayers) — a SEALED release under any
                    # hash for this transfer_id completes the record.
                    healed_hash = self._sealed_release_hash_for_transfer(session, chain_id, record.transfer_id)
                    if healed_hash:
                        # No commit here: the completion path below commits
                        # the healed hash and 'completed' atomically, and an
                        # extra commit would expire ``record`` — the
                        # source-mirror block's expired-attribute reads then
                        # refresh it and silently revert the pending status.
                        record.target_tx_hash = healed_hash
                        session.add(record)
                        tx = session.exec(
                            select(Transaction).where(
                                Transaction.chain_id == chain_id,
                                Transaction.tx_hash == healed_hash,
                                Transaction.block_height.is_not(None),  # type: ignore[union-attr]
                            )
                        ).first()
                if not tx:
                    self._maybe_redrive_rejected_release(session, record, chain_id)
                    unsealed += 1
                    continue
                self._complete_release_record(session, record, chain_id)
                finalized += 1
        # #5271 done-when 2: correction sweep — a release the lane gave up on
        # (failed after exhaustion) that turns out to be in a block after all
        # is corrected through the one completion path. 'failed' re-enables the
        # source refund; left standing against a sealed release it is the
        # audit's exact double-pay — a refund for a release that was paid.
        failed_rows = session.exec(
            select(CrossChainTransfer).where(
                CrossChainTransfer.target_chain == chain_id,
                CrossChainTransfer.status == "failed",
                CrossChainTransfer.release_attempts > 0,
            )
        ).all()
        for record in failed_rows:
            if deadline is not None and time.monotonic() >= deadline:
                break
            healed_hash = self._sealed_release_hash_for_transfer(session, chain_id, record.transfer_id)
            if not healed_hash:
                continue
            if record.target_tx_hash != healed_hash:
                record.target_tx_hash = healed_hash
                session.add(record)
            self._clear_release_absence(record.transfer_id)
            logger.warning(
                "Bridge release for %s on %s is sealed in a block after all — correcting the exhausted "
                "row from failed to completed; the false death verdict is the #5271 gap-2 shape",
                record.transfer_id[:16],
                chain_id,
            )
            self._complete_release_record(session, record, chain_id)
        metrics_registry.set_gauge(f"bridge_transfers_confirmed_unsealed_{chain_id}", float(unsealed))
        return finalized

    def _complete_release_record(self, session: Any, record: CrossChainTransfer, chain_id: str) -> None:
        """Terminal completion of a release record: status, source mirror, ledger writeback.

        #5271: extracted so the pass-start seal hit, the decision-point
        re-read, and the correction sweep all complete through ONE path —
        the #2464 never-overwrite-refunded guard holds everywhere a release
        completes.
        """
        record.status = "completed"
        session.add(record)
        # Mirror the final state on the source chain — but only
        # from a non-terminal status. A source row already
        # 'refunded' means the same transfer was both refunded and
        # released (double pay, #2459); overwriting it with
        # 'completed' would erase the only local marker (#2464).
        try:
            with self._session_for(record.source_chain) as src_session:
                src_record = src_session.get(CrossChainTransfer, record.transfer_id)
                if src_record and src_record.status in ("pending", "locked", "confirmed"):
                    src_record.status = "completed"
                    src_record.target_tx_hash = record.target_tx_hash
                    src_record.proof_hash = record.proof_hash
                    src_record.confirm_time = record.confirm_time
                    src_session.add(src_record)
                    src_session.commit()
                elif src_record and src_record.status == "refunded":
                    metrics_registry.increment("bridge_finalizer_refunded_source_row_total")
                    logger.error(
                        "Bridge transfer %s finalized on %s but its source row on %s is 'refunded' "
                        "(source_tx=%s release_tx=%s) — possible double pay; leaving 'refunded' untouched",
                        record.transfer_id,
                        chain_id,
                        record.source_chain,
                        src_record.source_tx_hash,
                        record.target_tx_hash,
                    )
        except (SQLAlchemyError, OSError):
            logger.exception("Failed to update source-chain bridge record for %s", record.transfer_id)
        session.commit()
        # #696: mirror the terminal state in the shared ledger.
        self._ledger_writeback(
            record.transfer_id,
            "completed",
            target_tx_hash=record.target_tx_hash,
            proof_hash=record.proof_hash,
            confirm_time=record.confirm_time,
        )
        in_memory = self._pending_transfers.get(record.transfer_id)
        if in_memory:
            in_memory.status = BridgeStatus.completed
            in_memory.target_tx_hash = record.target_tx_hash
            in_memory.confirm_time = record.confirm_time

    def _sealed_release_hash_for_transfer(self, session: Any, chain_id: str, transfer_id: str) -> str | None:
        """#4443: ``tx_hash`` of a SEALED ``BRIDGE_RELEASE`` for ``transfer_id``.

        The finalizer normally resolves the release by ``target_tx_hash``;
        records whose admitted credit carries a different hash (pre-#4430
        time-based hashes, foreign relayers) never seal under it. A sealed
        release under ANY hash for this ``transfer_id`` completes the
        record — the transfer's funds did move.
        """
        tid_col = Transaction.payload["transfer_id"].as_string()
        row = session.exec(
            select(Transaction)
            .where(
                Transaction.chain_id == chain_id,
                Transaction.type == "BRIDGE_RELEASE",
                Transaction.status != "rejected",
                Transaction.block_height.is_not(None),  # type: ignore[union-attr]
                tid_col == transfer_id,
            )
            .order_by(Transaction.block_height)  # type: ignore[arg-type]
            .limit(1)
        ).first()
        return str(row.tx_hash) if row is not None else None

    def _mempool_has_tx_hash(self, chain_id: str, tx_hash: str) -> bool:
        """True when the chain's mempool still carries ``tx_hash``.

        A mempool probe failure answers True — the credit may be alive, and
        skipping a re-drive is always safe (the gauge still counts the
        record as unsealed for the alert path).
        """
        try:
            from ..mempool import get_mempool

            for entry in get_mempool().list_transactions(chain_id=chain_id):
                if entry.tx_hash == tx_hash:
                    return True
        except _OPS_ERRORS:
            logger.debug("Mempool probe failed for %s", tx_hash[:16], exc_info=True)
            return True
        return False

    def _mark_refunded_sealed(self, session: Any, record: CrossChainTransfer, chain_id: str) -> None:
        """Terminal refund flip — the refund credit is in a block, the sender was repaid.

        #5271: extracted so the pass-start seal hit, the decision-point
        re-read, and the correction sweep all flip through ONE path — the
        #5008 terminal writeback the claim mutex is built around lands
        everywhere a refund completes.
        """
        record.status = "refunded"
        session.add(record)
        session.commit()
        refund_tx_hash = hashlib.sha256(f"{record.transfer_id}:refund:{record.source_chain}".encode()).hexdigest()
        # #5008: the terminal writeback the claim mutex is built
        # around — once 'refunded' lands on the shared ledger the
        # release lane can never claim again, closing the lapse
        # window at the source (#5059 consumes this).
        self._ledger_writeback(record.transfer_id, "refunded", target_tx_hash=refund_tx_hash)
        logger.info(
            "Bridge refund for %s sealed on %s — transfer marked refunded",
            record.transfer_id[:16],
            chain_id,
        )

    def _finalize_refunding_transfers(self, chain_id: str, deadline: float | None = None) -> int:
        """Move 'refunding' transfers to 'refunded' once the refund tx seals.

        #5008: a block-scoped refund only moves the sender's funds when the
        BRIDGE_REFUND seals at apply, so the row waits in 'refunding'. A
        credit rejected at apply or lost before sealing is re-driven under
        the same deterministic hash; exhaustion reopens the row to
        'pending' — terminal marks would brick the sender's locked funds
        with no recourse, and 'pending' restores the pre-refund gates. The
        seal-flip also writes 'refunded' to the shared ledger (the terminal
        write the claim mutex enforces lane-consistency on), and the refund
        claim is renewed while the leg is in flight so the lease cannot
        lapse underneath a live credit.
        """
        flipped = 0
        unsealed = 0
        with self._session_for(chain_id) as session:
            records = session.exec(
                select(CrossChainTransfer).where(
                    CrossChainTransfer.source_chain == chain_id,
                    CrossChainTransfer.status == "refunding",
                )
            ).all()
            sealed = self._sealed_transfer_index(chain_id, "BRIDGE_REFUND", {r.transfer_id for r in records})
            for record in records:
                if deadline is not None and time.monotonic() >= deadline:
                    logger.info(
                        "Bridge refund-finalize for %s hit the pass deadline after %s flipped; deferring the rest",
                        chain_id,
                        flipped,
                    )
                    break
                if record.transfer_id in sealed:
                    self._mark_refunded_sealed(session, record, chain_id)
                    flipped += 1
                    continue
                unsealed += 1
                self._maybe_redrive_rejected_refund(session, record, chain_id)
        # #5271 done-when 2: correction sweep — a refund the lane gave up on
        # (reopened to pending after exhaustion) whose credit turns out to be
        # in a block after all is corrected through the one flip path.
        # 'pending' re-enables the release lane; left standing against a
        # sealed refund it is the audit's exact double-pay.
        reopened = session.exec(
            select(CrossChainTransfer).where(
                CrossChainTransfer.source_chain == chain_id,
                CrossChainTransfer.status == "pending",
                CrossChainTransfer.refund_attempts > 0,
            )
        ).all()
        for record in reopened:
            if deadline is not None and time.monotonic() >= deadline:
                break
            if record.transfer_id not in self._sealed_transfer_index(chain_id, "BRIDGE_REFUND", {record.transfer_id}):
                continue
            self._clear_refund_absence(record.transfer_id)
            logger.warning(
                "Bridge refund for %s on %s is sealed in a block after all — correcting the exhausted "
                "row from pending to refunded; the false death verdict is the #5271 gap-2 shape",
                record.transfer_id[:16],
                chain_id,
            )
            self._mark_refunded_sealed(session, record, chain_id)
        metrics_registry.set_gauge(f"bridge_transfers_refunding_unsealed_{chain_id}", float(unsealed))
        return flipped

    def _renew_refund_claim(self, record: CrossChainTransfer, chain_id: str, refund_tx_hash: str) -> bool:
        """Renew the refund claim before re-emitting; False means skip this pass (#5008).

        Mirror of ``_renew_release_claim``: the lease only lapses when the
        lane went quiet, so a live re-drive loop renewing keeps the mutex
        held for the whole retry window — and a conflict here means the
        release lane fairly claimed after a lapse, in which case re-emitting
        the credit is exactly the double-pay the mutex exists to prevent.
        Unreachable skips the pass fail-closed; the next one retries.
        Unconfigured keeps pre-ledger behaviour.
        """
        try:
            from .bridge_ledger import claim_transfer, ledger_enabled

            if not ledger_enabled():
                return True
            verdict, _row = claim_transfer(record.transfer_id, "refund", tx_hash=refund_tx_hash)
            if verdict == "conflict":
                logger.error(
                    "Bridge refund re-drive for %s on %s stopped: the shared ledger shows the transfer "
                    "claimed for the release lane — re-emitting could double-pay",
                    record.transfer_id[:16],
                    chain_id,
                )
                return False
            if verdict == "unreachable":
                logger.warning(
                    "Bridge refund re-drive for %s on %s deferred: shared ledger unreachable (fail-closed)",
                    record.transfer_id[:16],
                    chain_id,
                )
                return False
            return True
        except Exception:  # noqa: BLE001
            logger.exception("Bridge refund re-drive claim renewal failed for %s", record.transfer_id)
            return False

    def _maybe_redrive_rejected_refund(self, session: Any, record: CrossChainTransfer, chain_id: str) -> None:
        """#5008: re-drive a refunding transfer whose refund credit died at apply.

        Mirrors ``_maybe_redrive_rejected_release``: the deterministic hash
        makes the resubmission indistinguishable from the original credit,
        attempts are capped and spaced, and only the block-scoped path is
        eligible — legacy refunds moved the sender balance at refund time.
        'Dead' is decided by the mempool alone (#5059): the same-hash
        resubmission makes any individual transaction row's state
        meaningless for liveness.
        Exhaustion reopens the row to 'pending' rather than marking it
        terminal: the sender's funds are still locked, and a terminal row
        could never be refunded again. While the credit is alive in the
        mempool the refund claim is renewed so the lease cannot lapse
        mid-flight; before re-emitting, the claim is renewed as the gate —
        a conflict means the release lane fairly claimed after a lapse and
        re-emitting would double-pay.
        """
        refund_tx_hash = hashlib.sha256(f"{record.transfer_id}:refund:{record.source_chain}".encode()).hexdigest()
        if not block_scoped_preregistered_for_next_block(session, chain_id):
            return
        # #5059: proven dead means no credit for this refund is queued or
        # sealed — never that an older transaction row says 'rejected'. The
        # re-drive resubmits under the SAME deterministic hash, so a
        # re-queued credit is alive in the mempool independently of the row
        # an earlier broadcast attempt left behind; reading liveness from
        # that row reopens the transfer to 'pending' while the credit can
        # still seal, the claim stops renewing, the lease lapses, and the
        # release lane slips in — the exact double-pay the mutex exists to
        # prevent. The sealed case never reaches here (the caller flips on
        # sealed evidence first), so death is precisely mempool absence —
        # and the probe itself fails toward 'alive'.
        # #5229: liveness reads the mempool alone, and even then only through
        # a proven absence — the exact primitive the release side settled in
        # #5239, mirrored verbatim so the file carries ONE death semantics.
        # The proposer drains the pool while it builds a block; inside that
        # window a live refund credit is invisible. Reading death from the
        # first absence can reopen an attempts-exhausted row to 'pending'
        # while the credit is about to seal — the claim stops renewing, the
        # lease lapses, and the release lane slips in: the double-pay #5059
        # exists to prevent, reintroduced through the drain window. Death is
        # exactly 'absent AND the chain head advanced past the first absent
        # observation'; anything less certain fails toward alive.
        if self._mempool_has_tx_hash(chain_id, refund_tx_hash):
            self._clear_refund_absence(record.transfer_id)
            # The credit is alive in the mempool: renew the claim so the
            # 600s lease cannot lapse underneath a live leg — a lapse is
            # exactly the window the release lane could slip a claim into.
            # The result only drives logging here: the credit is already
            # emitted and cannot be un-sent either way.
            self._renew_refund_claim(record, chain_id, refund_tx_hash)
            return
        if not self._refund_absence_proven(session, chain_id, record.transfer_id):
            return
        # #5271 done-when 1: before the transfer is given up the blocks are
        # read once more — after the pool probe and the height read. The
        # pass-start sealed index is stale by now: a refund whose block
        # landed DURING this check is invisible to it, gone from the pool,
        # and the head has moved — every death signal agrees for a credit
        # sitting in a block. Re-driving burns an attempt toward a false
        # exhaustion; at the cap the reopen re-enables the release lane
        # against a sender already repaid — the audit's exact double-pay.
        if record.transfer_id in self._sealed_transfer_index(chain_id, "BRIDGE_REFUND", {record.transfer_id}):
            self._clear_refund_absence(record.transfer_id)
            logger.warning(
                "Bridge refund for %s on %s sealed mid-check — the pass-start index was stale; "
                "flipping refunded instead of acting on the false death verdict",
                record.transfer_id[:16],
                chain_id,
            )
            self._mark_refunded_sealed(session, record, chain_id)
            return
        self._act_on_proven_refund_death(session, record, chain_id, refund_tx_hash)

    def _act_on_proven_refund_death(
        self, session: Any, record: CrossChainTransfer, chain_id: str, refund_tx_hash: str
    ) -> None:
        """Re-drive or reopen a refund whose credit is proven dead (c901 split for #5271).

        Detection lives in the caller — mempool liveness, the absence proof,
        the decision-point block re-read; this is only the action: cap,
        spacing, claim renewal, re-emission. Splitting detection from action
        keeps each half legible — the death semantics are the part auditors
        read, and they no longer share a complexity budget with the mechanics.
        """
        attempts = int(record.refund_attempts or 0)
        max_attempts = int(getattr(settings, "bridge_refund_redrive_max_attempts", 5))
        if attempts >= max_attempts:
            record.status = "pending"
            session.add(record)
            session.commit()
            self._clear_refund_absence(record.transfer_id)
            metrics_registry.increment("bridge_finalizer_refund_redrive_exhausted_total")
            logger.critical(
                "ALERT: bridge refund for %s on %s rejected or lost %d times — row reopened to pending; "
                "the sender's funds remain locked and the refund can be retried, but the rejection cause "
                "(signing key, lock binding) needs operator attention",
                record.transfer_id[:16],
                chain_id,
                attempts,
            )
            return
        interval = float(getattr(settings, "bridge_refund_redrive_interval_seconds", 300))
        last = record.refund_last_attempt_at
        if last is not None:
            if last.tzinfo is None:
                last = last.replace(tzinfo=UTC)
            if (datetime.now(UTC) - last).total_seconds() < interval:
                return
        if not self._renew_refund_claim(record, chain_id, refund_tx_hash):
            return
        from ..state.bridge_credit import bridge_credit_private_key

        if not bridge_credit_private_key(record.source_chain):
            logger.warning(
                "Bridge refund for %s on %s is dead but this host cannot sign the re-drive "
                "(no bridge credit key) — row stays refunding until a keyed pass can resubmit",
                record.transfer_id[:16],
                chain_id,
            )
            return
        record.refund_attempts = attempts + 1
        record.refund_last_attempt_at = datetime.now(UTC)
        session.add(record)
        # Same deterministic inputs as refund_transfer: identical payload,
        # signature and tx_hash — the resubmission is indistinguishable
        # from the original credit.
        self._submit_refund_mempool_credit(record, record.transfer_id, refund_tx_hash, 0, True)
        session.commit()
        self._clear_refund_absence(record.transfer_id)
        logger.warning(
            "Re-drove rejected bridge refund for %s on %s (attempt %d/%d)",
            record.transfer_id[:16],
            chain_id,
            attempts + 1,
            max_attempts,
        )

    def _maybe_redrive_rejected_release(self, session: Any, record: CrossChainTransfer, chain_id: str) -> None:
        """#4443: re-drive a confirmed transfer whose release credit died at apply.

        A ``confirmed`` record's ``BRIDGE_RELEASE`` can be refused at apply
        (``status='rejected'`` row) or lost entirely (mempool eviction, node
        restart) — before this the record sat ``confirmed`` forever with the
        recipient unpaid. The finalizer now resubmits the credit under the
        same deterministic ``target_tx_hash``: ``mempool.add`` dedups by hash
        and ``_persist_rejected_txs`` flips a rejected row back when the
        resubmission seals. Attempts are capped and spaced; exhaustion marks
        the record ``failed`` — terminal, with the source row still
        refundable through the normal refund path.

        Only the block-scoped path is re-driven: its credit lives solely in
        the mempool under a deterministic hash. The legacy path already
        moved the recipient balance at confirm time, so a second submission
        would double-pay — a dead legacy credit stays gauge-only for the
        operator.
        """
        target_tx_hash = record.target_tx_hash
        if not target_tx_hash:
            return
        # #4460: the legacy-path guard keys on the RECORD's release path,
        # not the chain's current mode — a legacy confirm already moved the
        # recipient balance, so re-driving its credit double-pays even when
        # the chain now runs block-scoped. ``release_path`` is stamped at
        # confirm; rows confirmed before the stamp existed fall back to the
        # value-0 BRIDGE_RELEASE anchor row — the legacy signature, since
        # block-scoped credits persist value=release_amount at apply.
        if record.release_path == "legacy":
            return
        anchor = session.exec(
            select(Transaction).where(
                Transaction.chain_id == chain_id,
                Transaction.tx_hash == target_tx_hash,
            )
        ).first()
        if record.release_path is None and anchor is not None and anchor.value == 0:
            return
        if not block_scoped_preregistered_for_next_block(session, chain_id):
            return
        # #5239: liveness reads the mempool ALONE, and even then only through
        # a proven absence. The re-drive resubmits under the SAME deterministic
        # hash, so an old transaction row's 'rejected' says nothing about the
        # resubmission waiting in the mempool — it flips that very row back
        # when it seals — and a single absent reading can be the drain window:
        # the proposer removes the credit from the pool while it builds the
        # block, and until that block seals or aborts the credit is invisible
        # yet alive. Death is therefore exactly 'absent AND the chain head has
        # advanced past the height of the first absent observation' — the
        # seal/abort resolves the window and requeues synchronously, so a
        # credit that does not reappear across that boundary can no longer
        # seal. Anything less certain (first absence, unreadable height, a
        # stalled chain, a broken probe) fails toward alive: 'failed' is
        # terminal and re-enables the source refund, and a false verdict
        # there is the double-pay this lane exists to prevent.
        if self._mempool_has_tx_hash(chain_id, target_tx_hash):
            self._clear_release_absence(record.transfer_id)
            return
        if not self._release_absence_proven(session, chain_id, record.transfer_id):
            return
        # #5271 done-when 1: before the transfer is given up the blocks are
        # read once more — after the pool probe and the height read. A
        # release whose block landed DURING this check is invisible to the
        # pass-start lookup, gone from the pool, and the head has moved.
        # 'failed' re-enables the source refund — a refund for a release
        # that was paid is the audit's exact double-pay.
        healed_hash = self._sealed_release_hash_for_transfer(session, chain_id, record.transfer_id)
        if healed_hash:
            self._clear_release_absence(record.transfer_id)
            if record.target_tx_hash != healed_hash:
                record.target_tx_hash = healed_hash
                session.add(record)
            logger.warning(
                "Bridge release for %s on %s sealed mid-check — the pass-start lookup was stale; "
                "completing instead of acting on the false death verdict",
                record.transfer_id[:16],
                chain_id,
            )
            self._complete_release_record(session, record, chain_id)
            return
        self._act_on_proven_release_death(session, record, chain_id, target_tx_hash)

    def _act_on_proven_release_death(
        self, session: Any, record: CrossChainTransfer, chain_id: str, target_tx_hash: str
    ) -> None:
        """Re-drive or exhaust a release whose credit is proven dead (c901 split for #5271).

        Mirror of ``_act_on_proven_refund_death``: detection lives in the
        caller; this is only the action — cap, spacing, claim renewal,
        re-emission.
        """
        attempts = int(record.release_attempts or 0)
        max_attempts = int(getattr(settings, "bridge_release_redrive_max_attempts", 5))
        if attempts >= max_attempts:
            self._exhaust_redrive(session, record, chain_id, target_tx_hash, attempts)
            return
        interval = float(getattr(settings, "bridge_release_redrive_interval_seconds", 300))
        if not self._redrive_interval_elapsed(record, interval):
            return
        if not self._renew_release_claim(record, chain_id, target_tx_hash):
            return
        record.release_attempts = attempts + 1
        record.release_last_attempt_at = datetime.now(UTC)
        session.add(record)
        self._clear_release_absence(record.transfer_id)
        release_amount = record.release_amount if record.release_amount is not None else record.amount
        # Same deterministic inputs as confirm_transfer: identical payload,
        # signature and tx_hash — the resubmission is indistinguishable
        # from the original credit.
        self._submit_release_mempool_credit(
            record,
            record.transfer_id,
            record.proof_hash or "",
            release_amount,
            0,
            target_tx_hash,
            True,
        )
        session.commit()
        self._mirror_release_attempts_to_source(record)
        logger.warning(
            "Re-drove rejected bridge release for %s on %s (attempt %d/%d)",
            record.transfer_id[:16],
            chain_id,
            attempts + 1,
            max_attempts,
        )

    def _release_absence_proven(self, session: Any, chain_id: str, transfer_id: str) -> bool:
        """#5239: True only when the credit's mempool absence has outlived a sealed block.

        The first absent pass stamps the chain height; death requires a later
        pass to still find the credit absent with the head past that height.
        The window this proofs against is exactly one proposal round: drain
        removes the credit, and the seal/abort requeues it synchronously, so
        a head advance is the resolution of every window that could have
        hidden it. An unreadable height (exception, or no blocks yet) starts
        or extends no proof — the stamp is only taken once a height can be
        read, and uncertainty never produces a terminal verdict.
        """
        height = self._chain_head_height(session, chain_id)
        if height is None:
            return False
        proofs = self._release_absence_proofs()
        first = proofs.get(transfer_id)
        if first is None:
            proofs[transfer_id] = height
            return False
        return height > first

    def _clear_release_absence(self, transfer_id: str) -> None:
        """Drop the absence proof — the credit reappeared, was re-driven, or closed terminally."""
        self._release_absence_proofs().pop(transfer_id, None)

    def _refund_absence_proven(self, session: Any, chain_id: str, transfer_id: str) -> bool:
        """#5229: True only when the refund credit's mempool absence has outlived a sealed block.

        Verbatim mirror of ``_release_absence_proven`` with a SEPARATE proof
        map: the lanes never observe the same credit, and sharing a map
        keyed by transfer_id would let a stale release-lane stamp complete
        the refund lane's proof instantly — the false death the primitive
        exists to prevent.
        """
        height = self._chain_head_height(session, chain_id)
        if height is None:
            return False
        proofs = self._refund_absence_proofs()
        first = proofs.get(transfer_id)
        if first is None:
            proofs[transfer_id] = height
            return False
        return height > first

    def _clear_refund_absence(self, transfer_id: str) -> None:
        """Drop the refund absence proof — the credit reappeared, was re-driven, or the row closed."""
        self._refund_absence_proofs().pop(transfer_id, None)

    def _refund_absence_proofs(self) -> dict[str, int]:
        """The instance's transfer_id → first-absent-height map for the refund lane."""
        proofs: dict[str, int] | None = self.__dict__.get("_refund_absence_by_transfer")
        if proofs is None:
            proofs = {}
            self.__dict__["_refund_absence_by_transfer"] = proofs
        return proofs

    def _release_absence_proofs(self) -> dict[str, int]:
        """The instance's transfer_id → first-absent-height map (lazily built: the mixin has no __init__)."""
        proofs: dict[str, int] | None = self.__dict__.get("_release_absence_by_transfer")
        if proofs is None:
            proofs = {}
            self.__dict__["_release_absence_by_transfer"] = proofs
        return proofs

    @staticmethod
    def _chain_head_height(session: Any, chain_id: str) -> int | None:
        """The chain's sealed head height, or None when unreadable/no blocks — callers fail toward alive."""
        try:
            head = session.exec(select(func.max(Block.height)).where(Block.chain_id == chain_id)).first()
        except _OPS_ERRORS:
            logger.debug("chain head height probe failed for %s — absence unprovable this pass", chain_id, exc_info=True)
            return None
        return int(head) if head is not None else None

    @staticmethod
    def _redrive_interval_elapsed(record: CrossChainTransfer, interval: float) -> bool:
        """True when the re-drive spacing has passed since the last attempt (#4443 split for c901)."""
        last = record.release_last_attempt_at
        if last is None:
            return True
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        return (datetime.now(UTC) - last).total_seconds() >= interval

    def _exhaust_redrive(
        self, session: Any, record: CrossChainTransfer, chain_id: str, target_tx_hash: str, attempts: int
    ) -> None:
        """Mark a re-driven-out release ``failed`` — terminal, source stays refundable (#4443 split for c901)."""
        record.status = "failed"
        session.add(record)
        session.commit()
        self._clear_release_absence(record.transfer_id)
        metrics_registry.increment("bridge_finalizer_release_redrive_exhausted_total")
        logger.error(
            "Bridge release for %s on %s rejected %d times — marking failed; source funds remain locked for refund",
            record.transfer_id[:16],
            chain_id,
            attempts,
        )
        self._ledger_writeback(
            record.transfer_id,
            "failed",
            target_tx_hash=target_tx_hash,
            proof_hash=record.proof_hash,
        )

    def _renew_release_claim(self, record: CrossChainTransfer, chain_id: str, target_tx_hash: str) -> bool:
        """Renew the release claim before re-emitting; False means skip this pass (#5006).

        The lease only lapses when the lane went quiet, so a live re-drive
        loop renewing keeps the mutex held for the whole retry window — and
        a conflict here means the refund lane fairly claimed after a lapse,
        in which case re-emitting the credit is exactly the double-pay the
        mutex exists to prevent. Unreachable skips the pass fail-closed; the
        next one retries. Unconfigured keeps pre-ledger behaviour.
        """
        try:
            from .bridge_ledger import claim_transfer, ledger_enabled

            if not ledger_enabled():
                return True
            verdict, _row = claim_transfer(record.transfer_id, "release", tx_hash=target_tx_hash)
            if verdict == "conflict":
                logger.error(
                    "Bridge release re-drive for %s on %s stopped: the shared ledger shows the transfer "
                    "claimed for the refund lane — re-emitting could double-pay",
                    record.transfer_id[:16],
                    chain_id,
                )
                return False
            if verdict == "unreachable":
                logger.warning(
                    "Bridge release re-drive for %s on %s deferred: shared ledger unreachable (fail-closed)",
                    record.transfer_id[:16],
                    chain_id,
                )
                return False
            return True
        except Exception:  # noqa: BLE001
            logger.exception("Bridge release re-drive claim renewal failed for %s", record.transfer_id)
            return False

    def _mirror_release_attempts_to_source(self, record: CrossChainTransfer) -> None:
        """#4459: copy the re-drive stamps onto the source-chain row.

        ``refund_transfer`` gates on the SOURCE store's row, but the stamps
        live on the target-chain copy — without the mirror a re-driven
        release is invisible to the refund age check and a refund can be
        admitted while the credit is still being retried. Mirrors the same
        fields the completion path mirrors (status write-back precedent).
        """
        source_chain = record.source_chain
        if not source_chain or source_chain == record.target_chain:
            return
        try:
            with self._session_for(source_chain) as src_session:
                src_record = src_session.get(CrossChainTransfer, record.transfer_id)
                if src_record is None:
                    return
                src_record.release_attempts = record.release_attempts
                src_record.release_last_attempt_at = record.release_last_attempt_at
                src_session.add(src_record)
                src_session.commit()
        except (SQLAlchemyError, OSError) as e:
            logger.warning(
                "Failed to mirror bridge release re-drive state for %s to %s: %s",
                record.transfer_id[:16],
                source_chain,
                e,
            )

    def _known_chains(self) -> list[str]:
        """All chain IDs this node may hold bridge state for.

        Union of ``supported_chains`` (locally produced/followed chains),
        ``bridge_supported_chains`` (chains the bridge is configured to
        serve) and the node's default ``chain_id``.
        """
        seen: set[str] = set()
        for raw in (
            getattr(settings, "supported_chains", ""),
            getattr(settings, "bridge_supported_chains", ""),
            str(getattr(settings, "chain_id", "") or ""),
        ):
            for chain in str(raw or "").split(","):
                chain = chain.strip()
                if chain:
                    seen.add(chain)
        return sorted(seen)

    def _chain_db_ready(self, chain_id: str) -> bool:
        """True when this node holds an initialized bridge store for ``chain_id``.

        ``bridge_supported_chains`` may list chains produced by other nodes;
        this node holds no store for those, and the db layer refuses to
        create or open one. Probe the file's existence, mark the chain
        unavailable, and let the finalizer skip it — transfers targeting it
        keep their honest non-terminal state.

        The negative verdict is re-probed every
        ``bridge_chain_unavailable_retry_seconds`` (default 300): a probe that
        failed on a transient condition (store file not yet created, sqlite
        lock held by the producing process during startup) must not silence
        the chain for the rest of the process's lifetime — a permanent cache
        entry is exactly how a finalizer pass goes quiet with only a single
        INFO line to show for it.
        """
        # #4595: a chain declared deliberately unfollowed on this node is
        # absent by design — skip the probe quietly instead of logging a
        # missing-store INFO once per process restart forever.
        unfollowed = {c.strip() for c in str(getattr(settings, "bridge_unfollowed_chains", "") or "").split(",") if c.strip()}
        if chain_id in unfollowed:
            logger.debug(
                "Bridge chain %s deliberately unfollowed on this node (bridge_unfollowed_chains); skipping finalizer passes",
                chain_id,
            )
            return False
        unavailable = getattr(self, "_unavailable_bridge_chains", None)
        if unavailable is None:
            self._unavailable_bridge_chains: dict[str, float] = {}
            unavailable = self._unavailable_bridge_chains
        retry_after = float(getattr(settings, "bridge_chain_unavailable_retry_seconds", 300))
        failed_at = unavailable.get(chain_id)
        if failed_at is not None and (time.monotonic() - failed_at) < retry_after:
            return False
        try:
            with self._session_for(chain_id) as session:
                # Select the full row, not a single column: a stale DB may
                # have the table without GAP-47 columns (release_amount etc.)
                # and only a full-row select detects that.
                session.exec(select(CrossChainTransfer).limit(1)).first()
            if failed_at is not None:
                unavailable.pop(chain_id, None)
                logger.info(
                    "Bridge store for chain %s became available on re-probe; resuming finalizer passes for it",
                    chain_id,
                )
            return True
        except (SQLAlchemyError, OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError) as e:
            unavailable[chain_id] = time.monotonic()
            log = logger.debug if failed_at is not None else logger.info
            log(
                "Bridge store for chain %s is not initialized on this node (%s); "
                "skipping it in finalizer passes — transfers targeting it stay pending",
                chain_id,
                e,
            )
            return False

    def _sync_local_chain_headers(self, chain_id: str, deadline: float | None = None) -> int:
        """Store bridge block headers for locally known blocks of ``chain_id``.

        GAP-47: the bridge proof path needs stored ``BridgeBlockHeader`` rows
        to verify finality, but nothing ever populated them — the RPC intake
        endpoint is admin-gated and no internal caller existed. A node that
        produces (or fully syncs) a chain already holds the authoritative
        signed headers in its ``block`` table, so mirror them into
        ``bridge_block_header`` here. ``store_block_header`` derives
        confirmation counts and finality from stored data, so this also makes
        ``_check_finality_for_transfer`` reachable for real transfers.
        """
        # #1290: single writer per chain. Every app-lifespan process (each
        # --workers uvicorn process of the RPC and island-RPC units) runs this
        # mirror against the same chain.db; the flock lets one mirror at a
        # time and the rest skip to the next pass.
        with self._bridge_header_writer_lock(chain_id) as is_writer:  # type: ignore[attr-defined]
            if not is_writer:
                logger.debug(
                    "Bridge header sync for %s skipped: another process holds the writer lock",
                    chain_id,
                )
                return 0
            with self._session_for(chain_id) as session:
                try:
                    head = session.exec(
                        select(Block).where(Block.chain_id == chain_id).order_by(Block.height.desc()).limit(1)  # type: ignore[attr-defined]
                    ).first()
                # head probe failure reports height 0
                except Exception as e:  # noqa: BLE001
                    logger.debug("bridge head probe failed for %s: %s", chain_id, type(e).__name__)
                    return 0
                if head is None:
                    return 0
                last_stored = session.exec(
                    select(BridgeBlockHeader.height)
                    .where(BridgeBlockHeader.chain_id == chain_id)
                    .order_by(BridgeBlockHeader.height.desc())  # type: ignore[attr-defined]
                    .limit(1)
                ).first()
                finality_blocks = int(getattr(settings, "bridge_finality_blocks", 6))
                if last_stored is None:
                    # First run: backfill only the recent finality window — older
                    # headers cannot become relevant to a pending transfer and a
                    # full-history backfill would needlessly grow the table.
                    start_height = max(0, head.height - 2 * finality_blocks - 5)
                else:
                    start_height = int(last_stored) + 1
                # Bounded per pass: an unbounded select loads every block from the
                # gap start to the chain head into memory at once, and a node that
                # has been down long enough for that to matter is exactly the node
                # that cannot afford it. A host behind by more than one batch
                # catches up over successive passes rather than in one, which still
                # converges with room to spare: 500 headers every
                # ``bridge_monitor_interval`` (60s) against roughly one block a
                # minute of production. Both halves -- the bound and the
                # convergence -- are pinned by test_bridge_header_sync_bound.py.
                batch = max(1, int(getattr(settings, "bridge_header_sync_batch", 500)))
                new_blocks = session.exec(
                    # Only header fields are stored below — suppress the selectin
                    # transactions/receipts eager-loads, they are wasted work here.
                    select(Block)
                    .options(raiseload("*"))
                    .where(Block.chain_id == chain_id, Block.height >= start_height)
                    .order_by(Block.height.asc())  # type: ignore[attr-defined]
                    .limit(batch)
                ).all()
                # #1305: the resume-at-last_stored sync never revisits stored
                # rows, so a fork heal leaves mirror rows holding the orphaned
                # hash forever. Re-verify the recent window against the
                # canonical block table each pass and repair mismatches via
                # the update-capable store path (the batch path skips
                # existing heights, so it cannot repair).
                verify_window = max(1, int(getattr(settings, "bridge_header_verify_window", 128)))
                verify_floor = max(0, int(head.height) - verify_window)
                mirror_rows = session.exec(
                    select(BridgeBlockHeader.height, BridgeBlockHeader.hash).where(
                        BridgeBlockHeader.chain_id == chain_id,
                        BridgeBlockHeader.height >= verify_floor,
                    )
                ).all()
                canonical_rows = session.exec(
                    select(Block.height, Block.hash).where(
                        Block.chain_id == chain_id,
                        Block.height >= verify_floor,
                    )
                ).all()
                canonical_hash = {int(height): str(block_hash).lower() for height, block_hash in canonical_rows}
                stale_rows = [
                    (int(mirror_height), str(mirror_hash))
                    for mirror_height, mirror_hash in mirror_rows
                    if canonical_hash.get(int(mirror_height)) != str(mirror_hash).lower()
                ][:batch]
        stored = self._store_new_block_headers(chain_id, new_blocks, deadline)
        self._repair_stale_chain_headers(chain_id, stale_rows, deadline)
        return stored

    def _repair_stale_chain_headers(
        self, chain_id: str, stale_rows: list[tuple[int, str]], deadline: float | None = None
    ) -> int:
        """Repair mirror rows whose hash diverged from the canonical block (#1305).

        Runs after the new-header store, outside the writer flock — same
        position as the store itself, which relies on skip-existing plus the
        header lock retry rather than the flock for write safety. Repairs go
        through ``_store_block_header_once`` because it updates existing rows;
        ``_store_header_batch`` would skip them. Bounded by the caller's slice
        and the pass deadline; each repair is rare (fork heals only).
        """
        if not stale_rows:
            return 0
        repaired = 0
        with self._session_for(chain_id) as session:
            canonical = session.exec(
                select(Block)
                .options(raiseload("*"))
                .where(
                    Block.chain_id == chain_id,
                    Block.height.in_([height for height, _ in stale_rows]),  # type: ignore[attr-defined]
                )
            ).all()
        blocks_by_height = {int(block.height): block for block in canonical}
        for height, mirror_hash in stale_rows:
            if deadline is not None and time.monotonic() >= deadline:
                logger.info(
                    "Bridge header repair for %s hit the pass deadline after %s repairs; deferring the rest",
                    chain_id,
                    repaired,
                )
                break
            block = blocks_by_height.get(height)
            if block is None:
                # Mirror row with no canonical block at that height — cannot
                # repair without authoritative data; leave for investigation.
                logger.warning(
                    "Bridge header row for %s height %s has no canonical block; skipping repair",
                    chain_id,
                    height,
                )
                continue
            try:
                self._run_with_header_lock_retry(  # type: ignore[attr-defined]
                    lambda b=block: self._store_block_header_once(self._block_header_payload(b)),  # type: ignore[attr-defined]
                    chain_id,
                    deadline,
                )
            except _OPS_ERRORS:
                logger.exception("Failed to repair stale bridge header for %s at height %s", chain_id, height)
                continue
            repaired += 1
            metrics_registry.increment("bridge_header_stale_rows_repaired_total")
            logger.warning(
                "Repaired stale bridge header for %s at height %s: mirror had %s, canonical is %s",
                chain_id,
                height,
                mirror_hash,
                block.hash,
            )
        return repaired

    @staticmethod
    def _block_header_payload(block: Any) -> dict[str, Any]:
        """Header fields mirrored from a canonical block row (store + repair share this)."""
        return {
            "chain_id": block.chain_id,
            "height": block.height,
            "hash": block.hash,
            "parent_hash": block.parent_hash,
            "proposer": block.proposer,
            "state_root": block.state_root or "",
            "bridge_state_root": block.bridge_state_root or "",
            "signature": block.signature or "",
        }

    def _store_new_block_headers(self, chain_id: str, new_blocks: Any, deadline: float | None = None) -> int:
        """Store selected blocks as bridge headers in commit_batch-sized transactions."""
        stored = 0
        commit_batch = max(1, int(getattr(settings, "bridge_header_commit_batch", 50)))
        pending: list[dict] = []
        for block in new_blocks:
            if deadline is not None and time.monotonic() >= deadline:
                logger.info(
                    "Bridge header sync for %s hit the pass deadline after %s stored; committing and deferring the rest",
                    chain_id,
                    stored,
                )
                break
            pending.append(self._block_header_payload(block))
            if len(pending) >= commit_batch:
                if not self._flush_header_batch(chain_id, pending, block.height, deadline):
                    pending.clear()
                    break
                stored += len(pending)
                pending.clear()
        if pending and self._flush_header_batch(chain_id, pending, None, deadline):
            stored += len(pending)
        return stored

    def _flush_header_batch(
        self, chain_id: str, pending: list[dict], at_height: int | None, deadline: float | None = None
    ) -> bool:
        """One commit for a pending header batch; False means the caller should stop.

        #1290: a sqlite "database is locked" retries with capped backoff
        (bounded by the pass deadline) instead of dropping the batch on the
        first busy_timeout expiry; non-lock errors keep the old fail-fast.
        """
        try:
            self._run_with_header_lock_retry(lambda: self._store_header_batch(chain_id, pending), chain_id, deadline)  # type: ignore[attr-defined]
        except _OPS_ERRORS:
            # at_height is None for the trailing partial flush, so name the batch itself.
            logger.exception(
                "Failed to store bridge header batch for %s at height=%s (batch %s..%s, %d headers)",
                chain_id,
                at_height,
                pending[0]["height"],
                pending[-1]["height"],
                len(pending),
            )
            return False
        return True

    def _ledger_register(self, record: CrossChainTransfer) -> None:
        """Best-effort write-through registration with the shared ledger (#696).

        No-op when ``BRIDGE_LEDGER_URL`` is unset; failures are logged inside
        the client and never propagate — the local row is the fallback.
        """
        try:
            from .bridge_ledger import ledger_enabled, register_transfer

            if ledger_enabled():
                register_transfer(record)
        # shared-ledger client is httpx + lazy import; best-effort by design
        except Exception:  # noqa: BLE001
            logger.exception("Bridge ledger register failed for %s", record.transfer_id)

    def _ledger_writeback(
        self,
        transfer_id: str,
        status: str,
        target_tx_hash: str | None = None,
        proof_hash: str | None = None,
        confirm_time: datetime | None = None,
    ) -> None:
        """Best-effort status writeback to the shared ledger (#696).

        ``confirm_time`` propagates the producing chain's release timestamp
        to ledger hosts that hold no target-chain store (#2469) — the ledger
        status route applies it even on same-status writebacks.
        """
        try:
            from .bridge_ledger import ledger_enabled, write_status

            if ledger_enabled():
                write_status(
                    transfer_id,
                    status,
                    target_tx_hash=target_tx_hash,
                    proof_hash=proof_hash,
                    confirm_time=confirm_time,
                )
        # shared-ledger client is httpx + lazy import; best-effort by design
        except Exception:  # noqa: BLE001
            logger.exception("Bridge ledger status writeback failed for %s", transfer_id)

    def _ledger_local_record(self, row: dict[str, Any]) -> CrossChainTransfer | None:
        """Materialise a service-side pending row into the local source-chain store.

        ``build_proof``/``confirm_transfer`` read the ``CrossChainTransfer``
        record from the local store of the transfer's source chain; a row that
        only exists in the shared ledger would otherwise relay as "Transfer
        not found". The upsert is keyed on ``transfer_id`` and never overwrites
        a row the local store already holds.
        """
        transfer_id = str(row.get("transfer_id") or "")
        source_chain = str(row.get("source_chain") or "")
        if not transfer_id or not source_chain:
            return None
        try:
            with self._session_for(source_chain) as session:
                record = session.get(CrossChainTransfer, transfer_id)
                if record is None:
                    lock_time = row.get("lock_time")
                    record = CrossChainTransfer(
                        transfer_id=transfer_id,
                        source_chain=source_chain,
                        target_chain=str(row.get("target_chain") or ""),
                        sender=str(row.get("sender") or ""),
                        recipient=str(row.get("recipient") or ""),
                        amount=int(row.get("amount") or 0),
                        asset=str(row.get("asset") or "native"),
                        status="pending",
                        source_tx_hash=row.get("source_tx_hash") or transfer_id,
                        lock_time=datetime.fromisoformat(lock_time) if isinstance(lock_time, str) else None,
                        release_amount=row.get("release_amount"),
                    )
                    session.add(record)
                    session.commit()
                    session.refresh(record)
                return record
        except _OPS_ERRORS:
            logger.exception("Bridge relayer: failed to materialise ledger row %s locally", transfer_id[:16])
            return None

    def _pending_worklist(self, chain_id: str, own_chain: str) -> list[BridgeTransfer]:
        """Relayer worklist for source chain ``chain_id``.

        #696: when ``BRIDGE_LEDGER_URL`` is set the list comes from the shared
        ledger's ``GET /pending?target_chain=<own_chain>`` instead of the local
        ``status='pending'`` scan — an unreachable service yields an empty list
        (skip the pass). Unset URL = today's local-scan behaviour.
        """
        from .bridge_ledger import fetch_pending, ledger_enabled

        if not ledger_enabled():
            return [
                t for t in self.list_pending_transfers(chain_id) if t.source_chain == chain_id and t.target_chain == own_chain
            ]
        rows = fetch_pending(own_chain)
        if rows is None:
            return []
        worklist: list[BridgeTransfer] = []
        for row in rows:
            if row.get("source_chain") != chain_id:
                continue
            record = self._ledger_local_record(row)
            if record is not None and record.status == "pending":
                worklist.append(self._build_transfer_from_record(record))
        return worklist

    def _relay_pending_transfers(self, chain_id: str, deadline: float | None = None) -> int:
        """Confirm pending source-chain transfers whose lock has finality.

        GAP-47 relayer: for each transfer locked on ``chain_id``, once the
        lock transaction is sealed in a block and that block's stored header
        has enough confirmations, build the real Merkle proof and run the
        normal ``confirm_transfer`` verification + release path. Transfers
        that cannot yet settle (lock unsealed, finality pending, validator
        set missing) stay ``pending`` — the honest intermediate state.

        Scope (#662): this process only relays transfers whose target is its
        OWN ``settings.chain_id``. ``confirm_transfer`` queues the
        BRIDGE_RELEASE into this process's mempool, and only the proposer of
        this node's own chain drains that mempool — relaying a transfer that
        targets another chain would mint a release tx no block producer ever
        seals, stranding the lock. A bc-2 rpc therefore relays only
        bc-2-target transfers and an island rpc only island-target ones; the
        rpc of the target chain sees the pending row because it follows the
        source chain's store.
        """
        relayed = 0
        own_chain = str(getattr(settings, "chain_id", "") or "")
        pending = self._pending_worklist(chain_id, own_chain)
        for transfer in pending:
            if deadline is not None and time.monotonic() >= deadline:
                logger.info(
                    "Bridge relayer for %s hit the pass deadline after %s relayed; deferring the rest",
                    chain_id,
                    relayed,
                )
                break
            if not self._chain_db_ready(transfer.target_chain):
                # The release must be written to the target chain's store;
                # when this node does not host it, the transfer keeps its
                # honest pending/locked state instead of erroring each pass.
                logger.debug(
                    "Bridge relayer: target store for %s unavailable here; %s stays pending",
                    transfer.target_chain,
                    transfer.transfer_id[:16],
                )
                continue
            try:
                proof = self.build_proof(transfer.transfer_id, source_chain=chain_id)
            except ValueError as e:
                # Lock not sealed into a block yet, or the source block is not
                # available — normal intermediate state, retry next pass.
                logger.debug("Bridge relayer: %s not ready for confirm: %s", transfer.transfer_id[:16], e)
                continue
            except _OPS_ERRORS:
                logger.exception("Bridge relayer: failed to build proof for %s", transfer.transfer_id[:16])
                continue
            try:
                confirmed = self.confirm_transfer(transfer.transfer_id, proof)
                relayed += 1
                # #696: monotonic writeback to the shared ledger so the row
                # the relayer consumed leaves the pending worklist.
                self._ledger_writeback(
                    transfer.transfer_id,
                    "confirmed",
                    target_tx_hash=confirmed.target_tx_hash,
                    proof_hash=hashlib.sha256(json.dumps(proof, sort_keys=True).encode()).hexdigest(),
                    confirm_time=confirmed.confirm_time,
                )
            except ValueError as e:
                # Finality/threshold/validator-set failures stay pending; the
                # record keeps its honest state and we retry next interval.
                logger.debug("Bridge relayer: confirm for %s rejected: %s", transfer.transfer_id[:16], e)
            except _OPS_ERRORS:
                logger.exception("Bridge relayer: confirm failed for %s", transfer.transfer_id[:16])
        return relayed

    def _report_abandoned_pass(self, abandoned: dict[str, int], chain_id: str, pass_timeout: float) -> None:
        """Count consecutive watchdog abandonments per chain; CRITICAL on repeats —
        an abandoned to_thread worker cannot be cancelled, so back-to-back
        abandonments mean the pass is wedged or too big to finish."""
        streak = abandoned.get(chain_id, 0) + 1
        abandoned[chain_id] = streak
        if streak >= 2:
            logger.critical(
                "Bridge finalizer pass for chain %s abandoned %d consecutive times (>%ss each); worker threads cannot be cancelled — investigate the pass work or the writer it waits on",
                chain_id,
                streak,
                pass_timeout,
            )
        else:
            logger.error(
                "Bridge finalizer pass for chain %s exceeded %ss; worker thread abandoned, other chains continue",
                chain_id,
                pass_timeout,
            )

    async def start_finalizer(self) -> None:
        """Background loop that finalises bridge releases once they are block-sealed.

        Each pass (every ``bridge_monitor_interval`` seconds) runs three real
        phases on every known chain (GAP-47):
        1. mirror newly produced/synced block headers into the bridge header
           table so proofs have a finality anchor,
        2. relay pending transfers: build their Merkle proof and run the
           standard confirm path once the lock has finality,
        3. mark confirmed transfers ``completed`` once the release tx is
           sealed on the target chain.

        Each pass runs on a worker thread, never on the event loop -- see the
        comment on the call below.
        """
        interval = getattr(settings, "bridge_monitor_interval", 60)
        relayer_enabled = getattr(settings, "bridge_relayer_enabled", True) and getattr(
            settings, "bridge_release_enabled", False
        )
        # Chains whose worker-thread pass has not returned yet. to_thread
        # cannot be cancelled once running: a pass that blocks inside sqlite
        # (the producing process holding a write lock, or a long backfill
        # commit at ~0.75 headers/second) would otherwise stall the whole
        # loop — every later chain's phases go silent with nothing logged,
        # which is how a relay phase can never fire while the loop looks
        # healthy. Each pass gets ``bridge_finalizer_pass_timeout`` seconds;
        # on timeout the worker is abandoned (marked in-flight so passes for
        # the same chain never stack) and the loop moves on to the next chain.
        pass_timeout = float(getattr(settings, "bridge_finalizer_pass_timeout", 900))
        inflight = getattr(self, "_finalizer_inflight", None)
        if inflight is None:
            self._finalizer_inflight: set[str] = set()
            inflight = self._finalizer_inflight
        abandoned = getattr(self, "_finalizer_abandoned", None)
        if abandoned is None:
            self._finalizer_abandoned: dict[str, int] = {}
            abandoned = self._finalizer_abandoned
        while True:
            try:
                for chain_id in self._known_chains():
                    if chain_id in inflight:
                        logger.debug(
                            "Bridge finalizer pass for chain %s still running in a worker thread; skipping",
                            chain_id,
                        )
                        continue
                    inflight.add(chain_id)

                    deadline = time.monotonic() + pass_timeout * _FINALIZER_DEADLINE_FRACTION

                    def _run(cid: str = chain_id, pass_deadline: float = deadline) -> None:
                        # The mark is cleared inside the worker so it is
                        # released when the pass actually returns — not when
                        # wait_for gave up on it — which keeps two passes for
                        # the same chain from ever running concurrently.
                        try:
                            self._finalizer_pass(cid, relayer_enabled, pass_deadline)
                            abandoned[cid] = 0
                        finally:
                            inflight.discard(cid)

                    # Every phase of a pass is synchronous SQLModel work, and the
                    # first pass after a restart is a backfill: one commit per
                    # block the bridge header table is behind, measured at 0.75
                    # headers/second. Called inline it never yielded, and this
                    # coroutine is started as a task during lifespan startup --
                    # so uvicorn never finished starting and the RPC socket
                    # stayed unbound for the whole backfill, while systemd
                    # reported the unit active (running) throughout.
                    #
                    # to_thread is sound here: _finalizer_pass and everything it
                    # calls are plain ``def``, and every session is opened inside
                    # the call from a pooled engine with check_same_thread
                    # disabled, so no session or connection crosses a thread.
                    try:
                        await asyncio.wait_for(asyncio.to_thread(_run), timeout=pass_timeout)
                    except TimeoutError:
                        self._report_abandoned_pass(abandoned, chain_id, pass_timeout)
                    except _OPS_ERRORS:
                        logger.exception("Bridge finalizer pass failed for chain %s", chain_id)
            except _OPS_ERRORS:
                logger.exception("Bridge release finalizer loop failed")
            await asyncio.sleep(interval)

    def _finalizer_pass(self, chain_id: str, relayer_enabled: bool, deadline: float | None = None) -> None:
        """Run one finalizer pass for a single chain: header sync, relay, finalize.

        ``deadline`` is a time.monotonic() budget the caller derives from
        ``bridge_finalizer_pass_timeout``: each phase checkpoints it between
        items so a pass commits what it has and returns instead of being
        abandoned mid-transaction by the to_thread watchdog.
        """
        if not self._chain_db_ready(chain_id):
            return

        try:
            from .bridge_ledger_outbox import retry_bridge_ledger_outbox

            # Outbox replay gets its own sub-timeout (#4881 respin): during a
            # ledger outage each parked row can burn a full request timeout,
            # so an unbounded pass would starve the relay/finalize phases
            # that move value. min(pass deadline, now + replay timeout).
            replay_timeout = float(getattr(settings, "bridge_ledger_outbox_replay_timeout_seconds", 30.0))
            outbox_deadline = time.monotonic() + max(1.0, replay_timeout)
            if deadline is not None:
                outbox_deadline = min(outbox_deadline, deadline)
            retry_bridge_ledger_outbox(deadline=outbox_deadline)
        except _OPS_ERRORS:
            logger.exception("Bridge ledger outbox retry failed")

        try:
            stored = self._sync_local_chain_headers(chain_id, deadline)
            if stored:
                logger.debug("Stored %s bridge headers for chain %s", stored, chain_id)
        except _OPS_ERRORS:
            logger.exception("Bridge header sync failed for chain %s", chain_id)
        self._finalizer_relay_and_finalize(chain_id, relayer_enabled, deadline)

    def _finalizer_relay_and_finalize(self, chain_id: str, relayer_enabled: bool, deadline: float | None) -> None:
        """Relay + finalize phases of a pass, gated on the shared deadline."""

        def _expired() -> bool:
            return deadline is not None and time.monotonic() >= deadline

        if relayer_enabled and not _expired():
            try:
                relayed = self._relay_pending_transfers(chain_id, deadline)
                if relayed:
                    logger.info("Relayed %s bridge transfers on chain %s", relayed, chain_id)
            except _OPS_ERRORS:
                logger.exception("Bridge relayer failed for chain %s", chain_id)
        if not _expired():
            try:
                count = self._finalize_confirmed_transfers(chain_id, deadline)
                if count:
                    logger.info("Finalized %s bridge transfers on chain %s", count, chain_id)
            except _OPS_ERRORS:
                logger.exception("Bridge finalizer failed for chain %s", chain_id)
        self._finalize_refunding_step(chain_id, deadline)
        if not _expired():
            self._reconcile_phase(chain_id, deadline)  # type: ignore[attr-defined]

    def _finalize_refunding_step(self, chain_id: str, deadline: float | None) -> None:
        """Refund seal-flip/re-drive phase of a pass, gated on the shared deadline."""
        if deadline is not None and time.monotonic() >= deadline:
            return
        try:
            flipped = self._finalize_refunding_transfers(chain_id, deadline)
            if flipped:
                logger.info("Finalized %s bridge refunds on chain %s", flipped, chain_id)
        except _OPS_ERRORS:
            logger.exception("Bridge refund finalizer failed for chain %s", chain_id)

    @staticmethod
    def _aware_utc(value: Any) -> Any:
        """#2458: sqlite round-trips drop tzinfo — re-attach UTC so ISO output
        is stable regardless of which store answered the read."""
        if isinstance(value, datetime) and value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value

    def _build_transfer_from_record(self, record: CrossChainTransfer, proof: dict[str, Any] | None = None) -> BridgeTransfer:
        """Build BridgeTransfer from database record."""
        return BridgeTransfer(
            transfer_id=record.transfer_id,
            source_chain=record.source_chain,
            target_chain=record.target_chain,
            sender=record.sender,
            recipient=record.recipient,
            amount=record.amount,
            asset=record.asset,
            status=BridgeStatus(record.status),
            source_tx_hash=record.source_tx_hash,
            target_tx_hash=record.target_tx_hash,
            lock_time=self._aware_utc(record.lock_time),
            confirm_time=self._aware_utc(record.confirm_time),
            proof=proof,
        )
