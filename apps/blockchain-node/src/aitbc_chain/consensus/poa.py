from __future__ import annotations
import asyncio
import time
import traceback as traceback
import json
import re
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .multi_validator_poa import MultiValidatorPoA

from . import abandon, unavail
from .block_hash import compute_block_hash as compute_block_hash
from .pbft import PBFTConsensus
from .remote_attestation import RemoteAttestationService, attestation_lock_window_seconds as attestation_lock_window_seconds
from .quorum_commit_checkpoint import QuorumCommitCheckpoint
from .vote_fetch import contention_hold, kick_pull, locate_voted_block
from .vote_journal import (
    get_vote_journal,
    valve_open,
    vote_journal_enabled,
)

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from aitbc.constants import DATA_DIR
from aitbc.async_tasks import create_task_with_logging as create_task_with_logging
from aitbc.network import SharedHttpClient as SharedHttpClient
from aitbc.parallel import DependencyGraph, ParallelExecutor as ParallelExecutor

from ..config import ProposerConfig, settings
from ..gossip import gossip_broker
from ..lease_tracker import lease_tracker as lease_tracker
from ..logger import get_logger
from ..metrics import (
    block_height as block_height,
    metrics_registry,
)
from ..models import Account, Block, CrossChainTransfer as CrossChainTransfer
from ..models import Transaction
from ..base_models import _to_ait_address
from aitbc.crypto.signature_recovery import canonical_address
from ..state.pure_state_transition import (
    SEQUENTIAL_ONLY_TX_TYPES,
    _determine_tx_type,
    _escrow_address,
    apply_delta_to_map as apply_delta_to_map,
    apply_deltas_to_db as apply_deltas_to_db,
    compute_state_delta as compute_state_delta,
    extract_read_write_sets,
)

# re-exported for sibling mixins
from ..state.state_root_utils import compute_state_root_full as _compute_state_root  # noqa: F401
from ..cross_chain.bridge_leaf import lock_leaf_value as lock_leaf_value, unknown_lock_leaf as unknown_lock_leaf
from ..state.block_deltas import BlockDeltaJournal
from ..state import side_root_shadow as side_root_shadow
from ..state.bridge_credit import (
    BRIDGE_AUTHORITY_TX_TYPES,
)
from ..state.state_transition import (
    _bridge_release_authority,
    _ensure_account as _ensure_account,
    get_block_version as get_block_version,
    get_block_version_for_height,
    get_state_transition as get_state_transition,
    use_account_nonce_override,
)

logger = get_logger(__name__)

# Transaction types whose side effects (pools, stakes, GPU tables, etc.) are not
# modeled by the pure/parallel delta map. They must be applied through the
# full StateTransition.apply_transaction sequential path to keep state roots
# and side-effect tables consistent across proposer and follower nodes.
# Transaction types whose side effects the pure/parallel delta map cannot
# model — the canonical list lives in
# pure_state_transition.SEQUENTIAL_ONLY_TX_TYPES (the pure path returns
# requires_sequential=True for exactly these types). A block containing any
# of them stays on the sequential path.
_SEQUENTIAL_ONLY_TX_TYPES = SEQUENTIAL_ONLY_TX_TYPES

_METRIC_KEY_SANITIZE = re.compile("[^a-zA-Z0-9_]")

# #1741: minimum monotonic interval between wall-clock-skew error logs —
# the proposer loop calls the detector every iteration, so the journal must
# not get one CRITICAL per tick while the skew persists.
_CLOCK_SKEW_WARN_INTERVAL_SECONDS = 60.0


def _escrow_addresses_from_txs(tx_datas: list[dict[str, Any]]) -> set[str]:
    """Return the per-escrow addresses for any ESCROW_RELEASE/REFUND txs."""
    escrow_addrs: set[str] = set()
    for tx_data in tx_datas:
        tx_type = _determine_tx_type(tx_data)
        if tx_type in ("ESCROW_RELEASE", "ESCROW_REFUND"):
            payload = tx_data.get("payload", {}) or {}
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except (RecursionError, TypeError, ValueError):  # malformed payload JSON decodes to the empty/default branch
                    payload = {}
            job_id = payload.get("job_id", "")
            if job_id:
                escrow_addrs.add(_escrow_address(job_id))
    return escrow_addrs


# v0.7.3: Governance transaction payload validation
_GOV_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "GOVERNANCE_PROPOSE": ("proposal_id", "title", "proposer"),
    "GOVERNANCE_VOTE": ("proposal_id", "voter", "vote_type"),
    "GOVERNANCE_EXECUTE": ("proposal_id", "executor"),
}


def _validate_governance_payload(tx_type: str, payload: dict[str, Any] | str) -> list[str]:
    """Validate a governance transaction payload. Returns list of error messages (empty if valid).

    Checks that the payload contains all required fields for the given governance tx type.
    Uses ``aitbc.governance.onchain.validate_governance_payload`` when available (Agent A's
    shared SDK), falling back to inline validation for resilience.

    The fallback exists only for SDK *availability* failures (import error, unknown
    tx type). An exception raised by the SDK validator itself on this payload is a
    rejection, never a reason to downgrade to the weaker inline checks (#3101).
    """
    # Payloads may arrive as a JSON string — same decode idiom as
    # ``_escrow_addresses_from_txs``; a non-object payload is malformed.
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (RecursionError, TypeError, ValueError):  # malformed payload JSON decodes to the empty/default branch
            payload = {}
    if not isinstance(payload, dict):
        return [f"governance payload must be a JSON object, got {type(payload).__name__}"]

    errors = _sdk_governance_errors(tx_type, payload)

    if errors is None:
        if _GOV_REQUIRED_FIELDS.get(tx_type) is None:
            return [f"Unknown governance tx type: {tx_type}"]
        errors = _inline_governance_errors(tx_type, payload)

    # A parameter_change must carry its value key explicitly — ``value: null``
    # records a deliberate clear (""), but a missing ``value`` key would be
    # stored as the literal string "None" and reach resolvers as a nonsense
    # address. Runs for both the SDK and inline paths.
    if tx_type == "GOVERNANCE_EXECUTE":
        execution_payload = payload.get("execution_payload")
        if (
            isinstance(execution_payload, dict)
            and execution_payload.get("action", "parameter_change") == "parameter_change"
            and "value" not in execution_payload
        ):
            errors.append("parameter_change missing 'value' key")

    return errors


def _sdk_governance_errors(tx_type: str, payload: dict[str, Any]) -> list[str] | None:
    """Run the shared SDK governance validator (Agent A's A3).

    Returns ``None`` when the SDK cannot be used — import failure or a tx
    type that is not a ``GovernanceTxType`` — so the caller falls back to
    inline validation. An exception raised by the SDK validator *itself* on
    this payload is a rejection (a one-element error list), never a reason
    to downgrade to the weaker inline checks (#3101).
    """
    try:
        from aitbc.governance.onchain import validate_governance_payload as sdk_validate
        from aitbc.governance.types import GovernanceTxType
    # SDK optional; inline validation is the fallback
    except Exception:  # noqa: BLE001,S110
        return None  # SDK not importable — use inline validation
    try:
        gov_type = GovernanceTxType(tx_type)
    except ValueError:
        return None  # not a governance tx type — the inline path reports it
    try:
        return list(sdk_validate(gov_type, payload))
    # a crash inside the SDK validator
    except Exception as exc:  # noqa: BLE001
        # on this payload is a rejection, NOT a reason to fall back to the
        # weaker inline checks (#3101).
        return [f"governance payload rejected by SDK validator ({type(exc).__name__}): {exc}"]


def _inline_governance_errors(tx_type: str, payload: dict[str, Any]) -> list[str]:
    """Inline fallback validation used when the shared SDK is unavailable."""
    errors: list[str] = []
    for field_name in _GOV_REQUIRED_FIELDS[tx_type]:
        if field_name not in payload:
            errors.append(f"missing required field: {field_name}")
        elif not payload[field_name]:
            errors.append(f"empty required field: {field_name}")

    # Validate vote_type values for GOVERNANCE_VOTE
    if tx_type == "GOVERNANCE_VOTE" and "vote_type" in payload:
        vote_type = str(payload["vote_type"]).lower()
        if vote_type not in ("for", "against", "abstain"):
            errors.append(f"invalid vote_type: {vote_type} (must be 'for', 'against', or 'abstain')")
    return errors


