"""PBFT gossip-message intake, split out of ``pbft.py``.

Pure code motion: the methods below are the ``PBFTConsensus`` inbound path —
``handle_incoming_message`` and the per-type vote handlers — unchanged, now
living on ``_IntakeMixin``. Signature verification, membership checks,
sequence/view window bounds and the commit-quorum execute trigger behave
byte-identically to the pre-split ``pbft.py``.

Import ``aitbc_chain.consensus.pbft`` (it wires these mixins into
``PBFTConsensus``); this module is not meant to be imported directly.
"""

from __future__ import annotations

import time
from typing import Any

from aitbc.crypto.signature_recovery import canonical_address

from ..config import settings
from ..metrics import metrics_registry, record_pbft_vote
from . import pbft_trace
from .pbft import PBFTMessage, PBFTMessageType, _PbftBaseMixin, logger
from .pbft_view_change import (
    NV_MESSAGE_TYPE,
    PB_MESSAGE_TYPE,
    PF_MESSAGE_TYPE,
    VC_MESSAGE_TYPE,
    proposal_body_bound,
    view_change_active,
)


class _IntakeMixin(_PbftBaseMixin):
    async def handle_incoming_message(self, message_data: dict[str, Any]) -> None:
        """Handle an incoming gossip message (B7/C5).

        Reconstructs a :class:`PBFTMessage` from the dict, verifies its
        signature, and routes it to the appropriate phase handler based
        on ``message_type``. When enough prepare or commit messages are
        collected, it triggers the next PBFT phase for the local validator.
        """
        self._recalculate_fault_tolerance()
        # #2005 F3-C: VIEW_CHANGE and NEW_VIEW are dict payloads with their
        # own schemas (lock / vc_set / chosen_hash) — they are NOT
        # PBFTMessage votes and never enter the phase buckets. Routed before
        # reconstruction; dormant while the gate is unset.
        if await self._route_view_change_message(message_data):
            return
        message = self._pbft_message_from_dict(message_data)
        if message is None:
            pbft_trace.intake_drop("malformed", message_data, **pbft_trace.payload_shape(message_data))
            return  # malformed message — drop
        pbft_trace.stamp_rx(message)

        # B6: verify the signature before processing
        if not self._verify_message_signature(message):
            pbft_trace.intake_drop("bad_signature", message)
            return

        # Intake bounds (#1060): sequence/view must coerce to non-negative ints
        # within a window of the local position — a poisoned key used to crash
        # _cleanup_messages/handle_view_change and a far-future one lingered.
        if not self._message_intake_ok(message):
            pbft_trace.intake_drop(
                "out_of_bounds", message, cur_seq=self.state.current_sequence, cur_view=self.state.current_view
            )
            return

        # The signed digest must recompute from the (unsigned) block_hash +
        # bounded fields — otherwise block_hash rides unsigned and a swapped
        # hash still verifies (#1059).
        if message.digest != self.get_message_digest(message.block_hash, message.sequence_number, message.view_number):
            pbft_trace.intake_drop("digest_mismatch", message)
            return

        # Membership gate: a prepare or commit only carries weight when its
        # sender is in the active consensus set. A valid signature from an
        # address outside the set is still not a vote — without this check any
        # key could inject a quorum and drive commit quorum to execute_phase.
        # An empty participant view stays permissive so single-proposer or
        # not-yet-configured deployments are unaffected (same policy as
        # _is_scheduled_proposer).
        if not self._consensus_membership_ok(message):
            pbft_trace.intake_drop("not_participant", message)
            return

        key = f"{message.sequence_number}:{message.view_number}"

        # Route to the appropriate phase handler
        if message.message_type == PBFTMessageType.PRE_PREPARE:
            await self._handle_pre_prepare_vote(message, key)
        elif message.message_type == PBFTMessageType.PREPARE:
            await self._handle_prepare_vote(message, key)
        elif message.message_type == PBFTMessageType.COMMIT:
            await self._handle_commit_vote(message, key)

    async def _route_view_change_message(self, message_data: Any) -> bool:
        """Dispatch a VIEW_CHANGE/NEW_VIEW dict payload; True when handled."""
        if not isinstance(message_data, dict):
            return False
        mtype = message_data.get("message_type")
        if mtype in (VC_MESSAGE_TYPE, NV_MESSAGE_TYPE):
            pbft_trace.trace(
                "accept_vc",
                type=mtype,
                sender=pbft_trace._short(message_data.get("sender")),
                hr=f"{message_data.get('sequence_number')}:{message_data.get('view_number')}",
            )
        if mtype == VC_MESSAGE_TYPE:
            await self._handle_view_change_payload(message_data)
            return True
        if mtype == NV_MESSAGE_TYPE:
            await self._handle_new_view_payload(message_data)
            return True
        if mtype == PF_MESSAGE_TYPE:
            await self._handle_proposal_fetch(message_data)
            return True
        if mtype == PB_MESSAGE_TYPE:
            self._handle_proposal_body(message_data)
            return True
        return False

    @staticmethod
    def _pbft_message_from_dict(message_data: dict[str, Any]) -> PBFTMessage | None:
        """Reconstruct a PBFTMessage; None on a malformed payload."""
        try:
            return PBFTMessage(
                message_type=PBFTMessageType(message_data["message_type"]),
                sender=message_data["sender"],
                view_number=message_data["view_number"],
                sequence_number=message_data["sequence_number"],
                digest=message_data["digest"],
                signature=message_data.get("signature", ""),
                timestamp=message_data.get("timestamp", time.time()),
                block_hash=message_data.get("block_hash", ""),
                block=message_data.get("block"),
                new_view=message_data.get("new_view"),
            )
        except (KeyError, ValueError):
            return None

    def _message_intake_ok(self, message: PBFTMessage) -> bool:
        """Coerce/bound sequence+view in place; False drops the message."""
        try:
            seq = int(message.sequence_number)
            view = int(message.view_number)
        except (TypeError, ValueError):
            return False  # non-integer sequence/view — drop
        if seq < 0 or view < 0:
            return False
        max_seq = self.state.current_sequence + getattr(settings, "pbft_max_sequence_ahead", 512)
        max_view = self.state.current_view + getattr(settings, "pbft_max_view_ahead", 64)
        if seq > max_seq or view > max_view:
            return False  # far-future sequence/view — drop
        message.sequence_number = seq
        message.view_number = view
        return True

    def _vote_membership_set(self, sequence: int) -> list[str] | frozenset[str]:
        """The validator list a vote at ``sequence`` is weighed against (#5322).

        Strict era: the #5318 strict-certificate derivation — deployment-configured
        validators minus chain removals at or below ``sequence - 1`` — so intake
        acceptance counts the same members as the vote finalization/certificate
        side. Pre-fix this gate read the node's accumulated validator rows, which
        never shrink when a validator leaves ``VALIDATOR_SET``: two nodes with
        different accumulation histories accepted different votes for the same
        height, and a configured validator missing from local rows had its honest
        votes dropped here while the counting side expected them.

        Legacy era: the row-derived participant list, unchanged — no uniform list
        exists pre-strict; the path is arming the strict height, exactly as in
        #5321.
        """
        from .pbft_certificate import strict_certificate_active

        if strict_certificate_active(sequence):
            return self.consensus.strict_certificate_validator_set(sequence)
        return self.consensus.get_consensus_participants()

    def _consensus_membership_ok(self, message: PBFTMessage) -> bool:
        """False drops a PREPARE/COMMIT whose sender is outside the consensus set."""
        if message.message_type not in (PBFTMessageType.PREPARE, PBFTMessageType.COMMIT):
            return True
        participants = {canonical_address(a) for a in self._vote_membership_set(message.sequence_number)}
        if participants and canonical_address(message.sender) not in participants:
            logger.warning(
                "PBFT dropping %s for height %s round %s from %s: sender is not a consensus participant",
                message.message_type.value,
                message.sequence_number,
                message.view_number,
                message.sender,
            )
            return False
        return True

    def _note_accepted_vote(self, message: PBFTMessage) -> None:
        """#3804: count an intake-accepted vote per validator and phase.

        The local validator's own votes are counted where gossip publishes
        them (``_send_to_validator``); skipping that sender here keeps a
        looped-back self-delivery from double-counting — PREPARE/COMMIT
        self-messages die on the duplicate check before ``accepted`` anyway,
        but PRE_PREPARE has no dedup and would count twice.
        """
        local = canonical_address(self._local_validator or "")
        if local and canonical_address(message.sender) == local:
            return
        record_pbft_vote(self._chain_id, message.sender, message.message_type.value)

    async def _handle_pre_prepare_vote(self, message: PBFTMessage, key: str) -> None:
        if not self._is_scheduled_proposer(message.sender, message.sequence_number, message.view_number):
            logger.warning(
                "PBFT dropping pre-prepare for height %s round %s from %s: not the scheduled proposer",
                message.sequence_number,
                message.view_number,
                message.sender,
            )
            pbft_trace.intake_drop("not_scheduled_proposer", message)
            return
        # #5018: a proposer that lags behind the chain offers a second block at
        # a sealed height. Dropped before it can move the view or a floor.
        if self._refuse_sealed_rival(message.sequence_number, message.view_number, message.block_hash, "pre-prepare"):
            pbft_trace.intake_drop("sealed_height_rival", message)
            return
        # Follow the rotation the proposer's round implies. Every node
        # derives the same round from the same on-chain timestamps, so a
        # pre-prepare carrying a higher one is the view change arriving.
        self._adopt_round_as_view(message.view_number)
        # #2005 F3-C: while the gate is armed, an extended pre-prepare
        # carries the NEW_VIEW proof and the full proposal body. The NV
        # is verified and stored FIRST so the vote gate below can see
        # it; the body is persisted BEFORE any PREPARE may be broadcast
        # (Option R, fail closed); then the floor rises to this view.
        if view_change_active(message.sequence_number):
            if isinstance(message.new_view, dict):
                await self._handle_new_view_payload(message.new_view)
            if isinstance(message.block, dict) and proposal_body_bound(
                message.block, message.block_hash, message.sequence_number
            ):
                # #5292: the probe runs HERE, before persistence — the vote
                # gate only probes bodies that were never persisted, so a
                # body persisted unprobed at intake would flow to a prepare
                # vote with the result check never firing: the exact blind
                # vote path the audit indicted. The invariant is
                # ``_proposal_persisted == True`` ⟹ this node's post-state
                # probe passed for the body (or the gate is dormant).
                # Ordering is load-bearing: the probe copies the database,
                # so it is gated on the cheap cryptographic checks — without
                # them any unauthenticated gossip body could force probe work.
                # A crypto-invalid body skips only the probe and falls through
                # to the store gauntlet exactly as before (which refuses it);
                # only a probe REFUSAL drops the pre-prepare, because a
                # wrong-result block must not even engage the view machinery.
                from .pbft_view_change import proposal_body_signed

                probe_refusal = None
                if proposal_body_signed(message.block) and self._body_hash_recomputes(message.block, message.block_hash):
                    probe_refusal = await self._vc_post_state_refusal(message.sequence_number, message.block)
                if probe_refusal is not None:
                    metrics_registry.increment("pbft_view_change_proposal_post_state_refused_total")
                    logger.warning(
                        "PBFT dropping pre-prepare at seq %s view %s: post-state probe — %s",
                        message.sequence_number,
                        message.view_number,
                        probe_refusal,
                    )
                    pbft_trace.intake_drop("post_state_refused", message)
                    return
                message._proposal_persisted = self._vc_proposal_store(
                    message.sequence_number, message.block_hash, message.block, message.sender, message.view_number
                )
            await self._ensure_view_change_sent(message.sequence_number, message.view_number, message.block_hash)
        pbft_trace.accepted(message)
        self._note_accepted_vote(message)
        self.state.pre_prepare_messages[key] = message
        # asyncio.Event.set is synchronous
        self._message_event.set()  # ratchet: unawaited-async
        # As a validator, respond with a prepare for this pre-prepare
        if self._local_validator and message.sender != self._local_validator and key not in self._local_prepared:
            await self.prepare_phase(self._local_validator, message)

    async def _handle_prepare_vote(self, message: PBFTMessage, key: str) -> None:
        # Feed the slashing detector BEFORE the silent duplicate drop:
        # a same-sender prepare for a different block at the same round is
        # a double-sign — it used to vanish into the dedup branch (#1062).
        if settings.consensus_slashing_enabled:
            self.consensus.record_prepare(message.sender, message.block_hash, message.view_number, message=message)
        if key not in self.state.prepared_messages:
            self.state.prepared_messages[key] = []
        # #5340: the dedup identity is the canonical sender — one key-holder
        # writing its address in a second casing must not file a second vote.
        # The message text itself is never rewritten: it is signed payload.
        if any(
            canonical_address(str(m.sender)) == canonical_address(str(message.sender))
            for m in self.state.prepared_messages[key]
        ):
            pbft_trace.intake_drop("duplicate_prepare", message)
            return  # ignore duplicate prepare from same sender
        pbft_trace.accepted(message)
        self._note_accepted_vote(message)
        self.state.prepared_messages[key].append(message)
        # asyncio.Event.set is synchronous
        self._message_event.set()  # ratchet: unawaited-async
        if self._local_validator:
            await self._maybe_send_commit(key)

    async def _handle_commit_vote(self, message: PBFTMessage, key: str) -> None:
        # Feed the slashing detector BEFORE the silent duplicate drop —
        # symmetric to the PREPARE branch (#1235): a same-sender commit
        # for a different digest at the same round is a double-sign.
        if settings.consensus_slashing_enabled:
            self.consensus.record_commit(message.sender, message.block_hash, message.view_number, message=message)
        if key not in self.state.committed_messages:
            self.state.committed_messages[key] = []
        # #5340: canonical dedup, symmetric to the prepare branch.
        if any(
            canonical_address(str(m.sender)) == canonical_address(str(message.sender))
            for m in self.state.committed_messages[key]
        ):
            pbft_trace.intake_drop("duplicate_commit", message)
            return  # ignore duplicate commit from same sender
        pbft_trace.accepted(message)
        self._note_accepted_vote(message)
        self.state.committed_messages[key].append(message)
        # asyncio.Event.set is synchronous
        self._message_event.set()  # ratchet: unawaited-async
        pp_digest = self._pre_prepare_digest(key)
        if (
            pp_digest is not None
            and self._digest_count(self.state.committed_messages[key], pp_digest) >= self.required_messages
        ):
            await self.execute_phase(key)
