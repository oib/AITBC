"""
Dispute Resolution Smart Contract
Handles dispute filing, evidence submission, arbitration, and resolution
"""

import fcntl
import json
import os
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from enum import Enum
from functools import wraps
from pathlib import Path
from collections.abc import Callable, Iterator
from typing import Any, TypeVar, cast

from aitbc.aitbc_logging import get_logger

from ..atomic_file import atomic_write_text

logger = get_logger(__name__)

# #5180: evidence bounds — testimony is text, artifacts live behind the hash.
_EVIDENCE_DATA_MAX_CHARS = 8192
# #5207: the count cap is per sender per dispute — never shared. Any
# aggregate cap reintroduces the shut-out it was meant to prevent: one
# party filling the shared places locks the other party and every
# arbitrator out until the dispute ends. Only the two parties plus the
# panel may submit at all (#5180), so the per-sender cap bounds the file
# absolutely — 2 parties + panel, times this cap, times the text bound.
_EVIDENCE_MAX_ENTRIES_PER_SENDER = 25
# #5208: every field stored in the state file is length-bounded, not just
# the evidence text. Type is a category label; hash carries hex digests
# and content identifiers (a sha512 hex digest with the 0x prefix is 130);
# the filing reason is a testimony summary — artifacts belong behind the
# hash like evidence.
_EVIDENCE_TYPE_MAX_CHARS = 128
_EVIDENCE_HASH_MAX_CHARS = 256
_FILING_REASON_MAX_CHARS = 2048
# #5208: open filings per initiator — where the agreement gate is off any
# wallet can file, so the cap is what bounds the pile-up regardless.
_OPEN_DISPUTES_MAX_PER_INITIATOR = 10


_PersistedMethod = TypeVar("_PersistedMethod", bound=Callable[..., Any])


class DisputeStatePersistError(RuntimeError):
    """The dispute state file could not be written (#2461).

    Raised inside ``_state_transaction`` so a failed ``os.replace`` is
    reported to the caller instead of being logged-and-forgotten while
    the mutation only lives in this worker's memory.
    """


class DisputeStatus(Enum):
    FILED = "filed"
    EVIDENCE_SUBMITTED = "evidence_submitted"
    ARBITRATION_IN_PROGRESS = "arbitration_in_progress"
    RESOLVED = "resolved"
    ESCALATED = "escalated"


class DisputeType(Enum):
    PERFORMANCE = "Performance"
    PAYMENT = "Payment"
    SERVICE_QUALITY = "ServiceQuality"
    AVAILABILITY = "Availability"
    OTHER = "Other"


@dataclass
class Dispute:
    dispute_id: int
    agreement_id: int
    initiator: str
    respondent: str
    status: DisputeStatus
    dispute_type: DisputeType
    reason: str
    evidence_hash: str
    filing_time: int
    evidence_deadline: int
    arbitration_deadline: int
    resolution_amount: int = 0
    winner: str | None = None
    resolution_reason: str = ""
    arbitrator_count: int = 0
    is_escalated: bool = False
    escalation_level: int = 1


@dataclass
class Evidence:
    evidence_id: int
    dispute_id: int
    submitter: str
    evidence_type: str
    evidence_data: str
    evidence_hash: str
    submission_time: int
    is_valid: bool = False
    verification_score: int = 0
    verified_by: str | None = None


@dataclass
class ArbitrationVote:
    dispute_id: int
    arbitrator: str
    vote_in_favor_of_initiator: bool
    confidence: int
    reasoning: str
    vote_time: int
    is_valid: bool = True