def _sanitize_metric_suffix(value: str) -> str:
    sanitized = _METRIC_KEY_SANITIZE.sub("_", value).strip("_")
    return sanitized or "unknown"


def _utf8_lossy(value: Any) -> str:
    """``value`` as a UTF-8-encodable string (#5248): lone surrogates replaced
    with U+FFFD so the service-state row can bind. Encodable text passes
    through byte-identically — the replacement only ever fires on the exact
    poison the row exists to report."""
    text = value if isinstance(value, str) else str(value)
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-8", errors="replace").decode("utf-8")


def _rejection_metadata(reason: str, height: int, timestamp: datetime) -> str:
    """Serialise why a drained mempool tx was rejected at apply time (#669)."""
    return json.dumps(
        {
            "rejected_reason": reason,
            "rejected_at_height": height,
            "rejected_at": timestamp.isoformat(),
        }
    )


def _attestation_lock_peer_bases(peer_urls) -> list[str]:
    from .proposal_freshness import peer_base_url

    bases: list[str] = []
    for u in peer_urls:
        if u.startswith(("http://", "https://")):
            bases.append(u)
        else:
            base = peer_base_url(u)
            if base:
                bases.append(base)
    return bases


class _SeqTxContext:
    """Per-block shared state threaded through the sequential tx helpers.

    ``processed_txs``/``changed_addresses``/``pending_records`` are the same
    accumulators the monolithic loop used; ``pending_records`` stays deferred
    — Transaction rows are added to the session only after ALL state
    transitions succeed, because adding them inside per-tx savepoints let
    new rows leak when the outer transaction rolled back (e.g. PBFT fail)."""

    def __init__(
        self,
        session: Session,
        account_map: dict[str, Account],
        existing_tx_map: dict[str, int],
        next_height: int,
        timestamp: datetime,
        block_version: int,
        rejected: list[tuple[Any, str]] | None,
    ) -> None:
        self.session = session
        self.account_map = account_map
        self.existing_tx_map = existing_tx_map
        self.next_height = next_height
        self.timestamp = timestamp
        self.block_version = block_version
        self.rejected = rejected
        self.processed_txs: list[Any] = []
        self.changed_addresses: set[str] = set()
        self.pending_records: list[Transaction] = []


def _seq_reject(ctx: _SeqTxContext, tx: Any, reason: str) -> None:
    if ctx.rejected is not None:
        ctx.rejected.append((tx, reason))


def _parallel_build_graph(pending_txs: list[Any]):
    """Build the tx dependency graph and the tx_hash -> tx index."""
    graph = DependencyGraph()
    tx_by_hash: dict[str, Any] = {}
    for idx, tx in enumerate(pending_txs):
        read_set, write_set = extract_read_write_sets(tx.content)
        graph.add_transaction(tx.tx_hash, read_set, write_set, index=idx)
        tx_by_hash[tx.tx_hash] = tx
    return graph, tx_by_hash


def _parallel_bridge_authority(
    session: Session, chain_id: str, next_height: int, block_version: int, pending_txs
) -> str | None:
    """Resolve the bridge release authority once per block, only when a
    v5+ block actually contains a bridge-signed tx."""
    if block_version >= 5 and any(_determine_tx_type(tx.content) in BRIDGE_AUTHORITY_TX_TYPES for tx in pending_txs):
        return _bridge_release_authority(session, chain_id, next_height)
    return None


def _parallel_tx_data_map(
    pending_txs: list[Any], account_map: dict[str, Account], block_version: int
) -> dict[str, dict[str, Any]]:
    """Prepare tx_data for each tx (with nonce set from account_map)."""
    tx_data_map: dict[str, dict[str, Any]] = {}
    for tx in pending_txs:
        tx_data = tx.content.copy()
        sender = _to_ait_address(tx_data.get("from", ""))
        sender_account = account_map.get(sender)
        # Bridge credits sign their semantic fields at issuance (v5) —
        # overwriting the nonce with the pseudo-sender account's would
        # invalidate the authority signature.
        if _determine_tx_type(tx_data) not in ("BRIDGE_RELEASE", "BRIDGE_REFUND") and use_account_nonce_override(
            tx_data, block_version
        ):
            tx_data["nonce"] = sender_account.nonce if sender_account else 0
        tx_data["value"] = tx_data.get("amount", 0)
        tx_data_map[tx.tx_hash] = tx_data
    return tx_data_map


def _parallel_refresh_group_nonces(
    group, tx_data_map: dict[str, dict[str, Any]], account_map: dict[str, Account], block_version: int
) -> None:
    """Update nonces from account_map before processing each group
    (conflicting txs in later groups need updated nonces from earlier groups)."""
    for tx_hash in group:
        tx_data = tx_data_map[tx_hash]
        sender = _to_ait_address(tx_data.get("from", ""))
        sender_account = account_map.get(sender)
        if (
            sender_account
            and _determine_tx_type(tx_data) not in ("BRIDGE_RELEASE", "BRIDGE_REFUND")
            and use_account_nonce_override(tx_data, block_version)
        ):
            tx_data["nonce"] = sender_account.nonce


class _ProposalReleaseLedger:
    """#1300 §3 release-map bookkeeping for one proposal attempt.

    Tracks which of this attempt's reserved hashes have been accounted for and
    emits ``release_reservations`` calls with the exit-appropriate reason.
    Hashes whose ``existing_tx_map`` entry has a real block height are
    reclassified ``already_sealed`` (dup-skip, F1). Kept at module level so
    ``_propose_block`` stays under the C901 ratchet.
    """

    def __init__(
        self,
        mempool: Any,
        chain_id: str,
        reserved_hashes: Iterable[str],
        existing_tx_map: dict[str, int],
        owner_id: str,
    ) -> None:
        self._mempool = mempool
        self._chain_id = chain_id
        self._reserved = set(reserved_hashes)
        self._released: set[str] = set()
        self._existing_tx_map = existing_tx_map
        self._owner_id = owner_id
        self._release = getattr(mempool, "release_reservations", None)

    def release_hashes(self, hashes: Iterable[str], reason: str) -> None:
        todo = [h for h in hashes if h in self._reserved and h not in self._released]
        if not todo:
            return
        self._released.update(todo)
        if self._release is None:
            return
        sealed_like = {h for h in todo if self._existing_tx_map.get(h) is not None}
        normal = [h for h in todo if h not in sealed_like]
        if normal:
            self._release(self._chain_id, normal, reason, owner_id=self._owner_id)
        if sealed_like:
            self._release(self._chain_id, sorted(sealed_like), "already_sealed", owner_id=self._owner_id)

    def release_leftovers(self, reason: str = "cancelled") -> None:
        self.release_hashes(self._reserved - self._released, reason)


def _requeue_unsealed_txs(
    mempool: Any,
    chain_id: str,
    pending_txs: Iterable[Any],
    rejected_txs: Iterable[tuple[Any, str]],
    mempool_hashes: set[str],
    logger: Any,
    *,
    when: str = "proposal abort",
) -> int:
    """Return drained-but-unsealed mempool txs to the pool after an abort.

    ``drain`` deletes rows at selection time, so every non-sealing proposal
    exit must account for them: apply/gate rejects get terminal ``rejected``
    rows, and the rest go back to the pool — otherwise a tx (e.g. a
    wallet-signed bridge lock) vanishes with no sealed or rejected record
    while its off-chain state stays pending forever (#4607). Only hashes in
    ``mempool_hashes`` are eligible: pre-registered DB rows are re-collected
    every round, and re-adding their synthetic content would inject an
    unsigned duplicate that fails the v9 bridge-lock gate. ``mempool.add``
    re-runs admission (sealed check, nonce slot, conflicts), so a tx that
    sealed or was outbid while drained is refused rather than duplicated.

    ``when`` labels the log line — the same helper also returns
    nonce-deferred txs after a successful seal (#4810).
    """
    rejected_hashes = {tx.tx_hash for tx, _ in rejected_txs}
    candidates = [tx for tx in pending_txs if getattr(tx, "tx_hash", None) and tx.tx_hash not in rejected_hashes]
    return _requeue_tx_list(mempool, chain_id, candidates, mempool_hashes, logger, when=when)


