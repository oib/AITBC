"""Slashing conditions: detection and penalties for validator misbehaviour.

V23-48. ``SlashingEvent.slash_amount`` was not an amount. It held a *rate* — 0.05 to 0.5,
straight from ``slash_rates`` — and ``apply_slashing`` multiplied it by ``validator.stake``
to get the quantity actually deducted, which was then **discarded**. Nothing recorded how
much a validator lost.

So ``calculate_total_slashed`` summed rates and returned them as "total amount slashed": three
double-signs reported 1.5, meaning 1.5 AIT to anyone reading it, when the real total depended
on a stake nobody had written down. It could not be fixed by changing that function, because
the number it needed had never been stored.

The event now carries three separate quantities:

    slash_rate       the fraction, set at detection      (0.05 - 0.5)
    stake_before     the stake at the moment of slashing (None until applied)
    slashed_amount   what was actually deducted          (None until applied)

``stake_before`` is what makes the record auditable rather than merely correct: with the rate
and the pre-slash stake, ``slashed_amount`` can be re-derived and checked, and a validator can
be shown *why* it lost what it lost.
"""

import hashlib
import json
import time
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum

from ..metrics import metrics_registry
from .multi_validator_poa import Validator, ValidatorRole

# #1940 F3-A: evidence kind for a validator that COMMIT two different
# ``block_hash`` values at the same ``sequence_number`` (chain height) in
# different PBFT ``view_number``s. The commit vote is the quorum/finality
# vote certificates count, so the pair is slashable equivocation; prepare
# votes legitimately rotate across views and stay non-slashable. Armed by
# ``pbft_cross_view_commit_lock_height`` / the on-chain
# ``validator_deactivation_pbft_cross_view_evidence_height`` parameter —
# dormant (None) by default.
PBFT_CROSS_VIEW_VOTE_EQUIVOCATION = "pbft_cross_view_vote_equivocation"


class SlashingCondition(Enum):
    DOUBLE_SIGN = "double_sign"
    UNAVAILABLE = "unavailable"
    INVALID_BLOCK = "invalid_block"
    SLOW_RESPONSE = "slow_response"


@dataclass
class SlashingEvent:
    validator_address: str
    condition: SlashingCondition
    evidence: str
    block_height: int
    timestamp: float
    # not-money: a fraction of stake (0.05-0.5) from slash_rates. Was called `slash_amount`,
    # which is what made `calculate_total_slashed` wrong -- see the module docstring.
    slash_rate: float
    # Both None until apply_slashing() runs: a detected event is not a levied one, and
    # recording an amount for a penalty that was never applied would be its own lie.
    stake_before: Decimal | None = None
    slashed_amount: Decimal | None = None
    # #1206 canonical evidence fields: structured equivocation data so the
    # evidence bundle/hash is reproducible on any node. ``hash_a``/``hash_b``
    # are the two conflicting digests in sorted order; ``round_number`` is the
    # consensus round (None for height-only locks and non-equivocation events).
    round_number: int | None = None
    hash_a: str = ""
    hash_b: str = ""

    @property
    def is_applied(self) -> bool:
        """Whether this event actually cost the validator anything."""
        return self.slashed_amount is not None


# Below this, a validator is demoted to standby. Named because it is now compared against a
# Decimal stake, and a bare `100` next to money reads as a magic number.
MIN_ACTIVE_STAKE = Decimal("100")


def _cross_view_message_order(message: dict) -> tuple[int, str, str]:
    """Deterministic order for cross-view evidence messages (#1940 F3-A).

    ``(view_number, block_hash.lower(), signature)`` — observation order must
    not change the canonical evidence. Non-int views sort first; the
    signature tiebreak keeps the order total even for duplicate
    ``(view, hash)`` records.
    """
    view = message.get("view_number")
    return (
        view if isinstance(view, int) and not isinstance(view, bool) else -1,
        str(message.get("block_hash", "")).lower(),
        str(message.get("signature", "")),
    )


def _sorted_hash_pair(hash_a: str, hash_b: str) -> tuple[str, str]:
    """Canonical order for an equivocation pair — observation order must not
    change the evidence (#1206)."""
    return (hash_a, hash_b) if hash_a.lower() <= hash_b.lower() else (hash_b, hash_a)