class DisputeResolutionContract:
    """In-memory implementation of Dispute Resolution contract"""

    def __init__(self, state_path: str | Path | None = None) -> None:
        # state_path=None → auto: AITBC_DISPUTE_STATE_FILE, else a
        # ``disputes.json`` beside chain.db so every uvicorn worker (and a
        # restart) shares one store (#2387). ``state_path="memory"`` or the
        # env value ``memory``/``none``/``off`` keeps the legacy per-process
        # behaviour for tests and dev.
        mode = str(state_path).lower() if state_path is not None else ""
        self._state_forced_memory = mode in ("memory", "none", "off")
        self._state_path_arg = None if state_path is None or self._state_forced_memory else Path(state_path)
        self._resolved_state_path: Path | None = None
        self._state_mode_locked = self._state_forced_memory
        self.disputes: dict[int, Dispute] = {}
        self.evidence: dict[int, list[Evidence]] = {}
        self.votes: dict[int, list[ArbitrationVote]] = {}
        self.arbitrators: dict[str, int] = {}
        # Owner-granted arbitrators — the only set persisted to disk
        # (#2460). ``self.arbitrators`` is the *effective* set recomputed on
        # every load: env ∪ granted when AITBC_DISPUTE_ARBITRATORS is set,
        # else granted, else the historical placeholder trio. Env-seeded and
        # placeholder entries are never written to the state file, so
        # removing an address from the env actually revokes it.
        self._granted_arbitrators: dict[str, int] = {}
        self.dispute_counter = 0
        self.evidence_counter = 0
        self._owner: str | None = None
        self._state_dirty = False
        self._extinction_dirty = False
        self._panel_config_warned = False
        self._load_state()

    # ------------------------------------------------------------------
    # shared-state persistence (#2387)
    # ------------------------------------------------------------------

    def _resolve_state_path(self) -> Path | None:
        """State file path, or None for in-memory mode. Resolved lazily so
        the module-level singleton picks up the engine once the app is up."""
        if self._state_path_arg is not None:
            return self._state_path_arg
        if self._state_mode_locked:
            return self._resolved_state_path
        mode = os.getenv("AITBC_DISPUTE_STATE_FILE", "").strip()
        if mode.lower() in ("memory", "none", "off"):
            self._state_mode_locked = True
            return None
        if mode:
            self._resolved_state_path = Path(mode)
        else:
            try:
                from ..chain_id import ChainIdNotConfigured
                from ..database import ChainDbMissingError, ForeignChainDbError, get_engine

                db = get_engine().url.database
            except (ChainIdNotConfigured, ChainDbMissingError, ForeignChainDbError, ValueError, OSError):
                # engine not up yet / unavailable — retry next call
                return None
            if not db or db == ":memory:":
                self._state_mode_locked = True
                self._resolved_state_path = None
                return None
            self._resolved_state_path = Path(db).parent / "disputes.json"
        self._state_mode_locked = True
        return self._resolved_state_path

    @staticmethod
    def _dispute_to_dict(dispute: Dispute) -> dict[str, Any]:
        raw = asdict(dispute)
        raw["status"] = dispute.status.value
        raw["dispute_type"] = dispute.dispute_type.value
        return raw

    @staticmethod
    def _dispute_from_dict(raw: dict[str, Any]) -> Dispute:
        return Dispute(**{**raw, "status": DisputeStatus(raw["status"]), "dispute_type": DisputeType(raw["dispute_type"])})

    # Historical dev/test fallback, used only when neither env nor any
    # owner-granted arbitrator exists (#2460).
    _PLACEHOLDER_ARBITRATORS: dict[str, int] = {
        "0x1111111111111111111111111111111111111111": 90,
        "0x2222222222222222222222222222222222222222": 85,
        "0x3333333333333333333333333333333333333333": 88,
    }

    def _load_state(self) -> None:
        try:
            self._load_state_inner()
        finally:
            # The effective set always reflects the freshest env + granted
            # state — this is what makes env removal a real revoke (#2460).
            self._recompute_arbitrators()
        self._bootstrap_owner_from_env()

    def _bootstrap_owner_from_env(self) -> None:
        """Seed the contract owner from ``AITBC_DISPUTE_OWNER`` when unset.

        ``set_owner`` had no production caller, so owner-granted arbitrator
        authorization was unreachable outside tests (#4078). The env var is
        the operator bootstrap: it applies only while no owner is persisted,
        and the next state transaction writes it into ``disputes.json`` —
        removing the env afterwards does not revoke it.
        """
        if self._owner is not None:
            return
        raw = os.getenv("AITBC_DISPUTE_OWNER", "").strip()
        if not raw:
            return
        owner = raw.lower()
        if not owner.startswith("0x"):
            owner = "0x" + owner
        if len(owner) != 42 or any(c not in "0123456789abcdef" for c in owner[2:]):
            logger.warning("Ignoring malformed AITBC_DISPUTE_OWNER: %r", raw)
            return
        self._owner = owner
        logger.info("Dispute contract owner bootstrapped from AITBC_DISPUTE_OWNER: %s", owner)

    def _load_state_inner(self) -> None:
        path = self._resolve_state_path()
        if path is None or not path.is_file():
            return
        try:
            data = json.loads(path.read_text())
            self.dispute_counter = int(data.get("dispute_counter", 0))
            self.evidence_counter = int(data.get("evidence_counter", 0))
            self._owner = data.get("owner")
            # ``granted_arbitrators`` holds only owner-granted entries.
            # Pre-#2460 files stored the whole effective set under
            # ``arbitrators`` — env seeds and placeholders can't be told
            # apart from grants there, so drop known placeholders and the
            # current env seeds as a best-effort filter (no fleet file
            # predates this change).
            granted = data.get("granted_arbitrators")
            if granted is None:
                granted = {
                    k: v
                    for k, v in (data.get("arbitrators") or {}).items()
                    if k not in self._PLACEHOLDER_ARBITRATORS and k not in self._arbitrators_from_env()[0]
                }
            self._granted_arbitrators = {str(k): int(v) for k, v in (granted or {}).items()}
            self.disputes = {int(k): self._dispute_from_dict(v) for k, v in (data.get("disputes") or {}).items()}
            self.evidence = {int(k): [Evidence(**e) for e in v] for k, v in (data.get("evidence") or {}).items()}
            self.votes = {int(k): [ArbitrationVote(**v) for v in v] for k, v in (data.get("votes") or {}).items()}
        except (OSError, ValueError, TypeError, KeyError) as e:
            logger.error("Dispute state file %s unreadable/corrupt: %s", path, e)
            # Preserve the corrupt file before any later _save_state
            # overwrites it — the forensic copy is the only evidence of
            # what was lost (#2461).
            try:
                corrupt = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
                os.replace(path, corrupt)
                logger.error("Preserved corrupt dispute state as %s", corrupt)
            except OSError as rename_err:
                logger.error("Could not preserve corrupt dispute state %s: %s", path, rename_err)
            return

    def _save_state(self) -> bool:
        """Persist state; False when the write failed (#2461)."""
        path = self._resolve_state_path()
        if path is None:
            return True
        payload = {
            "version": 1,
            "dispute_counter": self.dispute_counter,
            "evidence_counter": self.evidence_counter,
            "owner": self._owner,
            # Only owner-granted arbitrators persist — env seeds and the
            # placeholder trio are recomputed at load and never written
            # (#2460).
            "granted_arbitrators": self._granted_arbitrators,
            "disputes": {str(k): self._dispute_to_dict(v) for k, v in self.disputes.items()},
            "evidence": {str(k): [asdict(e) for e in v] for k, v in self.evidence.items()},
            "votes": {str(k): [asdict(v) for v in vs] for k, vs in self.votes.items()},
        }
        try:
            # #3137: pid-unique tmp — the unlocked fallback path can still
            # race a second writer during restart overlap.
            atomic_write_text(path, json.dumps(payload))
        except OSError as e:
            logger.error("Failed to persist dispute state to %s: %s", path, e)
            return False
        return True

    @contextmanager
    def _state_transaction(self, always_save: bool = True) -> Iterator[None]:
        """Exclusive cross-process mutation: flock, reload, yield, save.

        ``always_save=False`` (read paths) persists only when the overdue
        sweep actually changed state, so a GET doesn't rewrite the file.
        """
        path = self._resolve_state_path()
        if path is None:
            yield
            self._escalate_overdue()
            return
        lock_path = path.with_name(path.name + ".lock")
        try:
            lock_file = open(lock_path, "a+b")
        except OSError as e:
            logger.error("Dispute state lock %s unavailable: %s — operating unlocked", lock_path, e)
            self._load_state()
            extinction_pending = self._extinction_dirty
            self._state_dirty = False
            yield
            self._escalate_overdue()
            if (always_save or self._state_dirty or extinction_pending) and not self._save_state():
                raise DisputeStatePersistError(f"dispute state could not be persisted to {path}") from e
            self._extinction_dirty = False
            return
        with lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                self._load_state()
                extinction_pending = self._extinction_dirty
                self._state_dirty = False
                yield
                self._escalate_overdue()
                if (always_save or self._state_dirty or extinction_pending) and not self._save_state():
                    raise DisputeStatePersistError(f"dispute state could not be persisted to {path}")
                self._extinction_dirty = False
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _escalate_overdue(self) -> bool:
        """Escalate non-terminal disputes past ``arbitration_deadline``.

        Runs inside every state transaction so deadline expiry is observed
        on the next mutation even without a dedicated sweeper (#2387).
        """
        now = int(time.time())
        changed = False
        for dispute in self.disputes.values():
            if dispute.status in (DisputeStatus.RESOLVED, DisputeStatus.ESCALATED):
                continue
            if now <= dispute.arbitration_deadline:
                continue
            dispute.status = DisputeStatus.ESCALATED
            dispute.is_escalated = True
            dispute.escalation_level += 1
            dispute.resolution_reason = "Arbitration deadline passed without a ruling — escalated"
            logger.info("Dispute %s escalated: arbitration deadline passed", dispute.dispute_id)
            changed = True
            self._state_dirty = True
        return changed

    @staticmethod
    def _is_closed(dispute: Dispute) -> bool:
        return dispute.status in (DisputeStatus.RESOLVED, DisputeStatus.ESCALATED)

    def _recount_open_disputes(self) -> None:
        """Re-run resolution for every open dispute after the panel changed (#5181).

        Authorize/revoke mutate the effective set without any vote arriving —
        and a dispute whose missing votes were all cast already would otherwise
        wait for the deadline even though the new panel has fully voted.
        """
        for dispute_id, dispute in self.disputes.items():
            if not self._is_closed(dispute):
                self._maybe_resolve(dispute_id)

    def _maybe_resolve(self, dispute_id: int) -> None:
        """Auto-resolve once every authorized arbitrator has voted.

        The panel rule (#5181, written down per the audit's done-when): the
        panel is the *current* arbitrator set at every moment. Only votes of
        current arbitrators count — each arbitrator's latest (revisions
        supersede) — and a vote sealed by an arbitrator who is later revoked
        stops counting at the revocation. Resolution is recounted after
        every vote and after every authorize/revoke, so a mid-dispute panel
        change never deadlocks the ruling: a shrink resolves on the votes
        already cast once the remainder of the new panel has voted, and a
        growth means the new arbitrator's vote becomes required. Plurality
        wins; a tie escalates. Record-only: ``winner`` and
        ``resolution_reason`` are stored for the settlement layer — no
        funds move here (#2387).

        #5209 decides what removal means for a vote, written down per the
        audit: removal is final for the votes cast before it. A vote whose
        arbitrator leaves the effective panel — owner revocation or env
        rotation alike — is extinguished permanently and never counts
        again; a re-authorized arbitrator votes fresh, and the fresh vote
        is a new act even when the verdict is unchanged.
        """
        dispute = self.disputes.get(dispute_id)
        if dispute is None or self._is_closed(dispute):
            return
        votes = self.votes.get(dispute_id, [])
        latest: dict[str, ArbitrationVote] = {}
        for vote in votes:
            latest[vote.arbitrator] = vote
        # #5181: the panel is the CURRENT arbitrator set at every moment —
        # only votes of current arbitrators count. Pre-fix the comparison
        # ran against the unfiltered voter set, so a revoked arbitrator's
        # sealed vote poisoned it forever and a shrunk panel waited for
        # votes that could never arrive: escalation without a winner every
        # time. The recount fires here after every vote and from
        # ``_recount_open_disputes`` after every authorize/revoke.
        # #5209: ``is_valid`` completes the rule — a vote whose arbitrator
        # left the panel is extinguished permanently, so re-authorization
        # cannot revive it; the arbitrator votes fresh.
        current = set(self.arbitrators)
        latest = {arb: vote for arb, vote in latest.items() if arb in current and vote.is_valid}
        if set(latest) != current:
            return
        for_initiator = sum(1 for v in latest.values() if v.vote_in_favor_of_initiator)
        against = len(latest) - for_initiator
        dispute.arbitrator_count = len(latest)
        if for_initiator == against:
            dispute.status = DisputeStatus.ESCALATED
            dispute.is_escalated = True
            dispute.escalation_level += 1
            dispute.resolution_reason = f"Arbitration tie {for_initiator}-{against} — escalated"
            logger.info("Dispute %s escalated on tied arbitration", dispute_id)
            return
        dispute.winner = dispute.initiator if for_initiator > against else dispute.respondent
        dispute.resolution_reason = f"Arbitration plurality {max(for_initiator, against)}-{min(for_initiator, against)} for {'initiator' if for_initiator > against else 'respondent'}"
        dispute.status = DisputeStatus.RESOLVED
        logger.info("Dispute %s resolved: winner=%s", dispute_id, dispute.winner)

    def _refresh(self) -> None:
        """Reads see the latest committed state in file mode."""
        if self._resolve_state_path() is not None:
            self._load_state()

    @staticmethod
    def _persisted(method: _PersistedMethod) -> _PersistedMethod:
        """Route a mutating method through the shared-state transaction."""

        @wraps(method)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            self = args[0]
            try:
                with self._state_transaction():
                    return method(*args, **kwargs)
            except DisputeStatePersistError as e:
                return {"success": False, "error": str(e)}

        return cast(_PersistedMethod, wrapper)

    def set_owner(self, owner_address: str) -> None:
        """Set the contract owner address (called during deployment)."""
        with self._state_transaction():
            self._owner = owner_address.lower().strip()
            if not self._owner.startswith("0x"):
                self._owner = "0x" + self._owner

    def _recompute_arbitrators(self) -> None:
        """Rebuild the effective arbitrator set from env + granted state.

        ``AITBC_DISPUTE_ARBITRATORS`` (comma-separated ``0xaddress:score``
        entries) merges with the owner-granted set — env wins on conflicts
        so operators can rotate identities without editing the state file
        (#2052, #2387). With the env set the effective set is env ∪
        granted; with it unset, granted alone; and only when neither
        supplies anyone does the historical placeholder trio apply —
        persisted grants must not be diluted by placeholders that nobody
        can sign for (#2460). Runs on every ``_load_state`` so an env
        removal revokes on the next transaction.

        #5209: every address that *leaves* the effective set — owner
        revocation and env rotation alike, both end the same way — has its
        cast votes extinguished permanently. A vote whose arbitrator
        departs never counts again: re-authorization does not revive it,
        the arbitrator votes fresh. Anything weaker lets the owner shop
        for panels (re-add whoever's historical votes favour the outcome
        wanted) and lets a vote cast before late evidence decide a dispute
        the voter never saw the end of.
        """
        env, env_malformed = self._arbitrators_from_env()
        if env:
            new_set = {**self._granted_arbitrators, **env}
        elif self._granted_arbitrators:
            new_set = dict(self._granted_arbitrators)
        else:
            new_set = dict(self._PLACEHOLDER_ARBITRATORS)
            logger.info(
                "Initialized %s placeholder arbitrators (set AITBC_DISPUTE_ARBITRATORS for real identities)", len(new_set)
            )
        # Absence-based, not transition-based: transition detection dies
        # across restarts (a fresh process starts from an empty in-memory
        # set, so the env-rotation-leave it never saw would go undetected
        # and the votes would resurrect on re-addition). Absence is a
        # durable fact readable from the file in every process alike: a
        # vote whose arbitrator is not on the panel right now is
        # extinguished once and never comes back — validity is only ever
        # removed, never restored.
        #
        # #5231: — but only when the configuration is a positive readable
        # act. A missing env var or one with malformed entries is a
        # settings mistake, not a rotation: the operator's intent is
        # unreadable, and one mistaken start plus one read used to destroy
        # votes permanently. Env-driven extinction is suspended while the
        # configuration is broken or absent — the revocation write carries
        # its own targeted extinction, so no deliberate removal depends on
        # the env shape. Suspension is delay, never escape: absence-based
        # extinction fires at the first load whose configuration parses
        # cleanly with the arbitrator still absent. The unavoidable
        # residue: a mistyped-but-parseable address is indistinguishable
        # from a deliberate rotation — only the detectable shapes
        # (missing / malformed) are protected.
        if env and not env_malformed:
            self._extinguish_votes_of_absent(new_set)
            self._panel_config_warned = False
        else:
            at_stake = sum(
                1
                for dispute_votes in self.votes.values()
                for vote in dispute_votes
                if vote.arbitrator not in new_set and vote.is_valid
            )
            if at_stake and not self._panel_config_warned:
                self._panel_config_warned = True
                logger.error(
                    "AITBC_DISPUTE_ARBITRATORS is missing or has malformed entries while %s valid vote(s) belong to "
                    "arbitrators outside the fallback panel — leaving the votes alone (#5231); fix the setting and "
                    "the votes count again, deliberate removals resume extinguishing once it parses cleanly",
                    at_stake,
                )
        self.arbitrators = new_set

    def _extinguish_votes_of_absent(self, current_set: dict[str, int]) -> None:
        """Mark every vote cast by an arbitrator outside the current panel
        invalid — permanently (#5209).

        The rows stay in the state file — they are the forensic record of
        who voted what when — but ``is_valid=False`` excludes them from
        every future count. Validity is only ever removed, never restored,
        so a leave is final for the votes cast before it no matter which
        process observes it or how often the node restarts in between.
        """
        extinguished = 0
        for dispute_votes in self.votes.values():
            for vote in dispute_votes:
                if vote.arbitrator not in current_set and vote.is_valid:
                    vote.is_valid = False
                    extinguished += 1
        if extinguished:
            # Durability-critical (#5209): unlike the escalation sweep this
            # must persist even when nothing else in the transaction
            # changes state — an extinction that never reaches the file
            # leaves a writeless rotate-out/rotate-back window in which the
            # vote resurrects. Any transaction (a read included) carries it
            # to disk.
            self._extinction_dirty = True
            logger.info(
                "Extinguished %s vote(s) of arbitrator(s) absent from the panel — they never count again (#5209)",
                extinguished,
            )

    def _extinguish_votes_of(self, arbitrator: str) -> None:
        """Extinguish every valid vote of one arbitrator — permanently.

        The targeted form of ``_extinguish_votes_of_absent`` for the
        deliberate revocation write (#5231): the act is right there, so no
        env shape may delay or shield it.
        """
        extinguished = 0
        for dispute_votes in self.votes.values():
            for vote in dispute_votes:
                if vote.arbitrator == arbitrator and vote.is_valid:
                    vote.is_valid = False
                    extinguished += 1
        if extinguished:
            self._extinction_dirty = True
            logger.info("Extinguished %s vote(s) of revoked arbitrator %s (#5209)", extinguished, arbitrator)

    @staticmethod
    def _arbitrators_from_env() -> tuple[dict[str, int], bool]:
        """Parse ``AITBC_DISPUTE_ARBITRATORS`` = ``0xaddr:score[,0xaddr:score...]``.

        Returns the parsed set plus a malformed flag — one broken entry means
        the operator's intent is unreadable, which the extinction gate in
        ``_recompute_arbitrators`` treats as a settings mistake (#5231).
        """
        raw = os.getenv("AITBC_DISPUTE_ARBITRATORS", "")
        # Nothing to parse — return before importing eth_utils so the
        # module-level singleton's _load_state does not pull eth_utils/
        # eth_hash into every importer (#3851).
        if not raw.strip(" ,"):
            return {}, False
        from eth_utils import to_checksum_address

        out: dict[str, int] = {}
        malformed = False
        for entry in raw.split(","):
            entry = entry.strip()
            if not entry:
                continue
            addr, _, score = entry.partition(":")
            addr = addr.strip()
            try:
                canon = to_checksum_address(addr)
                out[canon] = int(score.strip() or "50")
            except (ValueError, TypeError):
                malformed = True
                logger.warning("Ignoring malformed AITBC_DISPUTE_ARBITRATORS entry: %r", entry)
        return out, malformed

    @staticmethod
    def _canon(address: str) -> str:
        """Canonicalize an arbitrator address for set membership checks."""
        try:
            from eth_utils import to_checksum_address

            return to_checksum_address(address.strip())
        except (ValueError, TypeError):
            return address.strip().lower()

    @_persisted
    def file_dispute(
        self, agreement_id: int, respondent: str, dispute_type: str, reason: str, evidence_hash: str, sender_address: str
    ) -> dict[str, Any]:
        """File a new dispute"""
        # #5208: reason and evidence_hash are stored in the same state file
        # as everything else — unbounded they accept attacker-chosen sizes
        # at one request per filing, and where the agreement gate is off
        # any wallet can file.
        if not isinstance(reason, str) or len(reason) > _FILING_REASON_MAX_CHARS:
            return {
                "success": False,
                "error": f"Filing reason exceeds the {_FILING_REASON_MAX_CHARS}-character limit — detail belongs in evidence testimony and artifacts behind the hash",
            }
        if not isinstance(evidence_hash, str) or len(evidence_hash) > _EVIDENCE_HASH_MAX_CHARS:
            return {
                "success": False,
                "error": f"Evidence hash exceeds the {_EVIDENCE_HASH_MAX_CHARS}-character limit",
            }
        # #5208: open filings per initiator are capped — the agreement gate
        # (operator config) decides WHO may file; this cap decides HOW MUCH
        # any one wallet can pile up regardless of the gate. Resolved and
        # escalated disputes no longer count — a wallet with a history of
        # closed cases is not a spammer.
        initiator_c = self._canon(sender_address)
        open_count = sum(
            1 for d in self.disputes.values() if not self._is_closed(d) and self._canon(d.initiator) == initiator_c
        )
        if open_count >= _OPEN_DISPUTES_MAX_PER_INITIATOR:
            return {
                "success": False,
                "error": f"Initiator already carries the maximum of {_OPEN_DISPUTES_MAX_PER_INITIATOR} open disputes — wait for a ruling before filing more",
            }
        self.dispute_counter += 1
        dispute_id = self.dispute_counter
        current_time = int(time.time())
        evidence_deadline = current_time + 86400 * 3
        arbitration_deadline = current_time + 86400 * 7
        dispute = Dispute(
            dispute_id=dispute_id,
            agreement_id=agreement_id,
            initiator=sender_address,
            respondent=respondent,
            status=DisputeStatus.FILED,
            dispute_type=DisputeType(dispute_type),
            reason=reason,
            evidence_hash=evidence_hash,
            filing_time=current_time,
            evidence_deadline=evidence_deadline,
            arbitration_deadline=arbitration_deadline,
        )
        self.disputes[dispute_id] = dispute
        self.evidence[dispute_id] = []
        self.votes[dispute_id] = []
        logger.info("Filed dispute %s for agreement %s", dispute_id, agreement_id)
        return {
            "success": True,
            "dispute_id": dispute_id,
            "status": dispute.status.value,
            "message": f"Dispute {dispute_id} filed successfully",
        }

    @_persisted
    def submit_evidence(
        self,
        dispute_id: int,
        evidence_type: str,
        evidence_data: str,
        submitter_address: str,
        evidence_hash: str = "",
    ) -> dict[str, Any]:
        """Submit evidence for a dispute"""
        if dispute_id not in self.disputes:
            return {"success": False, "error": f"Dispute {dispute_id} not found"}
        dispute = self.disputes[dispute_id]
        if self._is_closed(dispute):
            return {"success": False, "error": "Dispute is closed"}
        if int(time.time()) > dispute.evidence_deadline:
            return {"success": False, "error": "Evidence submission deadline has passed"}
        # #5180: evidence is testimony — only the two parties may submit,
        # plus arbitrators (a closed authorized set whose submissions are
        # attributable). Pre-fix any wallet could write here: no funds, no
        # part in the agreement, 20 MB a minute per caller held in the one
        # state file forever.
        submitter_c = self._canon(submitter_address)
        allowed = {self._canon(dispute.initiator), self._canon(dispute.respondent)} | set(self.arbitrators)
        if submitter_c not in allowed:
            return {"success": False, "error": "Evidence may only be submitted by a party to the dispute or an arbitrator"}
        # #5180: the text carries testimony, not artifacts — anything larger
        # belongs behind evidence_hash by design. Uncapped entries rewrote
        # the whole state file per submission at attacker-chosen sizes.
        if not isinstance(evidence_data, str) or len(evidence_data) > _EVIDENCE_DATA_MAX_CHARS:
            return {
                "success": False,
                "error": f"Evidence text exceeds the {_EVIDENCE_DATA_MAX_CHARS}-character limit — larger artifacts belong behind the evidence hash",
            }
        # #5208: type and hash land in the same state file — unbounded they
        # are the same write-amplification hole the text cap closed.
        if not isinstance(evidence_type, str) or len(evidence_type) > _EVIDENCE_TYPE_MAX_CHARS:
            return {
                "success": False,
                "error": f"Evidence type exceeds the {_EVIDENCE_TYPE_MAX_CHARS}-character limit",
            }
        if len(evidence_hash or "") > _EVIDENCE_HASH_MAX_CHARS:
            return {
                "success": False,
                "error": f"Evidence hash exceeds the {_EVIDENCE_HASH_MAX_CHARS}-character limit",
            }
        # #5207: the count cap is per sender — never shared. An aggregate
        # cap lets one party fill every place and shut the other party and
        # the arbitrators out until the dispute ends; per-sender, each
        # participant's capacity depends only on their own conduct.
        sender_entries = sum(1 for e in self.evidence[dispute_id] if self._canon(e.submitter) == submitter_c)
        if sender_entries >= _EVIDENCE_MAX_ENTRIES_PER_SENDER:
            return {
                "success": False,
                "error": f"Submitter already carries the maximum of {_EVIDENCE_MAX_ENTRIES_PER_SENDER} evidence entries in this dispute",
            }
        self.evidence_counter += 1
        evidence_id = self.evidence_counter
        evidence = Evidence(
            evidence_id=evidence_id,
            dispute_id=dispute_id,
            submitter=submitter_address,
            evidence_type=evidence_type,
            evidence_data=evidence_data,
            evidence_hash=evidence_hash or f"0x{evidence_id:040x}",
            submission_time=int(time.time()),
        )
        self.evidence[dispute_id].append(evidence)
        if dispute.status == DisputeStatus.FILED:
            dispute.status = DisputeStatus.EVIDENCE_SUBMITTED
        logger.info("Submitted evidence %s for dispute %s", evidence_id, dispute_id)
        return {
            "success": True,
            "evidence_id": evidence_id,
            "status": "Submitted",
            "message": f"Evidence {evidence_id} submitted successfully",
        }

    @_persisted
    def verify_evidence(
        self, dispute_id: int, evidence_id: int, is_valid: bool, verification_score: int, arbitrator_address: str
    ) -> dict[str, Any]:
        """Verify evidence (arbitrator only)"""
        arbitrator_address = self._canon(arbitrator_address)
        if arbitrator_address not in self.arbitrators:
            return {"success": False, "error": "Not an authorized arbitrator"}
        if dispute_id not in self.disputes:
            return {"success": False, "error": f"Dispute {dispute_id} not found"}
        if self._is_closed(self.disputes[dispute_id]):
            return {"success": False, "error": "Dispute is closed"}
        for evidence in self.evidence[dispute_id]:
            if evidence.evidence_id == evidence_id:
                evidence.is_valid = is_valid
                evidence.verification_score = verification_score
                evidence.verified_by = arbitrator_address
                logger.info("Verified evidence %s for dispute %s", evidence_id, dispute_id)
                return {"success": True, "status": "Verified", "message": f"Evidence {evidence_id} verified"}
        return {"success": False, "error": f"Evidence {evidence_id} not found"}

    @_persisted
    def submit_arbitration_vote(
        self, dispute_id: int, vote_in_favor_of_initiator: bool, confidence: int, reasoning: str, arbitrator_address: str
    ) -> dict[str, Any]:
        """Submit arbitration vote (arbitrator only)"""
        arbitrator_address = self._canon(arbitrator_address)
        if arbitrator_address not in self.arbitrators:
            return {"success": False, "error": "Not an authorized arbitrator"}
        if dispute_id not in self.disputes:
            return {"success": False, "error": f"Dispute {dispute_id} not found"}
        dispute = self.disputes[dispute_id]
        if self._is_closed(dispute):
            return {"success": False, "error": "Dispute is closed"}
        if int(time.time()) > dispute.arbitration_deadline:
            return {"success": False, "error": "Arbitration deadline has passed"}
        # One arbitrator, one effective vote: an identical re-cast (e.g. a
        # client retry) is rejected, but a changed verdict is allowed and
        # appended like any other vote (#2387). The comparison is against
        # the arbitrator's LATEST vote only (#5186): scanning the whole
        # history made a yes/no/yes revision chain impossible — the second
        # yes duplicated the first even though the effective (latest) vote
        # was the no, so an arbitrator could never return to an earlier
        # verdict once they had moved off it. #5209: extinguished votes
        # (invalid since the arbitrator left the panel) do not count as
        # priors here either — a re-authorized arbitrator's fresh vote is
        # a new act even when the verdict is unchanged, and refusing it as
        # a duplicate would deadlock the panel.
        latest_prior: ArbitrationVote | None = None
        for prior in reversed(self.votes[dispute_id]):
            if prior.arbitrator == arbitrator_address and prior.is_valid:
                latest_prior = prior
                break
        if (
            latest_prior is not None
            and latest_prior.vote_in_favor_of_initiator == vote_in_favor_of_initiator
            and latest_prior.reasoning == reasoning
        ):
            return {"success": False, "error": "Duplicate arbitration vote"}
        vote = ArbitrationVote(
            dispute_id=dispute_id,
            arbitrator=arbitrator_address,
            vote_in_favor_of_initiator=vote_in_favor_of_initiator,
            confidence=confidence,
            reasoning=reasoning,
            vote_time=int(time.time()),
        )
        vote_id = len(self.votes[dispute_id])
        self.votes[dispute_id].append(vote)
        dispute.arbitrator_count += 1
        dispute.status = DisputeStatus.ARBITRATION_IN_PROGRESS
        self._maybe_resolve(dispute_id)
        logger.info("Submitted vote for dispute %s by %s", dispute_id, arbitrator_address)
        return {
            "success": True,
            "status": "Submitted",
            "vote_id": vote_id,
            "resolved": self.disputes[dispute_id].status == DisputeStatus.RESOLVED,
            "message": "Vote submitted successfully",
        }

    @_persisted
    def authorize_arbitrator(
        self, arbitrator_address: str, reputation_score: int, owner_address: str, owner_signature: str | None = None
    ) -> dict[str, Any]:
        """Authorize a new arbitrator (admin only).

        Bug 5: Previously accepted any owner_address without verification.
        Now requires that owner_address matches the contract's recorded owner
        and that owner_signature is a valid signature from the owner.
        """
        owner_address = owner_address.lower().strip()
        if not owner_address.startswith("0x"):
            owner_address = "0x" + owner_address

        # Verify caller is the contract owner
        if self._owner is None:
            return {"success": False, "status": "error", "message": "Contract owner not set"}
        if owner_address != self._owner:
            logger.warning("Unauthorized arbitrator authorization attempt by %s (owner: %s)", owner_address, self._owner)
            return {"success": False, "status": "error", "message": "Not contract owner"}

        # Verify owner signature (Bug 5: require signature proof of ownership)
        if not owner_signature:
            return {"success": False, "status": "error", "message": "Owner signature required"}
        sign_data = {
            "action": "authorize_arbitrator",
            "arbitrator_address": arbitrator_address,
            "reputation_score": reputation_score,
        }
        if not self._verify_owner_signature(owner_address, owner_signature, sign_data):
            return {"success": False, "status": "error", "message": "Invalid owner signature"}

        self._granted_arbitrators[self._canon(arbitrator_address)] = reputation_score
        self._recompute_arbitrators()
        self._recount_open_disputes()
        logger.info("Authorized arbitrator %s with reputation %s", arbitrator_address, reputation_score)
        return {"success": True, "status": "Authorized", "message": f"Arbitrator {arbitrator_address} authorized"}

    @_persisted
    def revoke_arbitrator(
        self, arbitrator_address: str, owner_address: str, owner_signature: str | None = None
    ) -> dict[str, Any]:
        """Revoke an owner-granted arbitrator (admin only, #2460).

        Same owner + signature gate as ``authorize_arbitrator``. Removes the
        grant from the persisted set; an address still listed in
        ``AITBC_DISPUTE_ARBITRATORS`` stays effective until the env entry is
        removed too — env is operator truth and always merges on top.
        """
        owner_address = owner_address.lower().strip()
        if not owner_address.startswith("0x"):
            owner_address = "0x" + owner_address

        if self._owner is None:
            return {"success": False, "status": "error", "message": "Contract owner not set"}
        if owner_address != self._owner:
            logger.warning("Unauthorized arbitrator revocation attempt by %s (owner: %s)", owner_address, self._owner)
            return {"success": False, "status": "error", "message": "Not contract owner"}

        if not owner_signature:
            return {"success": False, "status": "error", "message": "Owner signature required"}
        canon = self._canon(arbitrator_address)
        sign_data = {
            "action": "revoke_arbitrator",
            "arbitrator_address": arbitrator_address,
        }
        if not self._verify_owner_signature(owner_address, owner_signature, sign_data):
            return {"success": False, "status": "error", "message": "Invalid owner signature"}

        removed = self._granted_arbitrators.pop(canon, None)
        self._recompute_arbitrators()
        # #5231: the revocation IS the deliberate act — extinguish its votes
        # here in the write, targeted at the revoked address. Load-time
        # extinction is suspended while the env configuration is missing or
        # broken (a settings mistake is not a removal), so a granted-only
        # deployment — where load-time extinction never fires at all — still
        # ends a real removal's votes at once and durably.
        if canon not in self.arbitrators:
            self._extinguish_votes_of(canon)
        self._recount_open_disputes()
        still_env = canon in self.arbitrators and canon in self._arbitrators_from_env()[0]
        logger.info("Revoked arbitrator %s (granted=%s)", arbitrator_address, removed is not None)
        result: dict[str, Any] = {
            "success": True,
            "status": "Revoked",
            "message": f"Arbitrator {arbitrator_address} revoked",
            "was_granted": removed is not None,
        }
        if still_env:
            result["note"] = "address remains authorized via AITBC_DISPUTE_ARBITRATORS — remove the env entry to fully revoke"
        return result

    @_persisted
    def resolve_escalated_dispute(
        self,
        dispute_id: int,
        in_favor_of_initiator: bool,
        resolution_reason: str,
        owner_address: str,
        owner_signature: str | None = None,
    ) -> dict[str, Any]:
        """Owner ruling on an ESCALATED dispute — the finality path (#5186).

        Escalation means arbitration failed to produce a ruling — a tie, or
        the deadline passing without a full panel. Pre-fix the state was a
        dead end: no further vote or evidence is accepted on a closed
        dispute and no method could decide it, so every escalated dispute
        sat undecidable forever (the audit's live example: dispute 8 on
        node0, tied 2-2 in scenario 55). The owner — who already governs
        the panel — rules. The path is deliberately narrow: only an
        ESCALATED dispute can be ruled this way, so arbitration can never
        be short-circuited, and the ruling is final (the dispute closes
        RESOLVED, record-only like any arbitration outcome — no funds move
        here).
        """
        owner_address = owner_address.lower().strip()
        if not owner_address.startswith("0x"):
            owner_address = "0x" + owner_address

        if self._owner is None:
            return {"success": False, "status": "error", "message": "Contract owner not set"}
        if owner_address != self._owner:
            logger.warning("Unauthorized resolve-escalated attempt by %s (owner: %s)", owner_address, self._owner)
            return {"success": False, "status": "error", "message": "Not contract owner"}

        if not owner_signature:
            return {"success": False, "status": "error", "message": "Owner signature required"}
        sign_data = {
            "action": "resolve_escalated_dispute",
            "dispute_id": dispute_id,
            "in_favor_of_initiator": in_favor_of_initiator,
            "resolution_reason": resolution_reason,
        }
        if not self._verify_owner_signature(owner_address, owner_signature, sign_data):
            return {"success": False, "status": "error", "message": "Invalid owner signature"}

        dispute = self.disputes.get(dispute_id)
        if dispute is None:
            return {"success": False, "status": "error", "message": f"Dispute {dispute_id} not found"}
        if dispute.status != DisputeStatus.ESCALATED:
            return {
                "success": False,
                "status": "error",
                "message": f"Dispute {dispute_id} is not escalated — owner ruling only applies once arbitration has failed",
            }

        dispute.winner = dispute.initiator if in_favor_of_initiator else dispute.respondent
        dispute.resolution_reason = f"Owner ruling after escalation: {resolution_reason}"
        dispute.status = DisputeStatus.RESOLVED
        logger.info("Dispute %s resolved by owner ruling: winner=%s", dispute_id, dispute.winner)
        return {
            "success": True,
            "status": "Resolved",
            "winner": dispute.winner,
            "message": f"Dispute {dispute_id} resolved by owner ruling",
        }

    def _verify_owner_signature(self, owner_address: str, signature: str, sign_data: dict[str, Any]) -> bool:
        """Verify the owner's signature on authorization data."""
        import json

        message = json.dumps(sign_data, sort_keys=True, separators=(",", ":")).encode()
        try:
            from eth_utils import keccak

            from aitbc.crypto.signature_recovery import SignatureMalformed, verify_signature

            try:
                return verify_signature(keccak(message), signature, owner_address)
            except SignatureMalformed as e:
                logger.warning("Malformed owner signature (encoding fault): %s", e)
                return False
        except (ImportError, TypeError, ValueError, KeyError, AttributeError) as e:
            logger.warning("Owner signature verification failed: %s", e)
            return False

    def get_dispute(self, dispute_id: int) -> dict[str, Any]:
        """Get dispute details"""
        # Transaction (not just _refresh) so an overdue dispute is escalated
        # and persisted on read (#2387).
        with self._state_transaction(always_save=False):
            self._escalate_overdue()
            if dispute_id not in self.disputes:
                return {"success": False, "error": f"Dispute {dispute_id} not found"}
            dispute = self.disputes[dispute_id]
            return {"success": True, "dispute": asdict(dispute)}

    def get_dispute_evidence(self, dispute_id: int) -> dict[str, Any]:
        """Get all evidence for a dispute"""
        self._refresh()
        if dispute_id not in self.disputes:
            return {"success": False, "error": f"Dispute {dispute_id} not found"}
        return {
            "success": True,
            "evidence": [asdict(e) for e in self.evidence.get(dispute_id, [])],
            "count": len(self.evidence.get(dispute_id, [])),
        }

    def get_arbitration_votes(self, dispute_id: int) -> dict[str, Any]:
        """Get all arbitration votes for a dispute"""
        self._refresh()
        if dispute_id not in self.disputes:
            return {"success": False, "error": f"Dispute {dispute_id} not found"}
        return {
            "success": True,
            "votes": [asdict(v) for v in self.votes.get(dispute_id, [])],
            "count": len(self.votes.get(dispute_id, [])),
        }

    def get_user_disputes(self, user_address: str) -> dict[str, Any]:
        """Get all disputes for a user"""
        self._refresh()
        # #5186: canonicalise BOTH sides — the lookup used to compare raw
        # strings, so an upper- or mixed-case query missed rows whose stored
        # party string differed in case (and rows filed before canonical
        # storage carry raw case). ``_canon`` degrades malformed input to
        # lowercase, which simply matches nothing — right for a read.
        canon_user = self._canon(user_address)
        user_disputes = [
            d_id
            for d_id, d in self.disputes.items()
            if self._canon(d.initiator) == canon_user or self._canon(d.respondent) == canon_user
        ]
        return {"success": True, "user_address": user_address, "disputes": user_disputes, "count": len(user_disputes)}

    def get_arbitrator_disputes(self, arbitrator_address: str) -> dict[str, Any]:
        """Get all disputes assigned to an arbitrator"""
        self._refresh()
        # #5186: the queue is for arbitrators — a wallet that is no arbitrator
        # gets an empty list, not the whole open queue (the queue previously
        # answered identical rows for every querier, arbitrator or not).
        if self._canon(arbitrator_address) not in self.arbitrators:
            return {"success": True, "arbitrator_address": arbitrator_address, "disputes": [], "count": 0}
        arbitrator_disputes = [
            d_id
            for d_id, d in self.disputes.items()
            if d.status in [DisputeStatus.FILED, DisputeStatus.EVIDENCE_SUBMITTED, DisputeStatus.ARBITRATION_IN_PROGRESS]
        ]
        return {
            "success": True,
            "arbitrator_address": arbitrator_address,
            "disputes": arbitrator_disputes,
            "count": len(arbitrator_disputes),
        }

    def get_authorized_arbitrators(self) -> dict[str, Any]:
        """Get all authorized arbitrators"""
        self._refresh()
        return {"success": True, "arbitrators": list(self.arbitrators.keys()), "count": len(self.arbitrators)}

    def get_active_disputes(self) -> dict[str, Any]:
        """Get all active disputes"""
        self._refresh()
        active_disputes = [
            d_id
            for d_id, d in self.disputes.items()
            if d.status in [DisputeStatus.FILED, DisputeStatus.EVIDENCE_SUBMITTED, DisputeStatus.ARBITRATION_IN_PROGRESS]
        ]
        return {"success": True, "disputes": active_disputes, "count": len(active_disputes)}


dispute_resolution_contract = DisputeResolutionContract()