def _requeue_tx_list(
    mempool: Any,
    chain_id: str,
    txs: Iterable[Any],
    mempool_hashes: set[str],
    logger: Any,
    *,
    when: str,
) -> int:
    """Re-add an explicit drained-tx list to the pool (#4607/#4810)."""
    requeued = 0
    for tx in txs:
        tx_hash = getattr(tx, "tx_hash", None)
        if not tx_hash or tx_hash not in mempool_hashes:
            continue
        content = getattr(tx, "content", None)
        if not isinstance(content, dict):
            continue
        try:
            mempool.add(content, chain_id=chain_id, tx_hash=tx_hash)
            requeued += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("[PROPOSE] failed to requeue unsealed tx %s on %s: %s", tx_hash, chain_id, exc)
            # #4659: park the tx in the durable requeue outbox so a transient
            # store error cannot silently lose a drained transaction; the next
            # proposal selection retries it through full admission. Pools
            # without the hook (in-memory, test doubles) keep warn-only.
            record_failure = getattr(mempool, "record_requeue_failure", None)
            if record_failure is not None:
                try:
                    record_failure(chain_id, tx_hash, content, str(exc))
                except Exception as record_exc:  # noqa: BLE001
                    metrics_registry.increment("mempool_requeue_persist_failed_total")
                    logger.error(
                        "[PROPOSE] could not persist requeue failure for %s on %s: %s",
                        tx_hash,
                        chain_id,
                        record_exc,
                    )
    if requeued:
        logger.info("[PROPOSE] requeued %s unsealed txs on %s after %s", requeued, chain_id, when)
    return requeued


def _requeue_unsealed_after_seal(
    mempool: Any,
    chain_id: str,
    pending_txs: Iterable[Any],
    processed_txs: Iterable[Any],
    rejected_txs: Iterable[tuple[Any, str]],
    mempool_hashes: set[str],
    logger: Any,
) -> None:
    """Return drained-but-unsealed txs to the pool once the block is durable (#4810).

    ``_process_proposal_txs`` withholds nonce-AHEAD refusals from
    ``rejected_txs`` — those txs are premature, not invalid, and must not
    die with the drain. Everything else unsealed (rejections aside) is
    already filtered inside ``_requeue_unsealed_txs``.
    """
    pending = list(pending_txs)
    processed = list(processed_txs)
    if len(pending) <= len(processed):
        return
    sealed_hashes = {tx.tx_hash for tx in processed}
    unsealed = [tx for tx in pending if tx.tx_hash not in sealed_hashes]
    _requeue_unsealed_txs(mempool, chain_id, unsealed, rejected_txs, mempool_hashes, logger, when="block seal")


def _active_consensus_domain(height: int | None, domain: str) -> str | None:
    """#1298: return ``domain`` when the block height is at/above the armed
    domain-separation activation height, else None (legacy preimage)."""
    activation = getattr(settings, "consensus_domain_separation_height", None)
    if activation is None or height is None or height < activation:
        return None
    return domain


def _sign_consensus(message: dict[str, Any], private_key: str, domain: str | None) -> str:
    """Sign ``message`` under ``domain`` when armed, else the legacy preimage."""
    from aitbc.crypto.consensus_signing import sign_consensus_message, sign_consensus_message_domain

    if domain is None:
        return sign_consensus_message(message, private_key)
    return sign_consensus_message_domain(message, private_key, domain)


async def _send_abandon(
    chain_id: str,
    validator_keys: dict[str, str],
    logger: Any,
    height: int,
    block_hash: str,
    proposer: str,
    round_number: int | None = None,
) -> bool:
    """Sign and publish one abandon statement (#1301 L2); False when it could not go out."""
    private_key = validator_keys.get(proposer) or getattr(settings, "proposer_key", None)
    if not private_key:
        return False
    try:
        stmt = abandon.build_abandon(chain_id, height, block_hash, round_number, proposer, private_key)
        await gossip_broker.publish(abandon.abandon_topic(chain_id), stmt)
        metrics_registry.increment("vote_journal_abandon_published_total")
        logger.warning("[PROPOSE] Published abandon for %s at height %s", block_hash[:18], height)
    # best effort; the valve remains the backstop
    except Exception as exc:  # noqa: BLE001
        logger.warning("Abandon publish failed at height %s: %s", height, exc)
        return False
    return True


