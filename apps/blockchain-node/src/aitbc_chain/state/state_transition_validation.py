"""Ordered ``_vt_*`` validation gates for ``StateTransition.validate_transaction`` (#1867 pure-move split).

Import ``aitbc_chain.state.state_transition`` first (it wires these
mixins into ``StateTransition``); this module is not meant to be imported
directly.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import state_transition as _st

import json
from ..base_models import Bond, IPFSSubscription, _to_ait_address
from ..chain_isolation_metrics import (
    record_chain_id_validation_failure,
    record_chain_isolation_violation,
    record_cross_chain_transaction_attempt,
)
from ..cross_chain.bridge_lock_guard import lock_derivation_source
from ..cross_chain.bridge_tx_root import (
    assert_lock_debit,
    canonical_lock_fields,
    resolve_lock_type,
    tx_only_root_active,
)
from ..models import Account, Receipt, Transaction
from ..protocol_escrow import protocol_auth_identity_sealed, tx_auth_identity
from ..rpc.utils import _GOSSIP_ADMISSIBLE_PROTOCOL_TX_TYPES, verify_request_signature
from .agent_spend import agent_spend_verdict
from .bridge_credit import (
    bridge_refund_lock_hash,
    validate_bridge_refund_lock,
    verify_bridge_credit_signature,
    verify_bridge_lock_signature,
)
from .pure_state_transition import _carried_receipt_record, escrow_sweep_ceiling
from .v9_policy import count_v9_would_reject, v9_signature_verdict
from sqlmodel import select
from typing import Any
from .state_transition import (
    _TxValidationCtx,
    _authority_parameter_change_error,
    _bridge_release_authority,
    _ensure_account,
    _escrow_address,
    _escrow_beneficiary,
    _escrow_fee_cap_bps,
    _escrow_fee_recipient,
    _escrow_lock_beneficiaries,
    _escrow_obligation_state,
    _escrow_settlement_authority,
    _get_escrow_lock,
    _get_escrow_lock_block_version,
    _governance_executors,
    _governance_reproposal_sender_error,
    _is_valid_0x_address,
    _is_zero_value_tx_type,
    _payload_auth_binds_transfer,
    _refund_lock_record,
    _sealed_release_credit_hash,
    _tx_type,
    _v13_shadow_observe,
    _validate_stake_release_locks,
    bond_tx_verdict,
    logger,
)
from .state_transition_validation_gpu import _ValidationGpuMixin


def _operator_auth_message(ctx: _TxValidationCtx) -> dict[str, Any] | None:
    """The ``payload.auth.message`` of an operator-shaped protocol envelope (#2480).

    Returns the signed message only when the envelope is in scope for the
    replay gate: a gossip-admissible protocol type whose auth carries no
    account ``nonce`` (wallet-auth staking keeps its account-nonce rules).
    """
    if ctx.tx_type not in _GOSSIP_ADMISSIBLE_PROTOCOL_TX_TYPES:
        return None
    payload = ctx.tx_data.get("payload")
    auth = payload.get("auth") if isinstance(payload, dict) else None
    if not isinstance(auth, dict):
        return None
    message = auth.get("message")
    if not isinstance(message, dict):
        return None
    nonce = message.get("nonce")
    if isinstance(nonce, int) and not isinstance(nonce, bool):
        return None  # wallet-auth path: the account nonce rules apply
    return message


class _ValidationMixin(_ValidationGpuMixin):
    if TYPE_CHECKING:
        _processed_tx_hashes: set[str]
        _processed_auth_ids: set[str]
        _block_bounty_out: dict[str, int]
        _block_bounty_subs: set[tuple[str, str]]

    @staticmethod
    def _verify_payload_auth(tx_type: str, auth: Any, tx_data: dict[str, Any]) -> bool:
        """Verify the authorization evidence carried in a protocol transfer payload.

        Protocol transfers (``STAKE_LOCK``/``STAKE_RELEASE``) are queued
        unsigned — the keyless escrow cannot sign a release — so the RPC layer
        embeds ``payload.auth = {"signer", "message", "signature"}``, where
        ``message`` is the exact request dict the authorizer signed. This
        re-verifies it at state-transition time so a malformed auth is
        rejected rather than recorded in the ledger.

        Beyond self-consistency, the signed message must bind the transfer it
        authorizes: the party a ``STAKE_LOCK`` debits or a ``STAKE_RELEASE``
        credits, the locked amount, the stake being moved, and the chain.
        Without the binding a captured signature is re-attachable to any
        same-amount transfer — a nonceless signed message is otherwise a
        permanent bearer token. The signer itself stays unbound by design:
        agent staking is operator-signed on the user's behalf and the
        operator set is node-local env config, not consensus state.

        An absent ``auth`` is allowed — pre-auth protocol transfers exist in
        sealed history (e.g. the STAKE_LOCK in block 7306) and must keep
        replaying identically. No sealed transaction on the live chain
        carries ``payload.auth``, so tightening the present-auth rules cannot
        diverge replay.
        """
        if not isinstance(auth, dict):
            return False
        signature = auth.get("signature")
        message = auth.get("message")
        signer = auth.get("signer")
        if not signature or not isinstance(message, dict) or not signer:
            return False
        if not verify_request_signature(str(signer), str(signature), message):
            return False
        return _payload_auth_binds_transfer(tx_type, message, tx_data)

    def _vt_chain_id(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        tx_chain_id = ctx.tx_data.get("chain_id")
        if tx_chain_id and tx_chain_id != ctx.chain_id:
            record_cross_chain_transaction_attempt(source_chain=tx_chain_id, target_chain=ctx.chain_id, node=ctx.chain_id)
            record_chain_id_validation_failure(expected_chain=ctx.chain_id, actual_chain=tx_chain_id, node=ctx.chain_id)
            record_chain_isolation_violation("cross_chain_tx_rejected", node=ctx.chain_id)
            logger.warning(
                "Chain isolation violation: Transaction %s has chain_id=%s but node is configured for chain_id=%s. Rejecting cross-chain transaction.",
                ctx.tx_hash,
                tx_chain_id,
                ctx.chain_id,
            )
            return (
                False,
                f"Chain isolation violation: transaction chain_id={tx_chain_id} does not match node chain_id={ctx.chain_id}",
            )
        return None

    def _vt_dedup(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        # Replay protection exists to refuse a sealed tx pushed back through
        # admission. The parent-repair path (poa.py _reapply_parent_block)
        # re-executes exactly the rows it loaded from the transaction table —
        # dedup would reject the very txs it is asked to re-apply, so it opts
        # out via skip_dedup. That call site is the only one allowed to.
        if ctx.skip_dedup:
            return None
        # One row lookup drives both checks. A ``status=rejected``
        # writeback is a verdict, not a processed transaction — the
        # in-memory set is not status-aware, so a hash it holds from an
        # earlier rejected apply must fall through to re-application
        # rather than firing replay (Refs #712 follow-up; same family
        # as #704's DB-side fix).
        persisted_row = ctx.session.exec(
            select(Transaction.tx_hash, Transaction.status).where(
                Transaction.chain_id == ctx.chain_id,
                Transaction.tx_hash == ctx.tx_hash,
            )
        ).first()
        persisted_status = persisted_row[1] if persisted_row is not None else None
        if persisted_status == "rejected":
            self._processed_tx_hashes.discard(ctx.tx_hash)
        if ctx.tx_hash in self._processed_tx_hashes and persisted_status != "rejected":
            logger.warning("Replay attack detected: Transaction %s already processed", ctx.tx_hash)
            return (False, f"Transaction {ctx.tx_hash} already processed (replay attack)")
        # Persistent replay protection: the in-memory set above is lost on
        # restart; the DB unique constraint on (chain_id, tx_hash) is not.
        if persisted_row is not None and persisted_status != "rejected":
            logger.warning("Replay attack detected: Transaction %s already persisted", ctx.tx_hash)
            return (False, f"Transaction {ctx.tx_hash} already processed (replay attack)")
        return None

    def _vt_prepare(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        ctx.sender_addr = _to_ait_address(ctx.tx_data.get("from") or "")
        ctx.recipient_addr = _to_ait_address(ctx.tx_data.get("to") or "")
        ctx.value = ctx.tx_data.get("value", 0)
        ctx.fee = ctx.tx_data.get("fee", 0)
        # v20+: ``value`` is unsigned (the signature covers ``amount``) — a
        # divergent value is a forgery, reject rather than pick one (#1066).
        if ctx.block_version >= 20 and "amount" in ctx.tx_data:
            try:
                if "value" in ctx.tx_data and int(ctx.value) != int(ctx.tx_data["amount"]):
                    return (False, "transaction value must equal signed amount")
            except (TypeError, ValueError, OverflowError):
                return (False, "transaction value/amount must be integers")
        ctx.tx_record = ctx.session.exec(
            select(Transaction).where(Transaction.chain_id == ctx.chain_id, Transaction.tx_hash == ctx.tx_hash)
        ).first()
        ctx.tx_type = _tx_type(ctx.tx_data, ctx.tx_record)
        # #1940 F5: in the tx-derived bridge-root era a stored row type that
        # disagrees with the delivered body on BRIDGE_LOCK refuses here —
        # before any later bridge check can early-return and let a hidden
        # lock apply as something else. Resolved once per tx.
        ctx.tx_only_root = (
            tx_only_root_active(ctx.session, ctx.chain_id, ctx.block_height)
            if isinstance(ctx.block_height, int) and not isinstance(ctx.block_height, bool)
            else False
        )
        if ctx.tx_only_root:
            try:
                resolve_lock_type(
                    ctx.tx_data,
                    ctx.tx_record.type if ctx.tx_record is not None and ctx.tx_record.type else None,
                )
            except ValueError as e:
                return (False, str(e))
        return None

    def _vt_finite_amounts(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        """v31 (#2789): ``value``/``fee``/``amount`` must be JSON integers.

        ``ctx.value``/``ctx.fee`` are read raw from ``tx_data`` in
        ``_vt_prepare``; a float NaN survives every downstream ``<0`` /
        ``>MAX`` / ``balance < cost`` comparison (all False for NaN), then
        ``balance ± NaN`` binds NULL through sqlite3 and silently NULLs the
        account balance column — and ``Infinity`` raises OverflowError
        inside ``int()``. Strict ``int`` (``bool`` excluded) closes both:
        ``normalize_transaction_data`` already emits int ``value``/``fee``/
        ``amount`` for every mempool-admitted tx, so no legitimate sealed
        shape is refused. Below v31 the rules are unchanged so historical
        blocks replay identically.
        """
        if ctx.block_version < 31:
            return None
        for field, raw in (("value", ctx.value), ("fee", ctx.fee)):
            if not isinstance(raw, int) or isinstance(raw, bool):
                return (False, f"transaction {field} must be an integer")
        if "amount" in ctx.tx_data:
            amount = ctx.tx_data["amount"]
            if not isinstance(amount, int) or isinstance(amount, bool):
                return (False, "transaction amount must be an integer")
        return None

    def _vt_nonnegative_amounts(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        """v32 (#3069): ``value``/``fee`` must be non-negative.

        ``_vt_sender_balance``'s ``sender_balance < value + fee`` check
        trivially passes for negative amounts, while ``apply_transaction``
        raises ``ValueError`` on ``value < 0 or fee < 0`` — a
        validate-pass/apply-raise divergence that makes any block carrying
        such a tx unimportable by construction. Mempool intake already
        normalizes negatives away, so this is defense-in-depth closing the
        last validate/apply asymmetry class, not an exploitable hole.
        ``_vt_finite_amounts`` runs first at v31+, so by v32 ``ctx.value``/
        ``ctx.fee`` are guaranteed ints and the ``< 0`` comparisons are
        total. Below v32 the rules are unchanged so historical blocks
        replay identically.
        """
        if ctx.block_version < 32:
            return None
        if ctx.value < 0:
            return (False, f"transaction value must be non-negative, got {ctx.value}")
        if ctx.fee < 0:
            return (False, f"transaction fee must be non-negative, got {ctx.fee}")
        return None

    def _vt_protocol_auth_replay(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        """v29 (#2480): burn operator ``payload.auth`` signatures one-shot.

        Operator-signed protocol bodies sign business fields, not the
        envelope — a captured ``auth`` replayed under fresh nonce/fee mints
        a new tx hash and slips past ``_vt_dedup``, which is how one sealed
        ``BOUNTY_PAYOUT`` auth paid out three times. v29 requires the
        one-shot ``auth_nonce`` inside the signed message and rejects any
        envelope whose ``auth.signature`` was already applied in this block
        or already sealed. Only operator-shaped messages (no account
        ``nonce``) on gossip-admissible protocol types are touched:
        wallet-auth staking keeps its account-nonce rules, and auth-less
        protocol transfers carry no authorization to burn. Legacy sealed
        rows without ``auth_nonce`` sit below the v29 height and replay
        under the old rules; a no-nonce auth appearing at v29+ is refused.
        """
        if ctx.block_version < 29 or ctx.skip_dedup:
            return None
        message = _operator_auth_message(ctx)
        if message is None:
            return None
        auth_nonce = message.get("auth_nonce")
        if not (isinstance(auth_nonce, str) and auth_nonce.strip()):
            return (False, "operator protocol auth missing auth_nonce")
        identity = tx_auth_identity(ctx.tx_data)
        if identity is None:
            return None  # the payload-auth signature gate reports malformed auth
        if identity in self._processed_auth_ids:
            return (False, "protocol auth authorization already used (replay)")
        if protocol_auth_identity_sealed(ctx.session, ctx.chain_id, identity):
            return (False, "protocol auth authorization already sealed (replay)")
        return None

    def _vt_bounty_invariants(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        """v30 (#2484 BOUNTY-PAYOUT-INVARIANTS-1): per-bounty outflow bounds.

        The #2480 replay bound makes each authorization one-shot but says
        nothing about *distinct* signed transfers: a buggy or compromised
        operator signer could still drain a bounty escrow with fresh auths.
        v30 enforces, purely from replicated ``Transaction`` rows (never the
        RPC-mutated ``BountyContract`` domain row):

        - total ``BOUNTY_PAYOUT`` + ``BOUNTY_REFUND`` value for a
          ``bounty_id`` may never exceed the summed ``BOUNTY_LOCK`` value —
          refunds count because the honest lifecycle pays XOR refunds the
          full remainder, so a signed payout+refund pair is the same drain;
        - at most one ``BOUNTY_PAYOUT`` per ``(bounty_id, submission_id)``.

        Same-block applications are tracked in ``_block_bounty_out`` /
        ``_block_bounty_subs``; sealed rows at or above ``ctx.block_height``
        are excluded so staged proposer rows are not double-counted. Below
        v30 the rules are unchanged — historical blocks and the live
        v17-ex-bounty-2 payout+refund pair replay identically.
        """
        if ctx.block_version < 30 or ctx.skip_dedup:
            return None
        if ctx.tx_type not in ("BOUNTY_PAYOUT", "BOUNTY_REFUND"):
            return None
        payload = ctx.tx_data.get("payload") or {}
        bounty_id = str(payload.get("bounty_id") or "")
        if not bounty_id:
            # Fail closed: an outflow tx that names no bounty cannot be
            # checked against any lock — and the payload-auth binding only
            # cross-checks ids both sides carry, so a crafted envelope could
            # omit it entirely.
            return (False, f"{ctx.tx_type} missing bounty_id")
        from ..protocol_escrow import bounty_flow_state

        locked, outflow, submissions = bounty_flow_state(
            ctx.session,
            ctx.chain_id,
            bounty_id,
            before_height=ctx.block_height,
            only_escrow_locks=ctx.block_version >= 38,
        )
        prior_outflow = outflow + self._block_bounty_out.get(bounty_id, 0)
        try:
            value = int(ctx.value or 0)
        except (TypeError, ValueError):
            return (False, f"{ctx.tx_type} value must be an integer")
        if locked <= 0:
            return (False, f"bounty {bounty_id} has no confirmed BOUNTY_LOCK")
        if prior_outflow + value > locked:
            return (
                False,
                f"bounty {bounty_id} outflow {prior_outflow + value} exceeds locked {locked}",
            )
        if ctx.tx_type == "BOUNTY_PAYOUT":
            submission_id = str(payload.get("submission_id") or "")
            if submission_id and (submission_id in submissions or (bounty_id, submission_id) in self._block_bounty_subs):
                return (False, f"bounty {bounty_id} submission {submission_id} already paid")
        return None

    def _vt_liquidity(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type not in {"LIQUIDITY_DEPOSIT", "LIQUIDITY_WITHDRAW", "LIQUIDITY_CLAIM"}:
            return None
        # Validate the payload before touching state: _ensure_account below
        # writes account rows, and a validator that returns False after
        # writing them leaves the proposer with accounts no other node has.
        ctx.payload = ctx.tx_data.get("payload") or {}
        if ctx.tx_type == "LIQUIDITY_DEPOSIT":
            if not ctx.payload.get("pool_id"):
                return (False, "LIQUIDITY_DEPOSIT payload must include pool_id")
            if "lock_days" not in ctx.payload:
                return (False, "LIQUIDITY_DEPOSIT payload must include lock_days")
        if ctx.tx_type in {"LIQUIDITY_WITHDRAW", "LIQUIDITY_CLAIM"}:
            if not ctx.payload.get("stake_id"):
                return (False, f"{ctx.tx_type} payload must include stake_id")
        if ctx.block_version >= 31:
            verdict = self._vt_liquidity_payload_v31(ctx)
            if verdict is not None:
                return verdict
        # Ensure the pool reserve/treasury/emission accounts and the sender
        # and recipient accounts exist before the generic recipient check.
        # v22 (CONSENSUS-STATE-001, #1169): validation is read-only — a
        # rejected tx must not leave account rows behind; apply creates
        # them on its success paths instead.
        if ctx.block_version < 22:
            _ensure_account(ctx.session, ctx.chain_id, ctx.sender_addr)
            _ensure_account(ctx.session, ctx.chain_id, _to_ait_address(ctx.tx_data.get("to") or ""))
        return None

    def _vt_liquidity_payload_v31(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        """v31 (#2834): strict payload scalar types for liquidity txs.

        ``lock_days`` reaches ``int()``/``timedelta()`` at apply unchecked —
        ``"x"``/``Infinity``/NaN raise uncaught inside the block-apply loop
        (chain-availability kill) and NaN silently bypasses ``< 0``;
        ``pool_id=None`` reaches ``_get_or_create_pool`` as a NULL primary
        key and non-str ``stake_id`` reaches ``session.get`` unhashable.
        ``_vt_finite_amounts`` already gates value/fee/amount for every
        type, so this covers only the payload-internal fields.
        """
        if ctx.tx_type == "LIQUIDITY_DEPOSIT":
            lock_days = ctx.payload.get("lock_days")
            if not isinstance(lock_days, int) or isinstance(lock_days, bool):
                return (False, "LIQUIDITY_DEPOSIT lock_days must be an integer")
            if not 0 <= lock_days <= 36500:
                return (False, "LIQUIDITY_DEPOSIT lock_days out of range (0-36500)")
        if "pool_id" in ctx.payload and not isinstance(ctx.payload["pool_id"], str):
            return (False, f"{ctx.tx_type} pool_id must be a string")
        if ctx.tx_type in {"LIQUIDITY_WITHDRAW", "LIQUIDITY_CLAIM"} and not isinstance(ctx.payload.get("stake_id"), str):
            return (False, f"{ctx.tx_type} stake_id must be a string")
        return None

    def _vt_bridge_credit(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type not in {"BRIDGE_RELEASE", "BRIDGE_REFUND"}:
            return None
        # Pre-registered credit transactions do not require a sender account or
        # nonce. The state update is applied off-chain by the RPC call that
        # created the transaction; the block just anchors the record.  Replay is
        # prevented by the persistent tx hash check above.
        if ctx.block_version >= 5:
            # Only the bridge's own pseudo-sender shape is legitimate: public
            # intake refuses these types, so a block carrying any other sender
            # is a forged credit. (A Byzantine proposer can still mint — the
            # pseudo-sender carries no key; the gate fails closed on wrong
            # shapes so leaked or hand-injected copies cannot apply.)
            expected_sender = "bridge_release" if ctx.tx_type == "BRIDGE_RELEASE" else "bridge_refund"
            if ctx.sender_addr != expected_sender:
                return (
                    False,
                    f"{ctx.tx_type} must carry the internal pseudo-sender {expected_sender}, got {ctx.sender_addr}",
                )
            # The pseudo-sender is a name, not a key: without a signature a
            # Byzantine proposer can still self-issue a credit under it.
            # v5 therefore additionally requires the bridge authority's
            # secp256k1 signature over the credit's semantic fields
            # (state/bridge_credit.py). Pre-v5 history had no signatures
            # and stays lenient for replay.
            authority = _bridge_release_authority(ctx.session, ctx.chain_id, ctx.block_height)
            if not authority:
                return (
                    False,
                    f"{ctx.tx_type} requires a bridge release authority: set the bridge_release_authority chain parameter",
                )
            if not verify_bridge_credit_signature(ctx.tx_data, ctx.tx_hash, authority):
                return (
                    False,
                    f"{ctx.tx_type} must carry a valid bridge_signature from the bridge release authority",
                )
            # v6: a refund must name the sealed BRIDGE_LOCK it repays on
            # this chain (payload.lock_tx_hash), with matching sender and
            # amount, and the lock must not already be refunded. Even the
            # authority key can then only ever anchor a refund for a real
            # lock. Pre-v6 history had no lock binding and stays lenient.
            if ctx.block_version >= 6 and ctx.tx_type == "BRIDGE_REFUND":
                lock_hash = bridge_refund_lock_hash(ctx.tx_data)
                if not lock_hash:
                    return (
                        False,
                        "BRIDGE_REFUND must carry payload.lock_tx_hash naming its BRIDGE_LOCK",
                    )
                reason = validate_bridge_refund_lock(
                    _refund_lock_record(ctx.session, ctx.chain_id, lock_hash, exclude_tx_hash=ctx.tx_hash),
                    ctx.tx_data,
                )
                if reason:
                    return (False, reason)
        return (True, "Pre-registered credit transaction validated")

    def _vt_bridge_release_dedup(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        """v41 (#5074, AUDIT-BN-RELEASE-DEDUP-1): a second credit for one
        transfer_id refuses. The creation path is closed since #4430
        (clockless deterministic hash + the service-level
        ``_release_credit_admitted`` dedup), but consensus itself had no
        refusal rule — two confirms racing a second boundary under the old
        clock-salted hash credited 1.0 AIT twice on bc-2-island-1
        (h27007/h27009). Only sealed confirmed rows count: rejected/failed
        writebacks moved no value, the row under validation excludes itself
        so replay re-validates, and unsealed pre-registered rows are not
        credits yet — the first to seal wins, the loser refuses wherever it
        then appears. A release without a transfer_id stays lenient (nothing
        to dedup by); the authority can still double-mint deliberately —
        this rule is defence in depth against races and accidents, not a
        bound on the key holder.

        Chain position: this check must sit BEFORE ``_vt_bridge_credit`` —
        that check returns a terminal success verdict for every well-formed
        credit, and the chain stops at the first non-None verdict.
        """
        if ctx.block_version < 41 or ctx.tx_type != "BRIDGE_RELEASE":
            return None
        payload = ctx.tx_data.get("payload")
        transfer_id = (payload.get("transfer_id") if isinstance(payload, dict) else None) or ctx.tx_data.get("transfer_id")
        if not transfer_id:
            return None
        existing = _sealed_release_credit_hash(ctx.session, ctx.chain_id, str(transfer_id), exclude_tx_hash=ctx.tx_hash)
        if not existing:
            return None
        return (
            False,
            f"BRIDGE_RELEASE duplicates the sealed credit {existing} for transfer_id {transfer_id}",
        )

    def _vt_bridge_lock_sig(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type != "BRIDGE_LOCK":
            return None
        if ctx.tx_only_root:
            # #1940 F5: the signed projection must be canonical and the
            # amount it certifies must equal the debit apply will perform
            # (ctx.value — callers normalize value=amount upstream; a body
            # that would debit zero while claiming an amount refuses here).
            try:
                fields = canonical_lock_fields(ctx.tx_data, ctx.tx_hash, ctx.chain_id, ctx.block_height or 0)
                assert_lock_debit(fields, ctx.value)
            except ValueError as e:
                return (False, str(e))
        # Pre-registered bridge lock: the sender was already debited when the
        # lock was created. The block only anchors the record. Do not validate
        # the tx nonce or require a bridge_lock recipient account.
        # v9: the lock must carry the bridge authority's signature over its
        # semantic fields — an unsigned lock lets any proposer forge a debit
        # whose target_recipient is credited on the target chain. Pre-v9
        # blocks contain unsigned locks, so below the height the same check
        # only counts (shadow) and replay stays green.
        if ctx.block_version >= 9:
            authority = _bridge_release_authority(ctx.session, ctx.chain_id, ctx.block_height)
            if not authority:
                return (
                    False,
                    "BRIDGE_LOCK requires a bridge release authority: set the bridge_release_authority chain parameter",
                )
            if not verify_bridge_lock_signature(ctx.tx_data, ctx.tx_hash, authority):
                return (
                    False,
                    "BRIDGE_LOCK must carry a valid bridge_signature from the bridge authority",
                )
        elif not verify_bridge_lock_signature(
            ctx.tx_data, ctx.tx_hash, _bridge_release_authority(ctx.session, ctx.chain_id, ctx.block_height) or ""
        ):
            count_v9_would_reject("bridge_lock_unsigned")
            logger.warning(
                "v9 shadow: BRIDGE_LOCK tx %s lacks a valid bridge_signature",
                ctx.tx_hash,
            )
        # v14 (shared ACT-1 activation, V-4): the lock must carry data the
        # bridge event trie can derive a leaf from — payload fields first,
        # then the signed envelope's top level (transfer_id, amount,
        # target_chain). Below v14 the same condition is only counted by
        # the flag-gated dry-run guard: historical underivable locks stay
        # grandfathered and replayable.
        if ctx.block_version >= 14:
            ctx.payload = ctx.tx_data.get("payload")
            if lock_derivation_source(ctx.payload if isinstance(ctx.payload, dict) else {}, ctx.tx_data) == "unreadable":
                return (
                    False,
                    "BRIDGE_LOCK carries no derivable leaf data for the bridge event trie",
                )
        return None

    def _vt_bridge_lock_account(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type != "BRIDGE_LOCK":
            return None
        sender_account = ctx.session.get(Account, (ctx.chain_id, ctx.sender_addr))
        if not sender_account:
            return (False, f"Sender account not found: {ctx.sender_addr}")
        if ctx.block_version >= 24:
            # #1314 V4: scalar authoritative balance read — supersedes the
            # v23 session.refresh pattern (same freshness guarantee
            # without touching the identity-mapped object).
            _sbal, _snonce, _sexists = _st.read_current_account(ctx.session, ctx.chain_id, ctx.sender_addr)
            ctx.sender_balance = _sbal if _sbal is not None else 0
        elif ctx.block_version >= 23:
            # v23: earlier txs in this block updated the row with raw
            # SQL, leaving this retained ORM object stale — reload it
            # so the balance check sees post-tx state.
            ctx.session.refresh(sender_account)
            ctx.sender_balance = sender_account.balance
        else:
            ctx.sender_balance = sender_account.balance
        ctx.total_cost = ctx.value + ctx.fee
        if ctx.sender_balance < ctx.total_cost:
            return (False, f"Insufficient balance for {ctx.sender_addr}: {ctx.sender_balance} < {ctx.total_cost}")
        return (True, "Pre-registered bridge lock validated")

    def _vt_bridge_withdraw(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type != "BRIDGE_WITHDRAW":
            return None
        # User-signed burn of AIT in exchange for an off-chain ETH release.
        # The payload must contain a valid Ethereum destination address.
        ctx.payload = ctx.tx_data.get("payload") or {}
        eth_address = ctx.payload.get("eth_address", "")
        if not eth_address or not _is_valid_0x_address(eth_address):
            return (False, "BRIDGE_WITHDRAW payload must contain a valid 0x eth_address")
        if ctx.value <= 0:
            return (False, "BRIDGE_WITHDRAW must have a positive value")
        return None

    def _vt_escrow_lock_v3(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type != "ESCROW_LOCK" or ctx.block_version < 3:
            return None
        # S-4: v3 per-escrow locks require a job_id and a provider so the
        # escrow is deterministic and future release/refund can bind the
        # beneficiary and settlement authority.
        ctx.payload = ctx.tx_data.get("payload") or {}
        if not ctx.payload.get("job_id"):
            return (False, "ESCROW_LOCK v3 payload must include job_id")
        if not ctx.payload.get("provider"):
            return (False, "ESCROW_LOCK v3 payload must include provider")
        return None

    def _vt_v9_signature(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        v9_reason = v9_signature_verdict(ctx.tx_data, ctx.tx_type, ctx.block_version)
        if v9_reason is not None:
            count_v9_would_reject(v9_reason, ctx.tx_type)
            if ctx.block_version >= 9:
                return (
                    False,
                    f"v9 signature rule: {v9_reason} for {ctx.tx_type} transaction {ctx.tx_hash}",
                )
            logger.warning(
                "v9 shadow: unsigned %s tx %s would be rejected (%s)",
                ctx.tx_type,
                ctx.tx_hash,
                v9_reason,
            )
        return None

    def _vt_stake_payload_auth(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type not in ("STAKE_LOCK", "STAKE_RELEASE", "BOUNTY_LOCK", "BOUNTY_PAYOUT", "BOUNTY_REFUND"):
            return None
        auth = (ctx.tx_data.get("payload") or {}).get("auth")
        if auth is not None and not self._verify_payload_auth(ctx.tx_type, auth, ctx.tx_data):
            return (False, f"Invalid payload auth signature for transaction {ctx.tx_hash}")
        return None

    def _vt_protocol_auth_fee_zero(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        """v36 (#5031): unsigned protocol transfers must carry ``fee == 0``.

        The envelope fee is outside the signed ``payload.auth`` while apply
        debits ``value + fee`` from the payer — one crafted release could
        burn the whole shared escrow, and the same shape drains the bounty
        escrow. The protocol's own queueing path always uses fee 0, so no
        legitimate envelope carries one. Gated on the unsigned-auth shape
        rather than the bare type: a signed same-type envelope authorizes
        its own fee. Below the rung the rule is absent — replay identical.
        """
        if ctx.block_version < 36:
            return None
        if ctx.tx_type not in _GOSSIP_ADMISSIBLE_PROTOCOL_TX_TYPES:
            return None
        if ctx.tx_data.get("signature") or ctx.tx_data.get("sig"):
            return None
        payload = ctx.tx_data.get("payload")
        auth = payload.get("auth") if isinstance(payload, dict) else None
        if not isinstance(auth, dict):
            return None  # pre-auth legacy shape — absent-auth rules unchanged
        if ctx.fee != 0:
            return (False, f"{ctx.tx_type} unsigned protocol transfer must carry fee 0, got {ctx.fee}")
        return None

    def _vt_lock_recipient_escrow(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        """#5048 (AUDIT-BN-LOCK-RECIPIENT-UNCHECKED-1): a lock must pay its escrow.

        Nothing bound the recipient of a stake/bounty lock while the release
        and outflow paths counted the lock's full value as locked principal —
        a crafted lock paying the sender themselves (the value never leaves
        their control) drained real escrow funds through a later release or
        payout. Rung-gated at v38: golden synthetic history contains
        non-escrow locks whose releases must keep replaying — open islands
        may carry such history even though bc-2 does not (37/37 stake and
        31/31 bounty locks there pay the correct escrow, recon 2026-12-22).
        """
        if ctx.tx_type not in ("STAKE_LOCK", "BOUNTY_LOCK") or ctx.block_version < 38:
            return None
        from ..protocol_escrow import bounty_escrow_address, stake_escrow_address

        expected = stake_escrow_address() if ctx.tx_type == "STAKE_LOCK" else bounty_escrow_address()
        if ctx.recipient_addr != expected:
            return (False, f"{ctx.tx_type} must pay the protocol escrow {expected}, got {ctx.recipient_addr}")
        return None

    def _vt_protocol_escrow_legs(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        """#5072 (AUDIT-BN-PROTOCOL-ESCROW-LEGS-CONSENSUS-1): canonical custody legs.

        The six unsigned payload-auth types move real value on envelope legs
        (the generic debit/credit path), yet nothing at consensus bound which
        accounts those legs may be — the payload auth binds the *user* leg to
        the signer, and the signer itself is unbound by design (operator sets
        are node-local). A rogue proposer bypassing admission therefore
        crafts what admission would refuse:

        - STAKE_RELEASE/STAKE_UNBOND debiting any victim EOA — exact-sum
          binds value, never custody, so the release pays the attacker the
          sum of their own matured locks while the victim eats the debit;
        - BOUNTY_LOCK debiting the stake escrow (or any other keyless
          protocol account) — laundering shared custody into the bounty
          system, whose outflows are not recipient-bound to lock senders
          (the issue's exact crafted pair);
        - BOUNTY_PAYOUT/BOUNTY_REFUND debiting victim EOAs under a real
          bounty_id — the v30 bound counts value, not custody.

        Two rules per type, from the same table admission already enforces:
        the canonical escrow leg is pinned positively, and whichever leg is
        the user's must not itself be keyless protocol custody (stake/
        bounty/htlc escrows, bond escrow+burn, pool main/treasury/emission).
        Per-job escrow addresses (``aitbc.escrow.<job_id>``) are unbounded
        and unenumerable at validation — the residual laundering path they
        carry is documented in the row's evidence; closing it needs
        signer-binding, a separate design.

        Rung-gated at v40 forward-only: bc-2 recon 2026-12-22 found every
        sealed row of the six types canonical, but open islands may carry
        their own history — dormant default, pin fleet-wide only after all
        validators run the code. Keys on the resolved type, so a TRANSFER
        envelope carrying ``payload.type`` inherits the binding.
        """
        six = ("STAKE_LOCK", "STAKE_RELEASE", "STAKE_UNBOND", "BOUNTY_LOCK", "BOUNTY_PAYOUT", "BOUNTY_REFUND")
        if ctx.tx_type not in six or ctx.block_version < 40:
            return None
        from ..protocol_escrow import bounty_escrow_address, htlc_escrow_address, stake_escrow_address

        stake_escrow = stake_escrow_address()
        bounty_escrow = bounty_escrow_address()
        table = {
            "STAKE_LOCK": (None, stake_escrow),
            "STAKE_RELEASE": (stake_escrow, None),
            "STAKE_UNBOND": (stake_escrow, stake_escrow),
            "BOUNTY_LOCK": (None, bounty_escrow),
            "BOUNTY_PAYOUT": (bounty_escrow, None),
            "BOUNTY_REFUND": (bounty_escrow, None),
        }
        want_sender, want_recipient = table[ctx.tx_type]
        if want_sender is not None and ctx.sender_addr != want_sender:
            return (False, f"{ctx.tx_type} must debit the protocol escrow {want_sender}, got {ctx.sender_addr}")
        if want_recipient is not None and ctx.recipient_addr != want_recipient:
            return (False, f"{ctx.tx_type} must pay the protocol escrow {want_recipient}, got {ctx.recipient_addr}")
        if want_sender is None or want_recipient is None:
            from .liquidity import pool_emission_address, pool_main_address, pool_treasury_address
            from .state_transition_bond import _bond_burn_ait, _bond_escrow_ait

            keyless = {
                stake_escrow,
                bounty_escrow,
                htlc_escrow_address(),
                _bond_escrow_ait(),
                _bond_burn_ait(),
                pool_main_address(),
                pool_treasury_address(),
                pool_emission_address(),
            }
            if want_sender is None and ctx.sender_addr in keyless:
                return (False, f"{ctx.tx_type} sender must not be protocol custody, got {ctx.sender_addr}")
            if want_recipient is None and ctx.recipient_addr in keyless:
                return (False, f"{ctx.tx_type} payee must not be protocol custody, got {ctx.recipient_addr}")
        return None

    def _vt_sender_account(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        sender_account = ctx.session.get(Account, (ctx.chain_id, ctx.sender_addr))
        if ctx.block_version >= 24:
            # #1314 V4: scalar authoritative nonce/balance — covers both the
            # exists and missing-sender cases without an identity-map read.
            _sbal, _snonce, _sexists = _st.read_current_account(ctx.session, ctx.chain_id, ctx.sender_addr)
            if not _sexists:
                # v22+ virtual (balance=0, nonce=0) semantics preserved.
                ctx.sender_nonce = 0
                ctx.sender_balance = 0
            else:
                ctx.sender_nonce = _snonce
                ctx.sender_balance = _sbal if _sbal is not None else 0
        elif not sender_account:
            if ctx.block_version < 22:
                return (False, f"Sender account not found: {ctx.sender_addr}")
            # v22 R1 (CONSENSUS-STATE-001): a missing sender reads as a
            # virtual (balance=0, nonce=0) account — the same values the
            # pre-v22 importer pre-create produced. Validation stays
            # read-only; apply_transaction materializes the row only on
            # the success path.
            ctx.sender_nonce = 0
            ctx.sender_balance = 0
        else:
            if ctx.block_version >= 23:
                # v23: same retained-object reload as the BRIDGE_LOCK site
                # above — the nonce/balance reads below must see the raw
                # SQL updates earlier txs in this block already wrote.
                ctx.session.refresh(sender_account)
            ctx.sender_nonce = sender_account.nonce if sender_account.nonce is not None else 0
            ctx.sender_balance = sender_account.balance
        return None

    def _vt_nonce(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        expected_nonce = ctx.sender_nonce
        tx_nonce = ctx.tx_data.get("nonce", 0)
        if tx_nonce != expected_nonce:
            return (False, f"Invalid nonce for {ctx.sender_addr}: expected {expected_nonce}, got {tx_nonce}")
        return None

    def _vt_governance_execute(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type != "GOVERNANCE_EXECUTE":
            return None
        executors = _governance_executors(ctx.session, ctx.chain_id, ctx.block_height)
        if executors is None:
            # v5 fails closed: apply writes the parameter_change without
            # verifying the proposal passed, so an unset allowlist lets any
            # funded sender rewrite chain parameters — including this list,
            # bond_slash_authority and escrow_settlement_authority. Below v5
            # the lenient rule stays: sealed history contains executes mined
            # before the parameter existed.
            if ctx.block_version >= 5:
                return (
                    False,
                    "GOVERNANCE_EXECUTE rejected: governance_executors chain parameter is not set",
                )
        elif ctx.sender_addr not in executors:
            return (
                False,
                f"GOVERNANCE_EXECUTE sender {ctx.sender_addr} is not an authorized executor",
            )
        # `set_governance_address` is a named-but-unimplemented execution action — the
        # apply side logs and continues, so without this check a passed proposal would
        # "execute" a membership change that never happens. Reject it explicitly.
        # Missing/unknown actions stay lenient: sealed history contains GOVERNANCE_EXECUTE
        # txs with no execution_payload (e.g. blocks 8153/8165 on ait-hub), and unknown
        # actions are the forward-compat escape hatch.
        gov_payload = ctx.tx_data.get("payload") or {}
        if isinstance(gov_payload, str):
            try:
                gov_payload = json.loads(gov_payload)
            except (RecursionError, TypeError, ValueError):  # malformed payload JSON decodes to the empty/default branch
                gov_payload = {}
        gov_action = (gov_payload.get("execution_payload") or {}).get("action")
        if gov_action == "set_governance_address":
            return (
                False,
                "GOVERNANCE_EXECUTE action 'set_governance_address' is reserved and not implemented",
            )
        # v12: the five authority parameters get deterministic value checks.
        # Below the height — and for other parameters/actions — behaviour is
        # unchanged. Mempool admission runs the same helper so the door
        # refuses exactly what apply would refuse.
        authority_value_error = _authority_parameter_change_error(
            ctx.session, ctx.chain_id, gov_payload, ctx.fee, block_version=ctx.block_version
        )
        if authority_value_error:
            return (False, authority_value_error)
        # v13 (inert until the operator arms state_transition_v13_height):
        # the execute's payload must equal the sealed PROPOSE's. Below the
        # sentinel the same check only counts v13_would_reject_* (shadow).
        binding_error = _v13_shadow_observe(
            ctx.session,
            ctx.chain_id,
            "GOVERNANCE_EXECUTE",
            gov_payload,
            block_version=ctx.block_version,
            block_height=ctx.block_height,
            tx_hash=ctx.tx_hash,
        )
        if binding_error:
            return (False, binding_error)
        return None

    def _vt_governance_propose(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type != "GOVERNANCE_PROPOSE":
            return None
        # v13: the propose must carry the execution_payload it commits to;
        # shadow-only below the sentinel.
        propose_error = _v13_shadow_observe(
            ctx.session,
            ctx.chain_id,
            "GOVERNANCE_PROPOSE",
            ctx.tx_data.get("payload"),
            block_version=ctx.block_version,
            block_height=ctx.block_height,
            tx_hash=ctx.tx_hash,
        )
        if propose_error:
            return (False, propose_error)
        # v42 (#5118): after the payload-shape binding — a re-proposal is the
        # original sender's alone. Runs at validation AND through the mempool
        # admission parity path so the stranger's re-proposal never even
        # enters the pool.
        repropose_error = _governance_reproposal_sender_error(
            ctx.session,
            ctx.chain_id,
            ctx.tx_data.get("payload"),
            ctx.sender_addr,
            block_version=ctx.block_version,
            block_height=ctx.block_height,
        )
        if repropose_error:
            return (False, repropose_error)
        return None

    def _vt_stake_release_locks(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type != "STAKE_RELEASE" or ctx.block_version < 4:
            return None
        ok, why = _validate_stake_release_locks(
            ctx.session, ctx.chain_id, ctx.tx_data, ctx.tx_hash, ctx.value, ctx.recipient_addr, block_version=ctx.block_version
        )
        if not ok:
            return (False, why)
        return None

    def _vt_zero_value_cost(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if _is_zero_value_tx_type(ctx.tx_type, ctx.block_version) and ctx.value != 0:
            return (False, f"{ctx.tx_type} transactions must have value=0, got {ctx.value}")
        if _is_zero_value_tx_type(ctx.tx_type, ctx.block_version):
            ctx.total_cost = ctx.fee
        else:
            ctx.total_cost = ctx.value + ctx.fee
        return None

    def _vt_escrow_release_refund_job(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        # S-4 (v3): ESCROW_RELEASE/ESCROW_REFUND funds come from the per-escrow
        # address, not the sender (node wallet). We validate against the version
        # the lock was mined under so a v3 activation does not strand v2 locks.
        if ctx.tx_type not in ("ESCROW_RELEASE", "ESCROW_REFUND"):
            return None
        ctx.job_id = (ctx.tx_data.get("payload") or {}).get("job_id", "")
        if not ctx.job_id:
            return (False, f"{ctx.tx_type} payload must include job_id")
        ctx.lock_tx = _get_escrow_lock(ctx.session, ctx.chain_id, ctx.job_id)
        if not ctx.lock_tx:
            return (False, f"No ESCROW_LOCK found for {ctx.job_id}")
        ctx.lock_version = _get_escrow_lock_block_version(ctx.session, ctx.chain_id, ctx.job_id)
        if ctx.lock_version is None:
            ctx.lock_version = 2 if ctx.block_version < 3 else 3
        return None

    def _vt_escrow_beneficiary(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type not in ("ESCROW_RELEASE", "ESCROW_REFUND"):
            return None
        if ctx.block_version >= 23:
            # v23: the beneficiary is resolved across ALL sealed locks —
            # multiple locks with distinct payees (or an unresolvable one)
            # are ambiguous and refuse rather than guess.
            expected_beneficiary, beneficiary_ambiguous = _escrow_lock_beneficiaries(
                ctx.session, ctx.chain_id, ctx.job_id, ctx.tx_type
            )
            if beneficiary_ambiguous:
                return (
                    False,
                    f"{ctx.tx_type} for {ctx.job_id} has an ambiguous beneficiary across its locks — refusing to guess",
                )
        else:
            expected_beneficiary = _escrow_beneficiary(ctx.lock_tx, ctx.tx_type)
        if expected_beneficiary and _to_ait_address(ctx.recipient_addr) != expected_beneficiary:
            return (False, f"{ctx.tx_type} for {ctx.job_id} must pay {expected_beneficiary}, got {ctx.recipient_addr}")
        return None

    def _vt_escrow_obligation(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type not in ("ESCROW_RELEASE", "ESCROW_REFUND"):
            return None
        if ctx.block_version >= 23:
            # v23 obligation bound: value may not exceed the job's
            # remaining obligation (Σ locks − Σ prior settlements).
            # Custody balance is NOT the bound — third-party transfers
            # into the escrow address must not raise entitlement.
            obligation = _escrow_obligation_state(ctx.session, ctx.chain_id, ctx.job_id, exclude_tx_hash=ctx.tx_hash)
            if obligation["remaining"] is None:
                return (
                    False,
                    f"{ctx.tx_type} for {ctx.job_id} has an unbounded obligation (unparseable lock/settlement value) — refusing",
                )
            if ctx.value > obligation["remaining"]:
                return (
                    False,
                    f"{ctx.tx_type} for {ctx.job_id} exceeds remaining obligation {obligation['remaining']} "
                    f"(locked {obligation['obligation']}, settled {obligation['settled']})",
                )
        return None

    def _vt_escrow_authority(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type not in ("ESCROW_RELEASE", "ESCROW_REFUND"):
            return None
        if ctx.block_version >= 3:
            authority = _escrow_settlement_authority(ctx.session, ctx.chain_id, ctx.block_height)
            if authority is None:
                # v5 fails closed: with no authority configured any funded
                # signer may trigger the release/refund — paying the locked
                # beneficiary early (e.g. a provider paying itself before
                # doing the work). Below v5 the lenient rule stays so
                # sealed history mined without an authority still replays.
                if ctx.block_version >= 5:
                    return (
                        False,
                        f"{ctx.tx_type} requires a settlement authority: set the escrow_settlement_authority chain parameter",
                    )
            elif _to_ait_address(ctx.sender_addr) != authority:
                return (False, f"{ctx.tx_type} must be signed by settlement authority {authority}, got {ctx.sender_addr}")
        return None

    def _vt_escrow_funding(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type not in ("ESCROW_RELEASE", "ESCROW_REFUND"):
            return None
        if ctx.lock_version >= 3:
            # Funds are in the per-escrow address.
            escrow_addr = _escrow_address(ctx.job_id)
            if ctx.block_version >= 24:
                # #1314 V1: authoritative scalar custody read — bypasses
                # identity-map staleness after raw-SQL writes.
                _ebal, _enonce, escrow_exists = _st.read_current_account(ctx.session, ctx.chain_id, escrow_addr)
                ctx.escrow_balance = _ebal if _ebal is not None else 0
            else:
                escrow_account = ctx.session.get(Account, (ctx.chain_id, escrow_addr))
                escrow_exists = escrow_account is not None
                ctx.escrow_balance = escrow_account.balance if escrow_account else 0
            if not escrow_exists or ctx.escrow_balance < ctx.value:
                return (False, f"Escrow {ctx.job_id} has insufficient balance: {ctx.escrow_balance} < {ctx.value}")
            # The settlement authority pays only the fee, not the value.
            if ctx.sender_balance < ctx.fee:
                return (False, f"Insufficient balance for fee: {ctx.sender_balance} < {ctx.fee}")
        elif ctx.sender_balance < ctx.total_cost:
            return (False, f"Insufficient balance for {ctx.sender_addr}: {ctx.sender_balance} < {ctx.total_cost}")
        return None

    def _vt_sweep_params(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type != "ESCROW_FEE_SWEEP" or ctx.block_version < 11:
            return None
        # v11: the settlement authority sweeps a settled escrow's custody
        # residue to the governed fee recipient. No lock lookup — the
        # custody account is derived from the job_id, and a v2-era job has
        # none (a zero balance fails the balance check naturally). Order
        # matches state/admission_authority.py so the door mirrors apply.
        ctx.job_id = (ctx.tx_data.get("payload") or {}).get("job_id", "")
        if not ctx.job_id:
            return (False, "ESCROW_FEE_SWEEP payload must include job_id")
        authority = _escrow_settlement_authority(ctx.session, ctx.chain_id, ctx.block_height)
        # v11 postdates v5, so the fail-closed era check never applies:
        # an unset authority is always a refusal here.
        if authority is None:
            return (
                False,
                "ESCROW_FEE_SWEEP requires a settlement authority: set the escrow_settlement_authority chain parameter",
            )
        if _to_ait_address(ctx.sender_addr) != authority:
            return (
                False,
                f"ESCROW_FEE_SWEEP must be signed by settlement authority {authority}, got {ctx.sender_addr}",
            )
        return None

    def _vt_sweep_fee_recipient(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type != "ESCROW_FEE_SWEEP" or ctx.block_version < 11:
            return None
        fee_recipient = _escrow_fee_recipient(ctx.session, ctx.chain_id, ctx.block_height)
        if fee_recipient is None:
            return (
                False,
                "ESCROW_FEE_SWEEP requires a fee recipient: set the escrow_fee_recipient chain parameter",
            )
        if _to_ait_address(ctx.recipient_addr) != fee_recipient:
            return (False, f"ESCROW_FEE_SWEEP must pay {fee_recipient}, got {ctx.recipient_addr}")
        return None

    def _vt_sweep_custody(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type != "ESCROW_FEE_SWEEP" or ctx.block_version < 11:
            return None
        escrow_addr = _escrow_address(ctx.job_id)
        if ctx.block_version >= 24:
            _ebal, _enonce, escrow_exists = _st.read_current_account(ctx.session, ctx.chain_id, escrow_addr)
            ctx.escrow_balance = _ebal if _ebal is not None else 0
        else:
            escrow_account = ctx.session.get(Account, (ctx.chain_id, escrow_addr))
            escrow_exists = escrow_account is not None
            ctx.escrow_balance = escrow_account.balance if escrow_account else 0
        if not escrow_exists or ctx.escrow_balance < ctx.value:
            return (False, f"Escrow {ctx.job_id} has insufficient balance: {ctx.escrow_balance} < {ctx.value}")
        return None

    def _vt_sweep_obligation(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type != "ESCROW_FEE_SWEEP" or ctx.block_version < 11:
            return None
        if ctx.block_version >= 23:
            # v23: a sweep may take custody residue plus the governed fee
            # allowance (#1261) — never more of the job's outstanding
            # obligation than that.
            obligation = _escrow_obligation_state(
                ctx.session,
                ctx.chain_id,
                ctx.job_id,
                exclude_tx_hash=ctx.tx_hash,
                fee_cap_bps=_escrow_fee_cap_bps(ctx.session, ctx.chain_id, ctx.block_height),
            )
            if obligation["remaining"] is None:
                return (
                    False,
                    f"ESCROW_FEE_SWEEP for {ctx.job_id} has an unbounded obligation — refusing",
                )
            custody = ctx.escrow_balance
            sweepable = escrow_sweep_ceiling(custody, obligation["remaining"], obligation["fee_allowance"])
            if ctx.value > sweepable:
                return (
                    False,
                    f"ESCROW_FEE_SWEEP for {ctx.job_id} exceeds sweepable {sweepable} "
                    f"(custody {custody}, remaining obligation {obligation['remaining']}, "
                    f"fee allowance {obligation['fee_allowance']})",
                )
        return None

    def _vt_sweep_fee(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type != "ESCROW_FEE_SWEEP" or ctx.block_version < 11:
            return None
        # The settlement authority pays only the fee, not the value.
        if ctx.sender_balance < ctx.fee:
            return (False, f"Insufficient balance for fee: {ctx.sender_balance} < {ctx.fee}")
        return None

    def _vt_sender_balance(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type in ("ESCROW_RELEASE", "ESCROW_REFUND"):
            return None
        if ctx.tx_type == "ESCROW_FEE_SWEEP" and ctx.block_version >= 11:
            return None
        if ctx.sender_balance < ctx.total_cost:
            return (False, f"Insufficient balance for {ctx.sender_addr}: {ctx.sender_balance} < {ctx.total_cost}")
        return None

    def _vt_receipt_claim(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        # v0.25.5: recipient accounts are created on first credit during
        # block execution, so a release/refund/transfer to a never-before-seen
        # address is valid and becomes deterministic after mining.
        if ctx.tx_type != "RECEIPT_CLAIM":
            return None
        ctx.payload = ctx.tx_data.get("payload", {}) or {}
        receipt_id = ctx.payload.get("receipt_id")
        if not receipt_id:
            return (False, "RECEIPT_CLAIM transactions must include receipt_id in payload")
        receipt = ctx.session.exec(
            select(Receipt).where(Receipt.chain_id == ctx.chain_id, Receipt.receipt_id == receipt_id)
        ).first()
        if not receipt:
            # A claim may carry its own issuance: payload.receipt holds the
            # signed record and apply materialises the row deterministically,
            # so nodes that never served the issuing RPC reach the same
            # verdict (#687 — before this, nothing ever wrote the row, so the
            # type was admissible but nothing could honestly emit it).
            if _carried_receipt_record(ctx.payload, receipt_id) is None:
                return (False, f"Receipt not found: {receipt_id}")
        else:
            if receipt.status != "pending":
                return (False, f"Receipt already claimed or invalid: {receipt.status}")
            if not receipt.miner_signature or not isinstance(receipt.miner_signature, dict):
                return (False, f"Receipt {receipt_id} has invalid miner signature")
            if not receipt.coordinator_attestations or not isinstance(receipt.coordinator_attestations, list):
                return (False, f"Receipt {receipt_id} has invalid coordinator attestations")
        return None

    def _vt_ipfs_subscription(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type != "IPFS_SUBSCRIPTION":
            return None
        ctx.payload = ctx.tx_data.get("payload", {}) or {}
        if isinstance(ctx.payload, str):
            try:
                ctx.payload = json.loads(ctx.payload)
            except (RecursionError, TypeError, ValueError):  # malformed payload JSON decodes to the empty/default branch
                return (False, "IPFS_SUBSCRIPTION payload is not valid JSON")
        field_verdict = self._ipfs_subscription_field_verdict(ctx)
        if field_verdict is not None:
            return field_verdict
        v37_verdict = self._ipfs_subscription_v37_verdict(ctx)
        if v37_verdict is not None:
            return v37_verdict
        # Ensure recipient (island treasury) exists so the payment can be credited.
        # v22 (CONSENSUS-STATE-001, #1169): read-only validation — apply
        # ensures the recipient on its success path.
        if ctx.block_version < 22:
            _ensure_account(ctx.session, ctx.chain_id, ctx.recipient_addr)
        return None

    def _ipfs_subscription_field_verdict(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        """The cheap field-shape gates, in the exact order the pre-extraction
        inline block applied them (consensus verdicts are ordered — the first
        matching refusal text is the verdict). Extracted for the c901
        complexity ratchet; zero semantic change."""
        if not ctx.payload.get("island_id"):
            return (False, "IPFS_SUBSCRIPTION payload must include island_id")
        duration_blocks = ctx.payload.get("duration_blocks")
        if not isinstance(duration_blocks, int) or duration_blocks <= 0:
            return (False, "IPFS_SUBSCRIPTION payload must include positive duration_blocks")
        quota_bytes = ctx.payload.get("quota_bytes")
        if not isinstance(quota_bytes, int) or quota_bytes < 0:
            return (False, "IPFS_SUBSCRIPTION payload must include non-negative quota_bytes")
        if ctx.block_version >= 41 and quota_bytes == 0:
            # v41 (#5040): charged-but-useless — zero quota can never serve a byte.
            return (False, "IPFS_SUBSCRIPTION payload must include positive quota_bytes")
        if ctx.value <= 0:
            return (False, "IPFS_SUBSCRIPTION requires value > 0")
        return None

    def _ipfs_subscription_v37_verdict(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        """v37 (#5039): strict typing + overflow-safety bounds. Pre-rung
        these fields need only exist with the right sign, so a 2**63
        duration or quota passes validation here and raises
        OverflowError at flush, a list island_id raises
        sqlite3.ProgrammingError at bind — and the proposer aborts the
        whole block proposal for it, repeatable at no cost to the
        sender. The pure-path validation refuses the same shapes; the
        accumulated row-quota bound is only enforceable here, where
        chain state is readable (the pure path is deliberately
        session-free; it is also production-inert above v8, and the
        per-transaction cap it does enforce bounds the growth rate).
        """
        if ctx.block_version < 37:
            return None
        from .pure_state_transition_compute import (
            IPFS_SUB_MAX_QUOTA_BYTES_TOTAL,
            _ipfs_subscription_v37_field_error,
        )

        strict_error = _ipfs_subscription_v37_field_error(ctx.payload)
        if strict_error is not None:
            return (False, strict_error)
        if ctx.block_version >= 44:
            # #5189: at v44 a renewal *replaces* the row quota rather than
            # adding to it — the additive projection below would refuse
            # legitimate renewals (existing + new over the total cap) whose
            # post-replacement outcome is small. The replacement projection
            # is simply the payload quota itself, already bounded per-tx by
            # the field check above, so the row read is vacuous at v44+.
            return None
        existing_sub = ctx.session.exec(
            select(IPFSSubscription).where(
                IPFSSubscription.chain_id == ctx.chain_id,
                IPFSSubscription.island_id == str(ctx.payload.get("island_id")),
                IPFSSubscription.member_address == ctx.sender_addr,
            )
        ).first()
        if existing_sub is None:
            return None
        try:
            accumulated = int(existing_sub.quota_bytes or 0) + int(ctx.payload.get("quota_bytes") or 0)
        except (TypeError, ValueError, OverflowError):
            return (False, "IPFS_SUBSCRIPTION quota accumulation overflow")
        if accumulated > IPFS_SUB_MAX_QUOTA_BYTES_TOTAL:
            return (False, f"IPFS_SUBSCRIPTION accumulated quota {accumulated} would exceed {IPFS_SUB_MAX_QUOTA_BYTES_TOTAL}")
        return None

    def _vt_bond_lock_v20(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type != "BOND_LOCK" or ctx.block_version < 20:
            return None
        # v20 (#1067): the provider in the payload must be the signer —
        # any account could previously top up a bond with a huge lock_days
        # and push the victim's locked_until a century out, or open a bond
        # in someone else's name. lock_days is bounded here so a giant
        # value cannot raise OverflowError inside apply after the debit.
        _v20_payload = ctx.tx_data.get("payload") or {}
        _v20_sender = _to_ait_address(ctx.tx_data.get("from") or "")
        if _v20_sender != _to_ait_address(_v20_payload.get("provider") or ""):
            return (False, "BOND_LOCK refused: signer is not the bond provider")
        try:
            _v20_days = int(_v20_payload.get("lock_days", 30))
        except (TypeError, ValueError, OverflowError):
            return (False, "BOND_LOCK refused: invalid lock_days")
        if not 1 <= _v20_days <= 3650:
            return (False, "BOND_LOCK refused: lock_days out of range (1-3650)")
        return None

    def _vt_bond_lock_v19(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type != "BOND_LOCK" or ctx.block_version < 19:
            return None
        # v19 (BOND-LOCK-TOPUP-SLASHED-1, #782): a top-up on a bond row that
        # is not status=active used to raise ``amount`` while the row kept
        # its terminal status — the added funds could never be released or
        # slashed again (both lookups require ``active``). Refuse at
        # validate and admission; below v19 replay keeps the old behavior.
        bond_id = (ctx.tx_data.get("payload") or {}).get("bond_id")
        if bond_id:
            existing_bond = ctx.session.exec(
                select(Bond).where(Bond.chain_id == ctx.chain_id, Bond.bond_id == bond_id)
            ).first()
            if existing_bond is not None and existing_bond.status != "active":
                return (
                    False,
                    f"BOND_LOCK top-up refused: bond {bond_id} is {existing_bond.status}, not active",
                )
        return None

    def _vt_bond_v22(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.tx_type not in ("BOND_LOCK", "BOND_RELEASE") or ctx.block_version < 22:
            return None
        # v22 (BOND-RELEASE-001, BOND-LOCK-TOPUP-PROVIDER-MISMATCH,
        # #1166/#1167): persisted-provider ownership, mandatory
        # payload.provider binding, absolute lock ceiling, NULL
        # fail-closed. Hard reject — validate False means zero
        # mutation (no fee, no nonce). Read-only verdict; placed with
        # the other BOND checks, before any account-ensuring branch
        # that could apply to these types (none exist).
        bond_error = bond_tx_verdict(
            ctx.session,
            ctx.chain_id,
            ctx.tx_type,
            ctx.tx_data.get("payload"),
            ctx.sender_addr,
            ctx.recipient_addr,
            ctx.value,
            block_version=ctx.block_version,
            block_time=ctx.block_time,
            block_height=ctx.block_height,
        )
        if bond_error:
            return (False, bond_error)
        return None

    def _vt_agent_spend(self, ctx: _TxValidationCtx) -> tuple[bool, str] | None:
        if ctx.block_version < 21:
            return None
        # v21 (AGENT-SPEND-B-1, #1142): on-chain agent spend sessions.
        # Grant/revoke lifecycle checks plus session-bound TRANSFER and
        # ESCROW_LOCK enforcement (live session, op allowed, daily cap
        # fits). Read-only — the ledger charge lives in apply. Runs last
        # like the other door checks: signature and nonce are already
        # verified, so ``sender`` here is the authenticated signer.
        spend_error = agent_spend_verdict(
            ctx.session,
            ctx.chain_id,
            ctx.sender_addr,
            ctx.tx_type,
            ctx.tx_data.get("payload"),
            ctx.value,
            ctx.block_height,
            block_version=ctx.block_version,
        )
        if spend_error:
            return (False, spend_error)
        return None