def _equivocation_dedup_key(event: SlashingEvent) -> str:
    """Canonical dedup key for a slashing event (#1206 / #1263).

    Covers validator, condition, height and the structured equivocation
    fields — deliberately excludes ``timestamp`` (wall-clock, differs per
    observer), ``stake_before``/``slashed_amount`` (local mutation), and the
    ``evidence`` payload whenever the structured hash pair is present: the
    same offense recorded as legacy free-text, hash-only JSON, or
    signature-bearing JSON is ONE event (#1263), and re-observation can
    never double-append or double-slash. Non-equivocation events (no hash
    pair) keep ``evidence`` in the key so distinct offenses stay distinct.
    """
    from aitbc.crypto.signature_recovery import canonical_address

    payload = {
        "validator_address": canonical_address(event.validator_address),
        "condition": event.condition.value,
        "block_height": event.block_height,
        "round_number": event.round_number,
        "hash_a": event.hash_a,
        "hash_b": event.hash_b,
    }
    ep = _evidence_payload(event) if (event.hash_a or event.hash_b) else None
    if not (event.hash_a or event.hash_b):
        payload["evidence"] = event.evidence
    else:
        # #5313: vote_equivocation dedup keys on chain height + hash pair — not
        # the vote-store round — so a legacy mis-stored record upgrades to
        # signed evidence and new height-scoped events collapse correctly.
        if ep is not None and ep.get("kind") == "vote_equivocation":
            payload["block_height"] = _double_sign_bucket_height(event)
            payload["round_number"] = None
        # #1940 F3-A: a cross-view commit equivocation keys on the view pair
        # too — two different view pairs can carry the same block-hash pair,
        # and collapsing them would silently drop a distinct offense. Every
        # other kind keeps the byte-identical pre-F3-A key.
        if ep is not None and ep.get("kind") == PBFT_CROSS_VIEW_VOTE_EQUIVOCATION:
            payload["cross_view_sequence"] = ep.get("sequence")
            payload["cross_view_phase"] = ep.get("phase")
            payload["cross_view_views"] = ep.get("views")
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _evidence_payload(event: SlashingEvent) -> dict | None:
    """Parsed JSON payload of ``event.evidence``, or None for free-text/legacy."""
    try:
        payload = json.loads(event.evidence)
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def event_signature_evidence(event: SlashingEvent) -> dict | None:
    """The signature-bearing payload of an equivocation event (#1263), or None.

    Returns the parsed evidence dict when it carries a non-empty
    ``attestations`` (attestation equivocation) or ``messages`` (vote
    equivocation) list — the material on-chain verification needs. Hash-only
    and free-text records return None: they stay advisory but can never
    satisfy the ``validator_deactivation_evidence_required`` gate.
    """
    payload = _evidence_payload(event)
    if payload is None:
        return None
    for key in ("attestations", "messages"):
        entries = payload.get(key)
        if isinstance(entries, list) and entries:
            return payload
    return None


def event_is_equivocation_claim(event: SlashingEvent) -> bool:
    """Whether the event claims an equivocation offense (verifiable or not)."""
    payload = _evidence_payload(event)
    if payload is not None:
        return payload.get("kind") in (
            "attestation_equivocation",
            "vote_equivocation",
            PBFT_CROSS_VIEW_VOTE_EQUIVOCATION,
        )
    return event.evidence.startswith("Double sign detected")


def slashing_event_record(event: SlashingEvent) -> dict:
    """Canonical persisted/draft record shape for a SlashingEvent (#1263).

    Single source for ``ConsensusState.slashing_events_json`` and the
    ``VALIDATOR_DEACTIVATE`` v2 ``evidence`` payload — the two must stay
    byte-identical or ``evidence_hash`` binding breaks.
    """
    return {
        "validator_address": event.validator_address,
        "condition": event.condition.value,
        "evidence": event.evidence,
        "block_height": event.block_height,
        "timestamp": event.timestamp,
        "slash_rate": event.slash_rate,
        "stake_before": None if event.stake_before is None else str(event.stake_before),
        "slashed_amount": None if event.slashed_amount is None else str(event.slashed_amount),
        "round_number": event.round_number,
        "hash_a": event.hash_a,
        "hash_b": event.hash_b,
    }


def _max_events_per_height() -> int:
    """``slashing_max_events_per_height`` (0 = unbounded, the explicit legacy opt-out).

    The shipped default is the named bounded default from ``config_consensus`` —
    not zero — even when a settings object lacks the attribute (for example a
    mixed-version test double). Only an explicit configured 0 disables the cap.
    """
    from ..config import settings
    from ..config_consensus import DEFAULT_SLASHING_MAX_EVENTS_PER_HEIGHT

    return int(getattr(settings, "slashing_max_events_per_height", DEFAULT_SLASHING_MAX_EVENTS_PER_HEIGHT) or 0)


def _double_sign_bucket_height(event: SlashingEvent) -> int:
    """Height used for per-height caps, TTL, and the #2130 gate (#5313).

    Legacy ``vote_equivocation`` events stored the PBFT vote-store round in
    ``block_height`` (nearly always 0). Resolve the bucket from the evidence
    ``sequence`` when that mis-storage shape is detectable; height-scoped events
    (``round_number`` set since #5313) already carry the chain height.
    """
    if event.condition is not SlashingCondition.DOUBLE_SIGN:
        return event.block_height
    ep = _evidence_payload(event)
    if ep is None or ep.get("kind") != "vote_equivocation":
        return event.block_height
    sequence = ep.get("sequence")
    if not isinstance(sequence, int) or isinstance(sequence, bool):
        return event.block_height
    if event.round_number is not None:
        return event.block_height
    legacy_round = ep.get("view")
    if event.block_height == legacy_round and sequence != event.block_height:
        return sequence
    return event.block_height


def _height_key(event: SlashingEvent) -> tuple[str, str, int]:
    from aitbc.crypto.signature_recovery import canonical_address

    height = event.block_height
    if event.condition is SlashingCondition.DOUBLE_SIGN:
        height = _double_sign_bucket_height(event)
    return (canonical_address(event.validator_address), event.condition.value, height)