class _PoaBaseMixin:
    """Core lifecycle, attestation, journal, hashing, and PBFT plumbing for ``PoAProposer`` (#1867 pure-move split)."""

    if TYPE_CHECKING:

        def _assemble_proposal_block(self, *args: Any, **kwargs: Any) -> Any: ...
        def _attach_unlock_justification(self, *args: Any, **kwargs: Any) -> Any: ...
        async def _broadcast_block(self, block: Block, processed_txs: list[Any]) -> bool: ...
        def _commit_and_record_block(self, *args: Any, **kwargs: Any) -> Any: ...
        def _collect_proposal_txs(self, *args: Any, **kwargs: Any) -> Any: ...
        def _ensure_genesis_block(self, *args: Any, **kwargs: Any) -> Any: ...
        def _evict_mempool_txs(self, *args: Any, **kwargs: Any) -> Any: ...
        def _gate_release_plan(self, *args: Any, **kwargs: Any) -> Any: ...
        async def _run_gates_released(self, *args: Any, **kwargs: Any) -> Any: ...
        def _honor_prior_votes(self, *args: Any, **kwargs: Any) -> Any: ...
        def _note_same_hash_retry(self, *args: Any, **kwargs: Any) -> Any: ...
        def _own_addresses(self, *args: Any, **kwargs: Any) -> Any: ...
        def _passes_early_gates(self, *args: Any, **kwargs: Any) -> Any: ...
        def _peek_same_hash_retry(self, *args: Any, **kwargs: Any) -> Any: ...
        def _persist_rejected_txs(self, *args: Any, **kwargs: Any) -> Any: ...
        def _process_proposal_txs(self, *args: Any, **kwargs: Any) -> Any: ...
        async def _recover_quorum_commit(self, envelope: dict[str, Any]) -> bool: ...
        def _reject_if_all_invalid(self, *args: Any, **kwargs: Any) -> Any: ...
        def _resolve_post_collect_proposal(self, *args: Any, **kwargs: Any) -> Any: ...
        def _resolve_proposal_head(self, *args: Any, **kwargs: Any) -> Any: ...
        def _run_journaled_gates(self, *args: Any, **kwargs: Any) -> Any: ...
        def _same_hash_retry_horizon_seconds(self, *args: Any, **kwargs: Any) -> Any: ...
        def _select_round_proposer(self, *args: Any, **kwargs: Any) -> Any: ...
        def _sign_block_hash_for(self, *args: Any, **kwargs: Any) -> Any: ...
        def _stamp_rejected_tx_metadata(self, *args: Any, **kwargs: Any) -> Any: ...
        def _tx_snapshot_key(self, *args: Any, **kwargs: Any) -> Any: ...

    def __init__(
        self,
        *,
        config: ProposerConfig,
        session_factory: Callable[[], AbstractContextManager[Session]],
        consensus: MultiValidatorPoA | None = None,
        sync_manager: Any | None = None,
    ) -> None:
        self._config = config
        self._session_factory = session_factory
        self._logger = get_logger(__name__)
        if config.max_txs_per_block > PROVEN_BUILDER_TX_CAPACITY:
            self._logger.warning(
                "[PROPOSE:%s] max_txs_per_block=%d exceeds the builder's proven capacity %d (#5247): "
                "a pool deeper than %d transactions may fail to seal. Lower the setting or re-prove "
                "capacity with test_block_savepoint_depth_5247 before raising it.",
                config.chain_id,
                config.max_txs_per_block,
                PROVEN_BUILDER_TX_CAPACITY,
                PROVEN_BUILDER_TX_CAPACITY,
            )
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._propose_phase: str | None = None
        self._last_proposer_id: str | None = None
        self._last_block_timestamp: datetime | None = None
        self._multi_validator: MultiValidatorPoA | None = consensus
        self._sync_manager: Any | None = sync_manager
        self._validator_keys: dict[str, str] = {}
        self._remote_attestation: RemoteAttestationService | None = None
        self._republish_tasks: set[asyncio.Task[None]] = set()  # #1268 seal re-announcers
        # #1985: abandons this proposer owes the mesh (liveness flag) and the once-per-start orphan-scan latch
        self._abandon_ledger = abandon.AbandonLedger(path=abandon.ledger_path(config.chain_id))
        self._abandon_orphans_done = False
        # #1281: unlock justification produced by the armed evidence valve,
        # keyed by proposal height — consumed by _record_proposal_vote,
        # the attest_request, and block_metadata.unlock_justification.
        self._unlock_justifications: dict[int, dict[str, Any]] = {}
        # #1298: (height, parent_hash, timestamp, not_after_epoch, tx_key)
        # of the last assembled proposal, reused for same-hash retries while
        # inside the attestation-lock/header-age horizon. Parent and tx-set
        # binding: a reorg at the same height or a drifted mempool drain
        # would assemble a different hash under the pinned timestamp — a
        # rival inside attesters' lock window — so both invalidate the pin.
        self._same_hash_retry: tuple[int, Any, datetime, float, tuple[Any, ...]] | None = None
        # Warn-once latch for a computed same-hash retry horizon <= 0 — the
        # feature is silently inert in that configuration, so it must be
        # visible in the journal instead of looking like ordinary churn.
        self._same_hash_retry_horizon_warned = False
        # Pre-proposal freshness gate (2026-09-27 stale-head fork fix). The
        # verdict is cached per local head for a few seconds — never carried
        # into a later round. _freshness_fetch/_monotonic exist so tests can
        # inject a stub instead of hitting HTTP or real time.
        self._freshness_fetch: Any = None
        self._monotonic: Callable[[], float] = time.monotonic
        self._freshness_cache_key: tuple[int, str] | None = None
        self._freshness_cache_ok: bool = True
        self._freshness_cache_expires: float = 0.0
        # peer base -> local height when we kicked a pull from it
        self._freshness_pulls: dict[str, int] = {}
        # peer base -> monotonic deadline it is quarantined from the ahead check
        self._freshness_quarantined: dict[str, float] = {}
        # gate name -> last head key / height we warned about having no peers (#1260)
        self._no_peers_warned: dict[str, Any] = {}
        # #1741: monotonic timestamp of the last wall-clock-skew error log.
        self._clock_skew_warned_at = 0.0
        if self._multi_validator is not None:
            self._load_validator_set()
            self._load_validator_keys()
        elif self._multi_validator is None and getattr(settings, "multi_validator_consensus_enabled", False):
            if getattr(settings, "validator_set", ""):
                from .multi_validator_poa import get_consensus

                self._multi_validator = get_consensus(self._config.chain_id)
                self._load_validator_set()
                self._load_validator_keys()
            else:
                self._logger.warning(
                    "multi_validator_consensus_enabled is True but validator_set is empty; "
                    "falling back to single proposer for chain %s",
                    self._config.chain_id,
                )
        self._pbft_consensus: PBFTConsensus | None = None
        if settings.pbft_consensus_enabled and self._multi_validator is not None and self._validator_keys:
            self._pbft_consensus = PBFTConsensus(
                self._multi_validator,
                private_key=settings.proposer_key or "",
                chain_id=self._config.chain_id,
                local_validator=self._config.proposer_id,
                sync_manager=self._sync_manager,
                chain_state_session_factory=self._session_factory,
            )
            from ..gossip import gossip_broker

            self._pbft_consensus.set_gossip_backend(gossip_broker)
            self._sync_pbft_to_head()
            self._logger.info(
                "PBFT consensus initialized for chain %s with local validator %s",
                self._config.chain_id,
                self._config.proposer_id,
            )

        # #4999: durable quorum-commit checkpoint — one pending envelope per
        # chain, next to the vote/abandon journals. Loaded in ``start()``
        # before any signing path opens; shape-only validation, consensus
        # rules stay with the pipeline.
        self._quorum_checkpoint = QuorumCommitCheckpoint(
            DATA_DIR / "data" / config.chain_id / "pending_quorum_commit.json", config.chain_id
        )
        if self._multi_validator is not None and self._validator_keys:
            self._remote_attestation = RemoteAttestationService(
                self._config.chain_id, self._validator_keys, session_factory=self._session_factory
            )
            if self._sync_manager is not None:
                # #1268: lets the attester's fetch-before-unlock pull a voted block.
                self._remote_attestation.pull_hook = self._sync_manager.pull_from_peer
            # #4999: the last pre-sign refusal — a pending quorum commit at
            # this height pins the exact hash, so this node never attests a
            # rival while recovery is outstanding.
            self._remote_attestation._pending_quorum_blocks_rival = self._quorum_checkpoint.blocks_rival
            self._logger.info(
                "Remote attestation service initialized for chain %s with %s local key(s)",
                self._config.chain_id,
                len(self._validator_keys),
            )
        if self._pbft_consensus is not None:
            # #4999: same refusal inside the PBFT machine — no prepare/commit
            # for a rival of the checkpointed hash, no re-run of the wire for it.
            self._pbft_consensus._pending_quorum_blocks_rival = self._quorum_checkpoint.blocks_rival
            # #5018: no vote for a second block at a height the chain has sealed.
            self._pbft_consensus._sealed_block_conflict = self._sealed_block_conflict

    def _sealed_block_conflict(self, height: int, block_hash: str) -> bool:
        """True when ``height`` is sealed on the local chain with a block other than ``block_hash`` (#5018).

        A height at or below the head without a stored block counts as a
        conflict: it is sealed, and this node cannot show it is the same block.
        """
        with self._session_factory() as session:
            head = session.exec(
                select(Block.height).where(Block.chain_id == self._config.chain_id).order_by(text("height DESC")).limit(1)
            ).first()
            if head is None or height > head:
                return False
            sealed = session.exec(
                select(Block.hash).where(Block.chain_id == self._config.chain_id, Block.height == height)
            ).first()
        return sealed is None or sealed.lower() != block_hash.lower()

    def _sync_pbft_to_head(self, head: Block | None = None) -> None:
        """#2145: PBFT's intake window is based on its local sequence; keep it at the sealed head."""
        if self._pbft_consensus is None:
            return
        try:
            head = head if head is not None else self._fetch_chain_head()
            if head is not None:
                self._pbft_consensus.sync_to_head(head.height)
                # #2157: keep the view window on the clock-derived round, not on a counter that restarts at 0.
                self._pbft_consensus.sync_view(self._proposer_round(head.timestamp, datetime.now(UTC)))
        # a head read must never stop the proposer
        except Exception as exc:  # noqa: BLE001
            self._logger.warning("PBFT head sync failed: %s", exc)

    def _fetch_chain_head(self) -> Block | None:
        """Fetch the current chain head block from the database."""
        with self._session_factory() as session:
            return session.exec(
                select(Block).where(Block.chain_id == self._config.chain_id).order_by(text("height DESC")).limit(1)
            ).first()

    def _load_validator_set(self) -> None:
        """Load the validator set from settings into MultiValidatorPoA."""
        if not self._multi_validator or not settings.validator_set:
            return
        try:
            import json
            from decimal import Decimal

            from .multi_validator_poa import ValidatorRole

            validators = json.loads(settings.validator_set)
            env_addresses = set()
            for v in validators:
                address = v.get("address")
                stake = v.get("stake", "1000")
                if address:
                    self._multi_validator.add_validator(address, Decimal(str(stake)))
                    # Promote to active validator so it is eligible for proposer selection.
                    # The table is canonical-keyed at ingestion (#5334) — the raw
                    # operator spelling does not key anything any more.
                    canon = canonical_address(address)
                    self._multi_validator.validators[canon].role = ValidatorRole.VALIDATOR
                    env_addresses.add(canon)
            # Row-persisted validators dropped from VALIDATOR_SET must leave the
            # rotation — env is the membership source of truth.
            for addr in self._multi_validator.deactivate_absent_from(env_addresses):
                self._logger.info("Validator %s absent from VALIDATOR_SET — marked inactive", addr)
            self._multi_validator.save_state()
            self._logger.info(
                "Loaded %s validators into MultiValidatorPoA for chain %s",
                len(validators),
                self._config.chain_id,
            )
        except (
            ImportError,
            SQLAlchemyError,
            ArithmeticError,
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
        ) as e:
            self._logger.warning("Failed to load validator set: %s", e)

    def _load_validator_keys(self) -> None:
        """Load the local validator keys from settings."""
        if not settings.validator_keys:
            return
        try:
            import json

            # #5334: the keys file is looked up by the proposer text the schedule
            # emits — canonical at ingestion — so the file's own spelling must be
            # normalized the same way, or a lower-case keys file silently benches
            # the node on exactly its own turns.
            self._validator_keys = {canonical_address(addr): key for addr, key in json.loads(settings.validator_keys).items()}
            self._logger.info(
                "Loaded %s local validator keys for chain %s",
                len(self._validator_keys),
                self._config.chain_id,
            )
        except (ImportError, RecursionError, TypeError, ValueError) as e:
            self._logger.warning("Failed to load validator keys: %s", e)

    def _select_proposer(self, block_height: int, round_number: int = 0) -> str | None:
        """Select the proposer for a block height and round.

        When multi-validator consensus is enabled, use MultiValidatorPoA
        round-robin selection from the active validator set. Otherwise fall
        back to the single proposer_id from ProposerConfig.
        """
        if self._multi_validator:
            proposer = self._multi_validator.select_proposer(block_height, round_number)
            if proposer:
                return proposer
            self._logger.warning("MultiValidatorPoA returned no proposer for height %s", block_height)
        return self._config.proposer_id

    def _proposer_round(self, parent_timestamp: datetime | None, block_timestamp: datetime) -> int:
        """Rounds this height has gone without a block; 0 is the scheduled slot.

        Derived from block timestamps rather than from local state, so the
        proposer and every validator that later checks the block agree on the
        round without exchanging view-change messages.
        """
        if not self._multi_validator:
            return 0
        from ..config import settings as _settings
        from .multi_validator_poa import proposer_round

        return proposer_round(parent_timestamp, block_timestamp, getattr(_settings, "consensus_proposer_round_seconds", 120))

    @staticmethod
    def _certificate_commit_count(
        certificate: list[dict[str, Any]], block_hash: str, members: set[str] | frozenset[str] | list[str]
    ) -> int:
        """Count distinct set members that committed to ``block_hash`` in a PBFT certificate.

        Counted the same way ``sync_validator._validate_pbft_certificate`` counts
        them -- distinct senders of commit messages bound to this block hash,
        proposer included -- so the proposer never rejects a block that every
        follower would accept. Only senders in ``members`` (the active consensus
        participant set, any address spelling) count: a commit from an address
        outside the set is not a vote no matter how valid its signature.
        Signatures are not re-verified here: these commits were verified by the
        local PBFT engine before it accepted them.
        """
        member_set = {canonical_address(a) for a in members}
        seen: set[str] = set()
        for commit in certificate:
            if not isinstance(commit, dict) or commit.get("message_type") != "commit":
                continue
            sender = commit.get("sender", "")
            if not sender:
                continue
            commit_block_hash = commit.get("block_hash", "")
            if commit_block_hash and commit_block_hash != block_hash:
                continue
            sender_c = canonical_address(sender)
            if sender_c not in member_set:
                continue
            seen.add(sender_c)
        return len(seen)

    def _attestable_addresses(self) -> set[str] | None:
        """Canonical addresses allowed to attest, or None when unset (#1940 F6).

        ``VALIDATOR_SET`` env is the membership source of truth (same
        precedence as ``_remote_validators_configured``); the persisted
        multi-validator set is the fallback. ``None`` means no set is
        configured — callers keep legacy sign-every-key behavior.
        """
        raw = getattr(settings, "validator_set", "") or ""
        if raw.strip():
            try:
                env = json.loads(raw)
            except (RecursionError, TypeError, ValueError):  # malformed payload JSON decodes to the empty/default branch
                env = None
            if isinstance(env, list):
                return {canonical_address(v["address"]) for v in env if isinstance(v, dict) and v.get("address")}
        if self._multi_validator is not None and self._multi_validator.validators:
            return {canonical_address(addr) for addr in self._multi_validator.validators}
        return None

    async def _honor_vote_journal(self, next_height: int, proposer: str) -> bool:
        """True while a live journal vote of ``proposer`` suppresses a proposal.

        #1268: a fresh proposal always hashes differently from any vote this
        validator already cast at the height, so any live entry conflicts. The
        suppression is durable (restart-safe) and has no wall-clock expiry;
        before the liveness valve may open, the voted block is looked up on
        the mesh and pulled if a peer serves it, so the head advances onto it
        instead of racing it. Flag off: returns False without touching the
        journal.
        """
        if not vote_journal_enabled():
            return False
        # #1281: a stale justification from an aborted attempt must never
        # leak onto a later proposal at this height.
        self._unlock_justifications.pop(next_height, None)
        journal = get_vote_journal(self._config.chain_id)
        journal.prune_below(next_height - 1)  # next_height - 1 is the local tip: decided history
        votes = journal.votes_at(next_height, proposer)
        if not votes:
            return False
        base = await locate_voted_block(self._config.chain_id, next_height, {v.block_hash for v in votes})
        if base is not None:
            pull = self._sync_manager.pull_from_peer if self._sync_manager is not None else None
            kick_pull(pull, self._config.chain_id, base)
            metrics_registry.increment("vote_journal_proposal_suppressed_total")
            self._logger.warning(
                "[PROPOSE] Vote journal: already voted at height %s — pulling the voted block from %s instead of proposing",
                next_height,
                base,
            )
            return True
        unlock = float(getattr(settings, "vote_journal_unlock_seconds", 300.0))
        if all(valve_open(v, unlock) for v in votes):
            # #1280: fresh contention evidence (a peer serving a different
            # block at this height) suppresses the proposal too — delay only,
            # capped, never a signature outside the journal/UC path.
            hold = contention_hold(self._config.chain_id, next_height)
            if hold is not None:
                pull = self._sync_manager.pull_from_peer if self._sync_manager is not None else None
                if hold.sealed and hold.base and getattr(settings, "vote_journal_sealed_rival_pull", False):
                    kick_pull(pull, self._config.chain_id, hold.base)
                    metrics_registry.increment("vote_journal_sealed_rival_pull_total")
                metrics_registry.increment("vote_journal_contention_hold_total")
                self._logger.warning(
                    "[PROPOSE] Vote journal contention hold at height %s: peer serves rival %s "
                    "(sealed=%s) — holding despite valve age",
                    next_height,
                    hold.rival_hash[:18],
                    hold.sealed,
                )
                return True
            justification: dict[str, Any] | None = None
            if unavail.justification_enabled():
                # #1281 armed barrier: age+miss only triggers collection —
                # release needs the verifiable justification bundle.
                justification = await unavail.unlock_justification(
                    self._config.chain_id,
                    next_height,
                    {v.block_hash for v in votes},
                    ignore=self._own_addresses(),
                    # Propose path may await the shared UC probe — it is not
                    # the gossip listener; single-flight keeps it to one
                    # collection per (height, hash) mesh-wide per node.
                    wait_for_probe=True,
                )
                if justification is None:
                    metrics_registry.increment("vote_journal_proposal_suppressed_total")
                    self._logger.warning(
                        "[PROPOSE] Vote journal barrier holds height %s — "
                        "valve expired but no verifiable unlock justification",
                        next_height,
                    )
                    return True
                self._unlock_justifications[next_height] = justification
            metrics_registry.increment("vote_journal_valve_opened_total")
            self._logger.warning(
                "[PROPOSE] Vote journal valve opened at height %s: voted block unserved for over %.0fs — proposing%s",
                next_height,
                unlock,
                " [justified: unavailability_cert]" if justification is not None else "",
            )
            return False
        metrics_registry.increment("vote_journal_proposal_suppressed_total")
        self._logger.warning(
            "[PROPOSE] Vote journal: already voted at height %s and no peer serves the voted block; holding",
            next_height,
        )
        return True

    async def _propose_block(self) -> bool:
        # C-1: per-phase tracing. The 1804 freeze showed that a silent hang
        # between heartbeat lines is impossible to diagnose from logs alone.
        # Each phase now logs its start and duration so the journal shows
        # exactly which await blocked if the proposer stalls again.
        chain = self._config.chain_id
        self._propose_phase = "idle"
        _t0 = time.time()
        # #4999: a checkpointed quorum commit outranks every fresh proposal
        # path — recover the exact signed envelope before any slot selection,
        # mempool collection, signing or gates run. The checkpoint is the
        # in-process rival lock as well: while it is pending this node never
        # signs anything else at that height.
        pending_quorum = self._quorum_checkpoint.pending()
        if pending_quorum is not None:
            return await self._recover_quorum_commit(pending_quorum)
        self._propose_phase = "early_gates"
        self._logger.debug("[PROPOSE:%s] phase=early_gates start", chain)
        mempool = await self._passes_early_gates()
        self._logger.debug("[PROPOSE:%s] phase=early_gates done %.3fs", chain, time.time() - _t0)
        if mempool is None:
            return False
        with self._session_factory() as session:
            round_ctx = await self._resolve_round_context(session, chain)
            if round_ctx is None:
                return False
            head, next_height, parent_hash, interval_seconds, timestamp, proposer, round_number, retry_cand = round_ctx
            _t2 = time.time()
            reservation_owner = self._reservation_owner_for(proposer)
            # #4607: drain deletes mempool rows at selection time, so abort
            # paths below must know which drained txs actually came from the
            # pool (pre-registered DB rows are re-collected every round and
            # must NOT be re-added — their synthetic content is unsigned).
            mempool_hashes: set[str] = set()
            pending_txs, account_map, existing_tx_map, reserved_hashes, stale_nonce_txs, undecodable_txs = (
                self._collect_proposal_txs(
                    session,
                    mempool,
                    reservation_owner=reservation_owner,
                    reservation_proposer=proposer,
                    reservation_height=next_height,
                    reservation_round=round_number,
                    block_version=get_block_version_for_height(next_height),
                    mempool_hashes_out=mempool_hashes,
                )
            )
            # #1300 §3 release map: every exit below accounts for the hashes
            # this attempt reserved; the finally is the BaseException safety
            # net (CancelledError included — the outer except Exception at the
            # watchdog level does not catch it).
            ledger = _ProposalReleaseLedger(
                mempool, self._config.chain_id, reserved_hashes, existing_tx_map, reservation_owner
            )
            # DRAIN-SKIP-SILENT-1 (#669) / #2414: every drained tx the apply
            # path refuses is collected here and written back as
            # status='rejected' so the submitter's hash query surfaces a
            # terminal outcome instead of the record vanishing with the
            # mempool entry. Nonce-stale drains are terminally dead — record
            # them alongside apply-rejected txs so they get a ``rejected``
            # row, a block_metadata entry for follower eviction, and mempool
            # release on every exit path.
            rejected_txs: list[tuple[Any, str]] = [(tx, "nonce_below_confirmed") for tx in stale_nonce_txs]
            # #5248: undecodable entries are terminally dead exactly like the
            # nonce-stale class — they join the rejected trail (terminal row,
            # pool eviction in both mempool modes, no requeue) while every
            # honest transaction proceeds into the block.
            rejected_txs.extend((tx, "undecodable_content") for tx in undecodable_txs)
            # #4999: initialized so the exception path can ask the checkpoint
            # question without conflating an unassembled block with a false.
            block_hash: str | None = None
            try:
                resolved_tx = await self._resolve_post_collect_proposal(
                    head, next_height, timestamp, proposer, round_number, retry_cand, pending_txs
                )
                if resolved_tx is None:
                    return self._abort_post_collect(mempool, pending_txs, rejected_txs, mempool_hashes, ledger)
                timestamp, proposer, round_number = resolved_tx
                # #2193 F2: pre-apply copies for the post-gates re-apply (None = flag off).
                release_plan = self._gate_release_plan(pending_txs, account_map, existing_tx_map, rejected_txs)
                processed_txs, changed_addresses, ok = self._process_proposal_txs(
                    session, pending_txs, account_map, existing_tx_map, next_height, timestamp, rejected_txs, release_plan
                )
                self._logger.debug("[PROPOSE:%s] phase=collect_txs done %.3fs", chain, time.time() - _t2)
                if not ok:
                    # The apply path already rolled the session back; commit the
                    # rejection records on their own so they survive the abort.
                    return self._abort_apply_invalid(
                        mempool,
                        session,
                        pending_txs,
                        rejected_txs,
                        mempool_hashes,
                        next_height,
                        timestamp,
                        ledger,
                        "apply_abort",
                    )
                if self._reject_if_all_invalid(session, pending_txs, processed_txs):
                    return self._abort_apply_invalid(
                        mempool,
                        session,
                        pending_txs,
                        rejected_txs,
                        mempool_hashes,
                        next_height,
                        timestamp,
                        ledger,
                        "all_invalid_abort",
                    )
                # Success path: the rows join the proposal's own transaction and
                # commit (or roll back) with the block.
                self._persist_rejected_txs(session, rejected_txs, next_height, timestamp, commit=False)
                _t3 = time.time()
                self._propose_phase = "assemble_block"
                block, block_hash = self._assemble_proposal_block(
                    session, next_height, parent_hash, timestamp, processed_txs, proposer
                )
                self._note_same_hash_retry(next_height, parent_hash, timestamp, self._tx_snapshot_key(pending_txs))
                self._logger.debug("[PROPOSE:%s] phase=assemble_block done %.3fs", chain, time.time() - _t3)
                # v0.7.2: sign the canonical block header here, before the gates —
                # the attest_request built inside _run_consensus_gates carries
                # block.signature as its proposer_signature, so it must exist at
                # request-build time, not only post-commit (#1156). The signed
                # message is the fixed 7-field header; block_metadata stamped
                # after signing stays valid.
                block.signature = self._sign_block_hash_for(proposer, block)
                metadata_dict: dict[str, Any] = {}
                # #2749: seed the deterministic stamps BEFORE the gates. The
                # PBFT pre-prepare body carries ``block.block_metadata`` and
                # every validator's commit-quorum re-seal rebuilds its gossip
                # payload from that persisted body — stamps added only after
                # the gates never left the proposer, so followers stored
                # certificate-only metadata, wrote no ``rejected`` rows, and
                # kept apply-rejected txs in their mempools until TTL.
                # block_metadata is outside the signed header and the block
                # hash, so early stamping cannot affect consensus; the
                # post-gates dump below still adds the gate-time keys
                # (pbft_certificate, attestations, unlock_justification).
                # v0.25.7: state-transition rule version so followers replay
                # this block with the same rules that produced its state_root.
                metadata_dict["state_transition_version"] = get_block_version_for_height(next_height)
                # R14-M1 (#1248): apply-rejected identities so followers
                # release the dead (sender, nonce) slots instead of letting
                # them squat until mempool_entry_ttl.
                self._stamp_rejected_tx_metadata(metadata_dict, rejected_txs)
                block.block_metadata = json.dumps(metadata_dict)
                _t4 = time.time()
                self._propose_phase = "consensus_gates"
                self._logger.info(
                    "[PROPOSE:%s] phase=consensus_gates start height=%s round=%s", chain, next_height, round_number
                )
                # #2193 F2: gates with the write lock released and a post-gates re-apply.
                # "ok" with the flag off (plain gates), "sealed" when the import path already
                # sealed this exact block, "gates_failed"/"abort" end the round.
                verdict = await self._run_gates_released(
                    session,
                    block,
                    block_hash,
                    proposer,
                    round_number,
                    next_height,
                    metadata_dict,
                    transactions=[{**(tx.content or {}), "tx_hash": tx.tx_hash} for tx in processed_txs],
                    release_plan=release_plan,
                    parent_hash=parent_hash,
                    timestamp=timestamp,
                    processed_txs=processed_txs,
                    rejected_txs=rejected_txs,
                )
                if verdict in ("gates_failed", "abort"):
                    self._logger.warning("[PROPOSE:%s] phase=consensus_gates failed %.3fs", chain, time.time() - _t4)
                    return self._handle_gate_verdict_failure(
                        verdict,
                        mempool,
                        session,
                        pending_txs,
                        rejected_txs,
                        mempool_hashes,
                        next_height,
                        timestamp,
                        block_hash,
                        ledger,
                    )
                self._logger.debug("[PROPOSE:%s] phase=consensus_gates done %.3fs", chain, time.time() - _t4)
                return await self._commit_broadcast_and_cleanup(
                    chain,
                    mempool,
                    session,
                    block,
                    block_hash,
                    proposer,
                    interval_seconds,
                    timestamp,
                    verdict,
                    next_height,
                    metadata_dict,
                    processed_txs,
                    pending_txs,
                    rejected_txs,
                    mempool_hashes,
                    ledger,
                    _t0,
                )
            except BaseException:
                # #4985: drain deletes mempool rows at selection time, so an
                # exception escaping this block (observed live: sqlite
                # "database is locked" at block commit, after 3/3 attestations)
                # skips every verdict-path requeue and the txs vanish silently.
                # #4999: with a quorum commit checkpointed at this exact
                # height/hash the canonical outcome is unresolved — every
                # mempool-sourced drain goes back, including apply-rejected
                # ones, and no standalone rejection rows are written.
                quorum_pending = block_hash is not None and self._quorum_checkpoint.holds(next_height, block_hash)
                self._recover_drained_txs_after_exception(
                    mempool,
                    session,
                    pending_txs,
                    rejected_txs,
                    mempool_hashes,
                    next_height,
                    timestamp,
                    quorum_pending=quorum_pending,
                )
                raise
            finally:
                ledger.release_leftovers("cancelled")

    @staticmethod
    def _proposal_timestamp(retry_cand: tuple | None) -> datetime:
        """Pin the same-hash retry's timestamp; fresh wall clock otherwise."""
        return retry_cand[2] if retry_cand is not None else datetime.now(UTC)

    @staticmethod
    def _attach_block_delta_journal(session: Session | None, chain_id: str, next_height: int) -> None:
        """Journal every mutation this proposal makes so a later fork
        resolution can undo it — the same journal the import path keeps."""
        if session is not None:
            BlockDeltaJournal.attach(session, chain_id, next_height)

    def _commit_block_unless_import_sealed(
        self,
        session: Session,
        block: Block,
        proposer: str,
        interval_seconds: float,
        timestamp: datetime,
        verdict: str,
    ) -> bool:
        """True when the block is already durable — the gates verdict ``sealed``
        (import path won the race, #2166) or the commit path reports the import
        already recorded this exact block."""
        return verdict == "sealed" or (
            self._commit_and_record_block(session, block, proposer, interval_seconds, timestamp) is False
        )

    async def _resolve_round_context(self, session: Session, chain: str) -> tuple | None:
        """Head/slot/proposer resolution ahead of the mempool drain.

        Returns ``(head, next_height, parent_hash, interval_seconds,
        timestamp, proposer, round_number, retry_cand)``, or None when the
        round must abort before any tx is consumed. v0.7.6: the intended
        proposer is determined before draining the mempool or touching
        account state, so a node never consumes transactions, creates
        Transaction records, or mutates balances when it is not this
        validator's turn to propose.
        """
        _t1 = time.time()
        self._propose_phase = "resolve_head"
        resolved = self._resolve_proposal_head(session)
        self._logger.debug("[PROPOSE:%s] phase=resolve_head done %.3fs", chain, time.time() - _t1)
        if resolved is None:
            return None
        head, next_height, parent_hash, interval_seconds = resolved
        retry_cand = self._peek_same_hash_retry(next_height, parent_hash)
        timestamp = self._proposal_timestamp(retry_cand)
        self._attach_block_delta_journal(session, chain, next_height)
        selected = self._select_round_proposer(head, next_height, timestamp)
        if selected is None:
            return None
        proposer, round_number = selected
        if await self._honor_prior_votes(next_height, round_number, proposer):
            return None
        self._propose_phase = "collect_txs"
        return head, next_height, parent_hash, interval_seconds, timestamp, proposer, round_number, retry_cand

    def _abort_post_collect(
        self,
        mempool: Any,
        pending_txs: list[Any],
        rejected_txs: list[tuple[Any, str]],
        mempool_hashes: set[str],
        ledger: Any,
    ) -> bool:
        """Post-collect abort accounting for ``_propose_block`` — always False."""
        ledger.release_hashes((tx.tx_hash for tx in pending_txs), "post_collect_abort")
        _requeue_unsealed_txs(mempool, self._config.chain_id, pending_txs, rejected_txs, mempool_hashes, self._logger)
        return False

    def _abort_apply_invalid(
        self,
        mempool: Any,
        session: Session | None,
        pending_txs: list[Any],
        rejected_txs: list[tuple[Any, str]],
        mempool_hashes: set[str],
        next_height: int,
        timestamp: datetime,
        ledger: Any,
        abort_tag: str,
    ) -> bool:
        """Shared abort accounting for the apply-failed and all-invalid exits
        of ``_propose_block`` — always returns False."""
        self._persist_rejected_txs(session, rejected_txs, next_height, timestamp, commit=True)
        ledger.release_hashes((tx.tx_hash for tx, _ in rejected_txs), "apply_rejected")
        ledger.release_hashes((tx.tx_hash for tx in pending_txs), abort_tag)
        self._evict_mempool_txs(mempool, [tx for tx, _ in rejected_txs])
        _requeue_unsealed_txs(mempool, self._config.chain_id, pending_txs, rejected_txs, mempool_hashes, self._logger)
        return False

    async def _commit_broadcast_and_cleanup(
        self,
        chain: str,
        mempool: Any,
        session: Session,
        block: Block,
        block_hash: str,
        proposer: str,
        interval_seconds: float,
        timestamp: datetime,
        verdict: str,
        next_height: int,
        metadata_dict: dict[str, Any],
        processed_txs: list[Any],
        pending_txs: list[Any],
        rejected_txs: list[tuple[Any, str]],
        mempool_hashes: set[str],
        ledger: Any,
        t0: float,
    ) -> bool:
        """Post-gates commit, broadcast and pool accounting tail of ``_propose_block``."""
        # #1281: the sealed block carries its unlock justification so
        # late validators and auditors can verify the valve release
        # post-hoc. Additive field; absent for ordinary proposals.
        self._attach_unlock_justification(next_height, metadata_dict)
        block.block_metadata = json.dumps(metadata_dict)

        already_sealed = self._commit_block_unless_import_sealed(
            session, block, proposer, interval_seconds, timestamp, verdict
        )
        _t5 = time.time()
        self._propose_phase = "broadcast"
        self._logger.debug("[PROPOSE:%s] phase=broadcast start", chain)
        # #2166: a duplicate of a block the import path already sealed is
        # not re-broadcast; its txs are sealed all the same.
        result = True if already_sealed else await self._broadcast_block(block, processed_txs)
        # #4810: nonce-ahead txs were withheld from ``rejected_txs``
        # by ``_process_proposal_txs`` — they are drained-but-unsealed,
        # so return them to the pool now that the block is durable.
        # The next proposal seals them once the nonce gap fills.
        _requeue_unsealed_after_seal(
            mempool,
            self._config.chain_id,
            pending_txs,
            processed_txs,
            rejected_txs,
            mempool_hashes,
            self._logger,
        )
        self._logger.debug("[PROPOSE:%s] phase=broadcast done %.3fs total=%.3fs", chain, time.time() - _t5, time.time() - t0)
        self._propose_phase = None
        # Commit ack reached: sealed txs' reservations die here; pool
        # rows are swept by reconcile_sealed. Rejected rows are
        # terminal — evict them and release their markers.
        ledger.release_hashes((tx.tx_hash for tx in processed_txs), "sealed")
        ledger.release_hashes((tx.tx_hash for tx, _ in rejected_txs), "apply_rejected")
        ledger.release_hashes((tx.tx_hash for tx in pending_txs), "sealed")
        self._evict_mempool_txs(mempool, [tx for tx, _ in rejected_txs])
        # #4999: the normal commit succeeded — retire the checkpoint
        # captured at the gates. Exact height/hash only: a mismatch
        # means the pending envelope belongs to an earlier round and
        # stays. If the broadcast was interrupted the checkpoint
        # survives deliberately — the next iteration recognizes the
        # durable duplicate (already_sealed) and clears without a
        # second wire copy.
        if result and self._quorum_checkpoint.holds(next_height, block_hash):
            self._quorum_checkpoint.clear(height=next_height, block_hash=block_hash)
        return result

    def _handle_gate_verdict_failure(
        self,
        verdict: str,
        mempool: Any,
        session: Session | None,
        pending_txs: list[Any],
        rejected_txs: list[tuple[Any, str]],
        mempool_hashes: set[str],
        next_height: int,
        timestamp: datetime,
        block_hash: str,
        ledger: Any,
    ) -> bool:
        """Abort/gates_failed accounting for ``_propose_block`` — always returns False."""
        # #4999: an abort AFTER a quorum-checkpointed gate is not
        # an ordinary abort — the envelope is recoverable, the
        # exact rejection effects belong to its future atomic
        # commit, and every drained tx returns to the pool with
        # its outcome unresolved. No standalone rejection
        # persistence, no eviction.
        if verdict == "abort" and self._quorum_checkpoint.holds(next_height, block_hash):
            # the helper rolls the session back best-effort itself
            self._recover_drained_txs_after_exception(
                mempool,
                session,
                pending_txs,
                rejected_txs,
                mempool_hashes,
                next_height,
                timestamp,
                quorum_pending=True,
            )
            return False
        # #4984: the sibling abort branches persist rejection
        # records standalone so they survive the abort; this branch
        # used to evict rejected txs whose only records were the
        # commit=False rows — rolled back with the session — leaving
        # a metric increment and a mempool eviction as the entire
        # trace (observed live: nonce_gap_unfilled on drill2).
        self._persist_rejections_after_abort(session, rejected_txs, next_height, timestamp)
        ledger.release_hashes((tx.tx_hash for tx, _ in rejected_txs), "apply_rejected")
        ledger.release_hashes((tx.tx_hash for tx in pending_txs), "gate_abort")
        self._evict_mempool_txs(mempool, [tx for tx, _ in rejected_txs])
        _requeue_unsealed_txs(mempool, self._config.chain_id, pending_txs, rejected_txs, mempool_hashes, self._logger)
        return False

    def _recover_drained_txs_after_exception(
        self,
        mempool: Any,
        session: Session | None,
        pending_txs: list[Any],
        rejected_txs: list[tuple[Any, str]],
        mempool_hashes: set[str],
        next_height: int,
        timestamp: datetime,
        *,
        quorum_pending: bool = False,
    ) -> None:
        """Best-effort accounting for drained txs when a proposal raises (#4985).

        Runs inside the ``except BaseException`` boundary of ``_propose_block``:
        persists decided rejections standalone, then returns the unsealed
        remainder to the pool. Every step is internally guarded — this must
        never divert or mask the propagating exception. Reservation release
        stays with the caller's ``finally`` (``release_leftovers``).

        ``quorum_pending`` (#4999): a checkpointed quorum commit owns the
        canonical outcome for this drain. The session is rolled back
        best-effort, NO standalone rejection rows are written (the exact
        rejection effects commit atomically with the recovered block or not
        at all), and every mempool-sourced drain returns to the pool —
        including apply-rejected txs, whose terminal rows a future
        independent canonical block would otherwise contradict.
        """
        if quorum_pending:
            if session is not None:
                try:
                    session.rollback()  # ratchet: unawaited-async — sqlmodel Session.rollback is sync
                except Exception as exc:  # noqa: BLE001
                    self._logger.warning("[PROPOSE] quorum-pending rollback failed: %s", exc)
        else:
            self._persist_rejections_after_abort(session, rejected_txs, next_height, timestamp)
        try:
            _requeue_unsealed_txs(
                mempool,
                self._config.chain_id,
                pending_txs,
                [] if quorum_pending else rejected_txs,
                mempool_hashes,
                self._logger,
                when="proposal exception",
            )
        except Exception as exc:  # noqa: BLE001
            self._logger.warning("[PROPOSE] exception-path requeue failed: %s", exc)

    def _persist_rejections_after_abort(
        self,
        session: Session | None,
        rejected_txs: list[tuple[Any, str]],
        next_height: int,
        timestamp: datetime,
    ) -> None:
        """Persist apply-rejected txs standalone after an abort (#4984/#4985).

        The ``commit=False`` rows written pre-gates join the block transaction
        and roll back with it; every non-sealing exit must re-persist with
        ``commit=True`` or the rejection leaves only a metric increment and a
        mempool eviction as its trace. ``session.rollback()`` runs first:
        with ``proposer_release_write_lock_during_gates`` off the session
        still carries the applied state, and a bare commit would persist an
        unsealed state transition. Never raises — failures are logged.
        """
        if session is None or not rejected_txs:
            return
        try:
            session.rollback()  # ratchet: unawaited-async — sqlmodel Session.rollback is sync
            self._persist_rejected_txs(session, rejected_txs, next_height, timestamp, commit=True)
        except Exception as exc:  # noqa: BLE001
            self._logger.warning("[PROPOSE] rejected-tx persist after abort failed: %s", exc)

    def _reservation_owner_for(self, proposer: str) -> str:
        """Reservation owner id when the P2 flag is armed, else "" (drain path)."""
        if not settings.mempool_reservation_enabled:
            return ""
        return self._reservation_owner_id(proposer)

    def _reservation_owner_id(self, proposer: str) -> str:
        """#1300 owner identity ``proposer:boot_uuid`` — stable for the life of
        this process so a restart never inherits or clears markers."""
        boot = getattr(self, "_reservation_boot_id", None)
        if boot is None:
            from uuid import uuid4

            boot = settings.p2p_node_id or uuid4().hex
            self._reservation_boot_id = boot
        return f"{proposer}:{boot}"

    @property
    def pbft_consensus(self) -> PBFTConsensus | None:
        """Return the PBFT consensus instance for this proposer, if any."""
        return self._pbft_consensus


from .poa_ops import _OpsMixin
from .poa_gate_release import _GateReleaseMixin
from .poa_proposal_gates import _ProposalGatesMixin
from .poa_tx_pipeline import _TxPipelineMixin
from .poa_attest import _AttestMixin
from .poa_commit import _CommitMixin
from .poa_journal import _JournalMixin
from .poa_lifecycle import _LifecycleMixin


#: #5247: builder capacity proven by test_block_savepoint_depth_5247 at the
#: node's own recursion limit — the full builder seals a block carrying this
#: many pooled transactions. Post-fix the savepoint chain is flat, so capacity
#: is time/memory-bound rather than recursion-bound, but anything above the
#: proven number is unverified: the proposer warns at startup rather than
#: silently accepting a setting it cannot honor.
PROVEN_BUILDER_TX_CAPACITY = 500


class PoAProposer(
    _GateReleaseMixin,
    _ProposalGatesMixin,
    _TxPipelineMixin,
    _OpsMixin,
    _LifecycleMixin,
    _AttestMixin,
    _JournalMixin,
    _CommitMixin,
):
    """Proof-of-Authority block proposer.

    Responsible for periodically proposing blocks if this node is configured as a proposer.
    In the real implementation, this would involve checking the mempool, validating transactions,
    and signing the block.
    """