def cap_history_per_height(events: list[SlashingEvent], cap: int) -> list[SlashingEvent]:
    """Keep at most ``cap`` events per (validator, condition, height) (#2118).

    Signature-bearing events are kept first (verifiable deactivation evidence must
    survive a flood of advisory records), then the oldest unsigned ones; the
    original order is preserved. ``cap <= 0`` returns the list unchanged. Used when
    loading a persisted history that was written before the cap existed.
    """
    if cap <= 0:
        return events
    buckets: dict[tuple[str, str, int], list[SlashingEvent]] = {}
    for event in events:
        buckets.setdefault(_height_key(event), []).append(event)
    keep: set[int] = set()
    for bucket in buckets.values():
        # Levied events first (#2127: the audit trail of an executed penalty must
        # not be compacted away), then signed evidence, then the oldest advisory.
        levied = [e for e in bucket if e.is_applied]
        signed = [e for e in bucket if not e.is_applied and event_signature_evidence(e) is not None]
        unsigned = [e for e in bucket if not e.is_applied and event_signature_evidence(e) is None]
        keep.update(id(e) for e in (levied + signed + unsigned)[:cap])
    return [e for e in events if id(e) in keep]


def _persist_max_per_validator() -> int:
    """``slashing_history_persist_max_per_validator`` (0 = unbounded, explicit opt-out)."""
    from ..config import settings
    from ..config_consensus import DEFAULT_SLASHING_HISTORY_PERSIST_MAX_PER_VALIDATOR

    return int(
        getattr(settings, "slashing_history_persist_max_per_validator", DEFAULT_SLASHING_HISTORY_PERSIST_MAX_PER_VALIDATOR)
        or 0
    )


def _fold_pruned_summary(summary: dict[str, dict], validator: str, dropped_keys: list[str]) -> None:
    """Fold one batch of dropped dedup keys into a validator's count/digest."""
    if not dropped_keys:
        return
    keys = sorted(dropped_keys)
    prev = summary.get(validator, {"count": 0, "digest": ""})
    digest = hashlib.sha256((prev["digest"] + "".join(keys)).encode()).hexdigest()
    summary[validator] = {"count": prev["count"] + len(keys), "digest": digest}


def prune_expired_advisory_events(
    events: list[SlashingEvent], min_block_height: int | None, summary: dict[str, dict] | None = None
) -> tuple[list[SlashingEvent], dict[str, dict]]:
    """Drop expired unsigned advisory DOUBLE_SIGN records; summarise the rest (#3822).

    ``min_block_height`` is exclusive: events at or above it are retained. Only a
    record that is all three of (a) DOUBLE_SIGN, (b) unlevied and (c) unsigned may
    be age-pruned. The on-chain TTL expires only DOUBLE_SIGN evidence; levied events
    are the audit record of an executed penalty (#2127); and signature-bearing events
    are the only records that can satisfy the armed deactivation evidence gate. The
    TTL is chain-parameter controlled and may be changed later, so this local cache
    deliberately keeps verifiable evidence even after the current horizon rather than
    making a one-way deletion of the only useful proof. Unsigned advisories can never
    satisfy that gate; once they are beyond TTL plus the caller's reorg margin they
    are memory pressure, not consensus evidence.
    """
    from aitbc.crypto.signature_recovery import canonical_address

    out_summary = {k: dict(v) for k, v in (summary or {}).items()}
    if min_block_height is None:
        return events, out_summary
    kept: list[SlashingEvent] = []
    dropped: dict[str, list[str]] = {}
    for event in events:
        prunable = (
            event.condition is SlashingCondition.DOUBLE_SIGN
            and event.block_height < min_block_height
            and not event.is_applied
            and event_signature_evidence(event) is None
        )
        if not prunable:
            kept.append(event)
            continue
        validator = canonical_address(event.validator_address)
        dropped.setdefault(validator, []).append(_equivocation_dedup_key(event))
    for validator, keys in dropped.items():
        _fold_pruned_summary(out_summary, validator, keys)
    return kept, out_summary


def bound_history_per_validator(
    events: list[SlashingEvent], limit: int, summary: dict[str, dict] | None = None
) -> tuple[list[SlashingEvent], dict[str, dict]]:
    """Keep the newest ``limit`` events per validator; summarise the rest (#2131).

    Levied events always survive (#2127 audit trail), then signature-bearing
    evidence, then advisory records, newest first within each class; order is
    preserved. Dropped events fold into ``summary[validator] = {"count", "digest"}``
    (digest chains the sorted dedup keys of the dropped events onto the previous
    digest, so it is deterministic). ``limit <= 0`` returns the inputs unchanged.
    """
    from aitbc.crypto.signature_recovery import canonical_address

    out_summary = {k: dict(v) for k, v in (summary or {}).items()}
    if limit <= 0:
        return events, out_summary
    by_validator: dict[str, list[SlashingEvent]] = {}
    for event in events:
        by_validator.setdefault(canonical_address(event.validator_address), []).append(event)
    keep: set[int] = set()
    for validator, bucket in by_validator.items():
        if len(bucket) <= limit:
            keep.update(id(e) for e in bucket)
            continue
        levied = [e for e in bucket if e.is_applied]
        signed = [e for e in bucket if not e.is_applied and event_signature_evidence(e) is not None]
        unsigned = [e for e in bucket if not e.is_applied and event_signature_evidence(e) is None]
        room = max(limit - len(levied), 0)
        kept = levied + (signed[::-1] + unsigned[::-1])[:room]
        keep.update(id(e) for e in kept)
        dropped = [_equivocation_dedup_key(e) for e in bucket if id(e) not in keep]
        _fold_pruned_summary(out_summary, validator, dropped)
    return [e for e in events if id(e) in keep], out_summary


def _remove_by_identity(events: list[SlashingEvent], victim: SlashingEvent) -> bool:
    """Delete ``victim`` from ``events`` by identity (#2125).

    ``list.remove`` is equality-based and ``SlashingEvent`` is a dataclass, so a
    field-equal sibling earlier in the list would be removed instead while the
    index dropped the victim's entries.
    """
    for i in range(len(events) - 1, -1, -1):
        if events[i] is victim:
            del events[i]
            return True
    return False


def _equivocation_gate_on() -> bool:
    """``equivocation_verify_before_record`` (#2130; False = legacy, record unverified)."""
    from ..config import settings

    return bool(getattr(settings, "equivocation_verify_before_record", False))


def _pair_shape_ok(event: SlashingEvent, payload: dict) -> bool:
    """Structural half of the #2130 gate: differing hashes, one height, one round."""
    hash_a, hash_b = (event.hash_a or "").lower(), (event.hash_b or "").lower()
    if not hash_a or not hash_b or hash_a == hash_b:
        return False
    if payload.get("kind") != "attestation_equivocation":
        return True  # vote kinds: the verifier checks height/round/hash shape itself
    atts = [a for a in payload.get("attestations", [])[:2] if isinstance(a, dict)]
    if len(atts) != 2:
        return False
    if any(a.get("height", event.block_height) != event.block_height for a in atts):
        return False
    rounds = [a.get("request_round") for a in atts]
    if rounds[0] != rounds[1]:
        # #1940 F1: UC-excused pairs are ROUND_BOUND_CROSS_ROUND — differing
        # strict-int rounds are a valid evidence shape. The excuse itself is
        # verified at apply via uc_ctx (kind "uc" is unregistered without
        # one, so pair_stands_as_evidence still counts the pair here); the
        # record gate only checks signature material, so cross-round claims
        # must not be refused outright or the UC path is unreachable.
        if not all(isinstance(r, int) and not isinstance(r, bool) for r in rounds):
            return False
    return {str(a.get("hash", "")).lower() for a in atts} == {hash_a, hash_b}


def equivocation_evidence_verifies(event: SlashingEvent, chain_id: str | None = None) -> bool:
    """Whether an equivocation claim carries evidence that verifies against its accused (#2130).

    Reuses the on-chain verifiers (state.deactivation_evidence) so the record gate
    and the apply-time check cannot disagree. Unsigned claims never verify.
    ``chain_id`` is forwarded to the PBFT vote-evidence verifier (#2134): without
    it chain-bound vote signatures (#2102) fail the record gate.
    """
    from aitbc.crypto.signature_recovery import canonical_address

    from ..state.deactivation_evidence import _verify_equivocation_claim

    payload = event_signature_evidence(event)
    if payload is None or not _pair_shape_ok(event, payload):
        return False
    from ..config import settings

    try:
        # #2135 R3: cross-view evidence only counts on chain once the cross-view
        # evidence height is armed; the closest local mirror is the engine's own
        # ``pbft_cross_view_commit_lock_height``. Unset -> None -> the verifier
        # fails closed (it used to be hard-coded 0, i.e. always armed).
        cross_view_height = getattr(settings, "pbft_cross_view_commit_lock_height", None)
        ok, _reason = _verify_equivocation_claim(
            payload,
            event,
            canonical_address(event.validator_address),
            None,
            None,
            cross_view_height,
            event.block_height,
            chain_id=chain_id,
        )
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):  # malformed evidence refuses, never raises
        return False
    return ok


class _HistoryIndex:
    """O(1) dedup + per-height counts over ``SlashingManager.slashing_events`` (#2118)."""

    def __init__(self, events: list[SlashingEvent]) -> None:
        self.by_key: dict[str, SlashingEvent] = {}
        self.by_height: dict[tuple[str, str, int], list[SlashingEvent]] = {}
        self._keys: dict[int, str] = {}  # id(event) -> dedup key
        self._sig = (id(events), len(events), id(events[-1]) if events else 0)
        for event in events:
            key = _equivocation_dedup_key(event)
            self.by_key.setdefault(key, event)
            self._keys[id(event)] = key
            self.by_height.setdefault(_height_key(event), []).append(event)

    def count_at(self, event: SlashingEvent) -> int:
        return len(self.by_height.get(_height_key(event), ()))

    def add(self, key: str, event: SlashingEvent) -> None:
        self.by_key[key] = event
        self._keys[id(event)] = key
        self.by_height.setdefault(_height_key(event), []).append(event)

    def remove(self, event: SlashingEvent) -> None:
        key = self._keys.pop(id(event), None)
        if key is not None and self.by_key.get(key) is event:
            del self.by_key[key]
        bucket = self.by_height.get(_height_key(event), [])
        for i in range(len(bucket) - 1, -1, -1):
            if bucket[i] is event:
                del bucket[i]
                break

    def has_signed_or_levied_at(self, event: SlashingEvent) -> bool:
        """A signed or already-levied record stands in ``event``'s bucket (#2130)."""
        return any(event_signature_evidence(c) is not None or c.is_applied for c in self.by_height.get(_height_key(event), ()))

    def newest_unsigned_at(self, event: SlashingEvent) -> SlashingEvent | None:
        """The most recently recorded evictable event in ``event``'s bucket.

        Evictable = advisory (no signature evidence) AND never levied: an applied
        event is the record of a penalty already deducted (#2127).
        """
        for candidate in reversed(self.by_height.get(_height_key(event), ())):
            if event_signature_evidence(candidate) is None and not candidate.is_applied:
                return candidate
        return None


class SlashingManager:
    """Manages validator slashing conditions and penalties"""

    def __init__(self, chain_id: str | None = None) -> None:
        self._chain_id = chain_id
        self.slashing_events: list[SlashingEvent] = []
        self.pruned_summary: dict[str, dict] = {}  # #2131: validator -> {count, digest}
        self.slash_rates = {
            SlashingCondition.DOUBLE_SIGN: 0.5,  # 50% slash
            SlashingCondition.UNAVAILABLE: 0.1,  # 10% slash
            SlashingCondition.INVALID_BLOCK: 0.3,  # 30% slash
            SlashingCondition.SLOW_RESPONSE: 0.05,  # 5% slash
        }
        self.slash_thresholds = {
            SlashingCondition.DOUBLE_SIGN: 1,  # Immediate slash
            SlashingCondition.UNAVAILABLE: 3,  # After 3 offenses
            SlashingCondition.INVALID_BLOCK: 1,  # Immediate slash
            SlashingCondition.SLOW_RESPONSE: 5,  # After 5 offenses
        }

    def bound_for_persist(self) -> None:
        """Apply the #2131 per-validator bound to the in-memory history (no-op when 0)."""
        limit = _persist_max_per_validator()
        if limit <= 0:
            return
        kept, self.pruned_summary = bound_history_per_validator(self.slashing_events, limit, self.pruned_summary)
        if len(kept) != len(self.slashing_events):
            self.slashing_events[:] = kept
            metrics_registry.increment("slashing_events_persist_pruned_total")

    def _history_index(self) -> _HistoryIndex:
        """The dedup index, rebuilt when the list was replaced or edited outside ``apply_slashing``."""
        events = self.slashing_events
        sig = (id(events), len(events), id(events[-1]) if events else 0)
        index = getattr(self, "_index", None)
        if index is None or index._sig != sig:
            index = _HistoryIndex(events)
            self._index = index
        return index

    def _admit_at_cap(self, index: _HistoryIndex, event: SlashingEvent) -> bool:
        """Make room for ``event`` under the per-height cap (#2118/#2124).

        True when there is room (or the cap is off). At the cap a signature-bearing
        event displaces the newest evictable record in its bucket (identity-based
        removal, #2125); an unsigned event, or a bucket holding only signed/levied
        records, is refused. Shared by the levying and the advisory path so the
        two cannot disagree about signed priority.
        """
        cap = _max_events_per_height()
        if cap <= 0 or index.count_at(event) < cap:
            return True
        victim = index.newest_unsigned_at(event) if event_signature_evidence(event) is not None else None
        if victim is None:
            metrics_registry.increment("slashing_events_cap_refused_total")
            return False
        _remove_by_identity(self.slashing_events, victim)
        index.remove(victim)
        metrics_registry.increment("slashing_events_cap_evicted_total")
        return True

    def _upgrade_evidence(self, existing: SlashingEvent, event: SlashingEvent) -> None:
        """#1263 in-place evidence upgrade of an evidence-less record.

        #2130 follow-up: when the verify gate is armed the new evidence must verify
        BEFORE it is grafted — otherwise forged evidence attached to a record that
        was created while disarmed would pass, and block a later genuine upgrade.
        """
        if event_signature_evidence(event) is None or event_signature_evidence(existing) is not None:
            return
        if (
            _equivocation_gate_on()
            and event_is_equivocation_claim(event)
            and not equivocation_evidence_verifies(event, self._chain_id)
        ):
            metrics_registry.increment("slashing_equivocation_gate_refused_total")
            return
        existing.evidence = event.evidence

    def _gate_refuses(self, index: _HistoryIndex, event: SlashingEvent, stake: Decimal | None) -> bool:
        """#2130: True when the armed gate refuses to record/levy this equivocation claim.

        Refuses a zero-stake accused (nothing to slash, nothing to prove), a height
        where a signed or levied record already stands, and evidence that does not
        verify against the accused. Non-equivocation events and a disarmed gate pass.
        """
        if not _equivocation_gate_on() or not event_is_equivocation_claim(event):
            return False
        refused = (
            (stake is not None and stake <= 0)
            or index.has_signed_or_levied_at(event)
            or not equivocation_evidence_verifies(event, self._chain_id)
        )
        if refused:
            metrics_registry.increment("slashing_equivocation_gate_refused_total")
        return refused

    def detect_double_sign(self, validator: str, block_hash1: str, block_hash2: str, height: int) -> SlashingEvent | None:
        """Detect double signing (validator signed two different blocks at same height)"""
        if block_hash1 == block_hash2:
            return None

        hash_a, hash_b = _sorted_hash_pair(block_hash1, block_hash2)
        return SlashingEvent(
            validator_address=validator,
            condition=SlashingCondition.DOUBLE_SIGN,
            evidence=f"Double sign detected: {hash_a} vs {hash_b} at height {height}",
            block_height=height,
            timestamp=time.time(),
            slash_rate=self.slash_rates[SlashingCondition.DOUBLE_SIGN],
            hash_a=hash_a,
            hash_b=hash_b,
        )

    def detect_unavailability(self, validator: str, missed_blocks: int, height: int) -> SlashingEvent | None:
        """Detect validator unavailability (missing consensus participation)"""
        if missed_blocks < self.slash_thresholds[SlashingCondition.UNAVAILABLE]:
            return None

        return SlashingEvent(
            validator_address=validator,
            condition=SlashingCondition.UNAVAILABLE,
            evidence=f"Missed {missed_blocks} consecutive blocks",
            block_height=height,
            timestamp=time.time(),
            slash_rate=self.slash_rates[SlashingCondition.UNAVAILABLE],
        )

    def detect_invalid_block(self, validator: str, block_hash: str, reason: str, height: int) -> SlashingEvent | None:
        """Detect invalid block proposal"""
        return SlashingEvent(
            validator_address=validator,
            condition=SlashingCondition.INVALID_BLOCK,
            evidence=f"Invalid block {block_hash}: {reason}",
            block_height=height,
            timestamp=time.time(),
            slash_rate=self.slash_rates[SlashingCondition.INVALID_BLOCK],
        )

    def detect_slow_response(
        self, validator: str, response_time: float, threshold: float, height: int
    ) -> SlashingEvent | None:
        """Detect slow consensus participation"""
        if response_time <= threshold:
            return None

        return SlashingEvent(
            validator_address=validator,
            condition=SlashingCondition.SLOW_RESPONSE,
            evidence=f"Slow response: {response_time}s (threshold: {threshold}s)",
            block_height=height,
            timestamp=time.time(),
            slash_rate=self.slash_rates[SlashingCondition.SLOW_RESPONSE],
        )

    def apply_slashing(self, validator: Validator, event: SlashingEvent) -> bool:
        """Levy the penalty on the validator, and record what it cost.

        The pre-slash stake and the deducted amount are written onto the event. Without
        them the penalty is unreconstructable the moment the stake changes again, which is
        what left `calculate_total_slashed` with nothing to sum but rates.
        """
        # #1206: an equivalent event already on record means this offense was
        # already observed — re-slashing would double-charge the validator and
        # double-count the evidence. Return False without mutating stake; but
        # #1263 still upgrades the recorded evidence in place when this
        # observation carries signatures the old record lacked.
        new_key = _equivocation_dedup_key(event)
        index = self._history_index()
        existing = index.by_key.get(new_key)
        if existing is not None:
            self._upgrade_evidence(existing, event)
            return False
        if self._gate_refuses(index, event, validator.stake):  # #2130
            return False
        # #2118: bound the per-(validator, condition, height) record count. One
        # recorded offence at a height already carries the deactivation
        # evidence; a flood of distinct forged hash pairs at the same height
        # grew the persisted blob to 67 MB on hub (30,245 events at one
        # height). #2124: at the cap a signature-bearing event displaces an
        # unsigned advisory record instead of being refused, so a forged flood
        # cannot suppress a later signed slash. 0 = unbounded.
        if not self._admit_at_cap(index, event):
            return False

        stake_before = validator.stake
        slashed_amount = stake_before * Decimal(str(event.slash_rate))
        validator.stake = stake_before - slashed_amount

        event.stake_before = stake_before
        event.slashed_amount = slashed_amount

        # Demote validator role if stake is too low
        if validator.stake < MIN_ACTIVE_STAKE:
            validator.role = ValidatorRole.STANDBY

        # Record slashing event
        self.slashing_events.append(event)
        index.add(new_key, event)
        index._sig = (id(self.slashing_events), len(self.slashing_events), id(event))

        return True

    def get_validator_slash_count(self, validator_address: str, condition: SlashingCondition) -> int:
        """Count levied penalties toward the byzantine deactivation threshold (#5314).

        Advisory-only DOUBLE_SIGN notes (``slashed_amount is None`` — attestation
        evidence, restart artifacts, evidence-only captures per #5000) stay in
        ``slashing_events`` for bundles and tooling but must not advance the
        three-strike seat-loss counter; only applied events do.
        """
        return len(
            [
                event
                for event in self.slashing_events
                if (event.validator_address == validator_address and event.condition == condition and event.is_applied)
            ]
        )

    def should_slash(self, validator: str, condition: SlashingCondition) -> bool:
        """Check if validator should be slashed for condition"""
        current_count = self.get_validator_slash_count(validator, condition)
        threshold = self.slash_thresholds.get(condition, 1)
        return current_count >= threshold

    def get_slashing_history(self, validator_address: str | None = None) -> list[SlashingEvent]:
        """Get slashing history for validator or all validators"""
        if validator_address:
            return [event for event in self.slashing_events if event.validator_address == validator_address]
        return self.slashing_events.copy()

    def events_for(
        self,
        validator_address: str,
        *,
        max_block_height: int | None = None,
        min_block_height: int | None = None,
    ) -> list[SlashingEvent]:
        """This validator's events, optionally bounded by sealed height (#1263).

        Same matching and height rule as ``evidence_bundle`` — the draft path
        needs the events themselves (not just the hash) to assemble the v2
        ``evidence`` payload. ``min_block_height`` (#1959) excludes events the
        armed ``validator_deactivation_evidence_ttl_blocks`` gate would expire.
        """
        from aitbc.crypto.signature_recovery import canonical_address

        target = canonical_address(validator_address)
        return [
            e
            for e in self.slashing_events
            if (canonical_address(e.validator_address) == target or e.validator_address == validator_address)
            and (max_block_height is None or e.block_height <= max_block_height)
            and (min_block_height is None or e.block_height >= min_block_height)
        ]

    def calculate_total_slashed(self, validator_address: str) -> Decimal:
        """Total stake actually deducted from this validator.

        Sums `slashed_amount`, which only applied events carry -- a detected-but-never-levied
        event contributes nothing, because nothing was taken. Previously this summed
        `slash_amount`, which held the *rate*, so three double-signs reported 1.5 regardless
        of how much stake had really been lost.
        """
        events = self.get_slashing_history(validator_address)
        return sum((e.slashed_amount for e in events if e.slashed_amount is not None), Decimal("0"))

    def _dedup_or_upgrade(self, event: SlashingEvent, accused_stake: Decimal | None = None) -> SlashingEvent:
        """Return the on-record equivalent of ``event``, upgrading it in place.

        #1263: when the new observation carries signature material and the
        recorded one doesn't (e.g. the first signature predated capture, or a
        restart lost the in-memory index), the existing event's evidence is
        replaced — same offense, strictly better evidence — rather than
        appending a duplicate or keeping the unverifiable record forever.
        """
        new_key = _equivocation_dedup_key(event)
        index = self._history_index()
        existing = index.by_key.get(new_key)
        if existing is not None:
            self._upgrade_evidence(existing, event)
            return existing
        if self._gate_refuses(index, event, accused_stake):  # #2130
            return event  # not recorded; callers only use it as a handle
        # #2118 (respin): the advisory path filled hub's blob (30,417 events with
        # stake_before None never passed apply_slashing), so the same per-height cap
        # applies here, through the same admission rule as apply_slashing.
        if not self._admit_at_cap(index, event):
            return event  # not recorded; callers only use it as a handle
        self.slashing_events.append(event)
        index.add(new_key, event)
        index._sig = (id(self.slashing_events), len(self.slashing_events), id(event))
        return event

    def record_attestation_equivocation(
        self,
        validator_address: str,
        height: int,
        round_number: int | None,
        block_hash_a: str,
        block_hash_b: str,
        proposer: str = "",
        attestations: list[dict] | None = None,
        justification: str | None = None,
        unlock_justification: dict | None = None,
        accused_stake: Decimal | None = None,
    ) -> SlashingEvent:
        """Record attestation-layer equivocation evidence (#1198 / #1242 / #1263).

        Advisory only: appends a DOUBLE_SIGN event so the evidence bundle and
        divergence tooling see it. Deactivation is never applied here — under
        ``CONSENSUS_CHAIN_SLASHING_ENABLED`` the on-chain
        ``VALIDATOR_DEACTIVATE`` marker is the only thing that removes a
        validator from the active set, and it requires the slash authority's
        signature. ``round_number`` is ``None`` for legacy (height-only) locks.

        #1206: the hash pair is stored in canonical sorted order and the event
        carries structured ``round_number``/``hash_a``/``hash_b`` fields, so
        the same observed equivocation produces byte-identical evidence on
        every node. #1263: ``attestations`` carries the two signed attestation
        records (sorted by hash) that on-chain verification recovers — without
        them the event stays advisory-only and can never satisfy the
        ``validator_deactivation_evidence_required`` gate.

        #1281: ``justification`` is the distinct evidence class the #1274
        ruling requires — ``"unavailability_cert"`` when the rival vote was
        released under a verified UnavailabilityCertificate,
        ``"unjustified"`` when the armed barrier let a vote through without
        one (defensive; the gates should make this unreachable). Absent
        entirely when the barrier is off, keeping pre-#1281 evidence
        byte-identical.
        """
        hash_a, hash_b = _sorted_hash_pair(block_hash_a, block_hash_b)
        evidence = {
            "kind": "attestation_equivocation",
            "height": height,
            "round": round_number,
            "block_hash_a": hash_a,
            "block_hash_b": hash_b,
            "proposer": proposer,
        }
        if justification is not None:
            evidence["justification"] = justification
        if unlock_justification is not None:
            # #1940 F1: the consumer-shaped UC proof ({"kind": "uc", "cert": ...})
            # equivocation_policy.justified_unlock verifies at apply time.
            evidence["unlock_justification"] = unlock_justification
        if attestations:
            evidence["attestations"] = sorted(attestations, key=lambda a: str(a.get("hash", "")).lower())
        event = SlashingEvent(
            validator_address=validator_address,
            condition=SlashingCondition.DOUBLE_SIGN,
            evidence=json.dumps(evidence, sort_keys=True),
            block_height=height,
            timestamp=time.time(),
            slash_rate=self.slash_rates[SlashingCondition.DOUBLE_SIGN],
            round_number=round_number,
            hash_a=hash_a,
            hash_b=hash_b,
        )
        return self._dedup_or_upgrade(event, accused_stake)

    def vote_equivocation_event(
        self,
        validator_address: str,
        vote_round: int,
        phase: str,
        message_a: dict,
        message_b: dict,
    ) -> SlashingEvent:
        """Build a PBFT prepare/commit vote-equivocation event (#1263).

        ``message_a``/``message_b`` are the signed-field subsets of the two
        conflicting PBFT messages (``message_type``, ``sender``,
        ``view_number``, ``sequence_number``, ``digest``, ``block_hash``,
        ``signature``), stored canonically sorted by ``block_hash``. Like
        ``detect_double_sign`` this only *builds* the event — the caller
        levies it via ``apply_slashing``. #5313: ``block_height`` carries the
        chain height (``sequence_number``), ``round_number`` carries the
        vote-store round, and the evidence ``view`` field keeps the legacy
        round slot name for byte-stable JSON aside from the new height fields.
        """
        hash_a, hash_b = _sorted_hash_pair(str(message_a.get("block_hash", "")), str(message_b.get("block_hash", "")))
        ordered = sorted((message_a, message_b), key=lambda m: str(m.get("block_hash", "")).lower())
        sequence = message_a.get("sequence_number")
        if not isinstance(sequence, int) or isinstance(sequence, bool):
            raise ValueError("vote_equivocation_event requires a strict-int sequence_number on the messages")
        evidence = {
            "kind": "vote_equivocation",
            "view": vote_round,
            "sequence": sequence,
            "phase": phase,
            "messages": ordered,
        }
        return SlashingEvent(
            validator_address=validator_address,
            condition=SlashingCondition.DOUBLE_SIGN,
            evidence=json.dumps(evidence, sort_keys=True),
            block_height=sequence,
            timestamp=time.time(),
            slash_rate=self.slash_rates[SlashingCondition.DOUBLE_SIGN],
            round_number=vote_round,
            hash_a=hash_a,
            hash_b=hash_b,
        )

    def cross_view_vote_equivocation_event(
        self,
        validator_address: str,
        sequence: int,
        phase: str,
        message_a: dict,
        message_b: dict,
        unlock_justification: dict | None = None,
    ) -> SlashingEvent:
        """Build a cross-view PBFT COMMIT equivocation event (#1940 F3-A).

        ``message_a``/``message_b`` are the signed-field subsets of the two
        conflicting COMMIT messages (same shape as ``vote_equivocation_event``)
        recorded at the same ``sequence_number`` but different
        ``view_number``s with different ``block_hash`` values. Unlike
        ``vote_equivocation_event`` the event is height-scoped:
        ``block_height`` carries the chain height (``sequence``) — NOT the
        view — so TTL/finality/draft height filters stay correct, and
        ``round_number`` stays None. The evidence payload records
        ``kind``, ``sequence``, ``phase``, the sorted ``views`` pair and the
        two message subsets ordered deterministically by
        ``(view_number, block_hash.lower(), signature)``. Like the other
        builders this only *builds* the event — the caller levies it via
        ``apply_slashing``.
        """
        hash_a, hash_b = _sorted_hash_pair(str(message_a.get("block_hash", "")), str(message_b.get("block_hash", "")))
        ordered = sorted((message_a, message_b), key=_cross_view_message_order)
        view_numbers = sorted(
            {
                v
                for v in (message_a.get("view_number"), message_b.get("view_number"))
                if isinstance(v, int) and not isinstance(v, bool)
            }
        )
        evidence = {
            "kind": PBFT_CROSS_VIEW_VOTE_EQUIVOCATION,
            "sequence": sequence,
            "phase": phase,
            "views": view_numbers,
            "messages": ordered,
        }
        if unlock_justification is not None:
            # #2005 r3: the ``{"kind": "view_change", "new_view": ...}`` proof
            # ``equivocation_policy.view_change_justified`` verifies at apply time.
            evidence["unlock_justification"] = unlock_justification
        return SlashingEvent(
            validator_address=validator_address,
            condition=SlashingCondition.DOUBLE_SIGN,
            evidence=json.dumps(evidence, sort_keys=True),
            block_height=sequence,
            timestamp=time.time(),
            slash_rate=self.slash_rates[SlashingCondition.DOUBLE_SIGN],
            hash_a=hash_a,
            hash_b=hash_b,
        )

    def evidence_bundle(
        self, validator_address: str, *, max_block_height: int | None = None, min_block_height: int | None = None
    ) -> dict:
        """Canonical evidence bundle for ``validator_address`` (#1198 / #1206).

        The ``evidence_hash`` a ``VALIDATOR_DEACTIVATE`` payload commits to is
        the sha256 of this bundle's canonical JSON. #1206 made it reproducible
        across nodes: wall-clock ``timestamp`` and the locally-mutated
        ``stake_before``/``slashed_amount`` are excluded, structured equivocation
        fields are included, and ``max_block_height`` bounds the bundle to
        events sealed at or below that height (the draft path's finality
        filter).
        """
        from aitbc.crypto.signature_recovery import canonical_address

        target = canonical_address(validator_address)
        events = []
        for e in self.slashing_events:
            if canonical_address(e.validator_address) != target and e.validator_address != validator_address:
                continue
            if max_block_height is not None and e.block_height > max_block_height:
                continue
            if min_block_height is not None and e.block_height < min_block_height:
                continue
            events.append(
                {
                    "condition": e.condition.value,
                    "evidence": e.evidence,
                    "block_height": e.block_height,
                    "round_number": e.round_number,
                    "hash_a": e.hash_a,
                    "hash_b": e.hash_b,
                }
            )
        events.sort(
            key=lambda e: (e["block_height"], e["condition"], e["evidence"], e["round_number"] or -1, e["hash_a"], e["hash_b"])
        )
        # #1263: canonicalize the wrapper address too — env spellings of the
        # same validator differ across nodes, and the hash must not.
        return {"validator_address": canonical_address(validator_address), "events": events}

    def evidence_hash(
        self,
        validator_address: str,
        *,
        max_block_height: int | None = None,
        min_block_height: int | None = None,
    ) -> str:
        """sha256 over the canonical evidence bundle — the payload value."""
        canonical = json.dumps(
            self.evidence_bundle(validator_address, max_block_height=max_block_height, min_block_height=min_block_height),
            sort_keys=True,
            separators=(",", ":"),
        )
        return "0x" + hashlib.sha256(canonical.encode()).hexdigest()

    def calculate_total_slashed_by_condition(self, validator_address: str) -> dict[SlashingCondition, Decimal]:
        """The same total, broken down by what earned it."""
        totals: dict[SlashingCondition, Decimal] = {}
        for event in self.get_slashing_history(validator_address):
            if event.slashed_amount is None:
                continue
            totals[event.condition] = totals.get(event.condition, Decimal("0")) + event.slashed_amount
        return totals


# Global slashing manager
slashing_manager = SlashingManager()
