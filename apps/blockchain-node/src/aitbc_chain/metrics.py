from __future__ import annotations

import re

from prometheus_client import Counter, Gauge, Histogram

from aitbc.crypto.signature_recovery import canonical_address

# Block Processing Metrics
block_processing_duration = Histogram(
    "blockchain_block_processing_duration_seconds", "Time to process a block", buckets=[0.1, 0.5, 1.0, 2.0, 5.0, 10.0]
)

block_height = Gauge("blockchain_block_height", "Current blockchain height")

block_validation_duration = Histogram(
    "blockchain_block_validation_duration_seconds", "Time to validate a block", buckets=[0.01, 0.05, 0.1, 0.5, 1.0]
)

block_propagation_duration = Histogram(
    "blockchain_block_propagation_duration_seconds", "Time to propagate block to peers", buckets=[0.1, 0.5, 1.0, 2.0, 5.0]
)

# Transaction Metrics
transaction_processing_duration = Histogram(
    "blockchain_transaction_processing_duration_seconds",
    "Time to process a transaction",
    buckets=[0.001, 0.005, 0.01, 0.05, 0.1],
)

transactions_total = Counter("blockchain_transactions_total", "Total number of transactions processed", ["status"])

# Sync Metrics
sync_duration = Histogram("blockchain_sync_duration_seconds", "Time to sync blockchain", buckets=[1.0, 5.0, 10.0, 30.0, 60.0])

# #1276: per-phase timing inside import_block/_append_block so slow imports
# (>5s outliers on node1) can be attributed to a phase — signature
# validation, db health check, block lookup, tx apply, or commit.
sync_import_phase_seconds = Histogram(
    "blockchain_sync_import_phase_seconds",
    "Time spent in each phase of a block import",
    labelnames=["phase"],
    buckets=[0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 2.0, 5.0, 10.0],
)

sync_blocks_imported = Counter("blockchain_sync_blocks_imported_total", "Total number of blocks imported during sync")

sync_lag_blocks = Gauge(
    "blockchain_sync_lag_blocks",
    "Difference between the highest known remote block and the local head",
    ["chain_id"],
)

sync_peer_reachable = Gauge(
    "blockchain_sync_peer_reachable",
    "Whether the configured sync peer answered the head-height probe on the last tick (1) or not (0)",
    ["chain_id"],
)

sync_failures_total = Counter(
    "blockchain_sync_failures_total",
    "Total number of failed sync attempts",
    ["chain_id", "reason"],
)

# RPC Metrics
rpc_request_duration = Histogram(
    "blockchain_rpc_request_duration_seconds", "RPC request duration", buckets=[0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0]
)

rpc_requests_total = Counter("blockchain_rpc_requests_total", "Total RPC requests", ["method", "status"])

# PoA Broadcast / Subscriber Metrics
poa_valid_subscribers = Gauge(
    "blockchain_poa_valid_subscribers",
    "Number of valid subscribers when a block is broadcast",
    ["chain_id"],
)

poa_broadcast_skipped_total = Counter(
    "blockchain_poa_broadcast_skipped_total",
    "Block broadcasts that failed to publish to the local gossip bus",
    ["chain_id"],
)


def preinitialise_broadcast_skip_series() -> None:
    """#4457: materialise the ``chain_id`` children at 0 at startup.

    ``prometheus_client`` only creates a labelled child on first
    ``.labels()`` — a counter born at 1 on its first event is invisible
    to ``increase`` (Prometheus cannot count a series' first sample), so
    the first skipped broadcast per chain would never alert. The label
    domain is the configured chain set, known at startup; call from the
    app lifespan once settings are loaded.
    """
    from .chain_isolation_metrics import known_chain_ids  # lazy: keeps metrics light

    for chain_id in sorted(known_chain_ids()):
        poa_broadcast_skipped_total.labels(chain_id=chain_id)


# Mempool Metrics
mempool_pending_count = Gauge(
    "blockchain_mempool_pending_count",
    "Number of pending transactions in the mempool",
    ["chain_id"],
)

mempool_pending_size_bytes = Gauge(
    "blockchain_mempool_pending_size_bytes",
    "Total byte size of pending transactions in the mempool",
    ["chain_id"],
)

mempool_tx_added_total = Counter(
    "blockchain_mempool_tx_added_total",
    "Transactions added to the mempool",
    ["chain_id"],
)

mempool_tx_drained_total = Counter(
    "blockchain_mempool_tx_drained_total",
    "Transactions drained from the mempool for a block",
    ["chain_id"],
)

mempool_tx_evicted_total = Counter(
    "blockchain_mempool_tx_evicted_total",
    "Transactions evicted from the mempool",
    ["chain_id"],
)

# #1300 P2-v2.4: reservation lifecycle observability.
mempool_reservation_release_total = Counter(
    "blockchain_mempool_reservation_release_total",
    "Mempool reservations released",
    ["chain_id", "reason"],
)

mempool_reconcile_lag_seconds = Gauge(
    "blockchain_mempool_reconcile_lag_seconds",
    "Age of the oldest sealed-but-still-pooled transaction",
    ["chain_id"],
)

# Subscription / Gossip Metrics
subscription_reconnects_total = Counter(
    "blockchain_subscription_reconnects_total",
    "Total subscription reconnect attempts",
    ["chain_id", "topic"],
)

subscription_messages_received_total = Counter(
    "blockchain_subscription_messages_received_total",
    "Total messages received on subscriptions",
    ["chain_id", "topic"],
)

# Gossip WebSocket Auth / Rate-Limit Metrics
gossip_auth_rejected_total = Counter(
    "blockchain_gossip_auth_rejected_total",
    "Total gossip websocket auth failures",
    ["reason"],
)
gossip_auth_accepted_total = Counter(
    "blockchain_gossip_auth_accepted_total",
    "Total gossip websocket auth successes",
    ["address"],
)
gossip_rate_limited_total = Counter(
    "blockchain_gossip_rate_limited_total",
    "Total gossip websocket rate-limited messages",
    ["reason"],
)
gossip_oversized_message_total = Counter(
    "blockchain_gossip_oversized_message_total",
    "Total gossip websocket messages exceeding max size",
)
gossip_messages_published_total = Counter(
    "blockchain_gossip_messages_published_total",
    "Total messages published through the public gossip websocket",
    ["topic"],
)
# Per-chain view of gossip websocket refusals (#1257, #1159 design v2 G5).
# Every label set is bounded: ``chain`` is a served chain id or the literal
# "unknown" (an unserved/missing chain is never echoed back as a label),
# ``topic_class`` is one of public|blocks|pbft|consensus|other, ``reason`` is
# one of GOSSIP_REJECT_REASONS.
GOSSIP_REJECT_REASONS = (
    "unknown_chain",
    "cross_chain_topic",
    "no_backend",
    "conn_cap",
    "conn_cap_total",
    "rate",
    "rate_total",
    "auth",
    "chain_membership_unconfigured",
)
gossip_ws_rejected_total = Counter(
    "blockchain_gossip_ws_rejected_total",
    "Gossip websocket refusals by served chain, topic class and reason",
    ["chain", "topic_class", "reason"],
)
# #1259 (D2 option P): connections to a connectable NON-default chain whose
# validator membership is not configured separately (the process-global set
# would be consulted). Read this before flipping
# GOSSIP_AUTH_REQUIRE_CHAIN_MEMBERSHIP; ``chain`` is a bounded label.
gossip_auth_membership_unconfigured_total = Counter(
    "gossip_auth_membership_unconfigured_total",
    "Gossip connections to a non-default chain relying on the process-global validator set",
    ["chain"],
)
gossip_ws_open_connections = Gauge(
    "blockchain_gossip_ws_open_connections",
    "Currently open gossip websocket connections per served chain",
    ["chain"],
)
gossip_tx_rejected_total = Counter(
    "blockchain_gossip_tx_rejected_total",
    "Total gossip-delivered transactions rejected at mempool ingest",
    ["reason"],
)

# #3804: per-validator PBFT participation. A validator that is up, scraping
# and heartbeating but no longer voting used to be invisible until quorum
# loss — during the bc-2 incident the fleet ran 3/4 with zero per-validator
# signal. Each vote is counted once per node: remote votes where intake
# accepts them, the local validator's own votes where gossip publishes them
# (_send_to_validator only runs with a live backend, so gossip-less test and
# simulation paths cannot inflate the series). ``validator`` is the EIP-55
# canonical address; ``phase`` is the PBFTMessageType value
# (pre_prepare|prepare|commit). Series appear on first vote — an absent
# series is itself the silence signal the alert keys on.
pbft_votes_total = Counter(
    "blockchain_pbft_votes_total",
    "PBFT votes per chain, validator and phase — accepted from gossip or locally published",
    ["chain", "validator", "phase"],
)


def record_pbft_vote(chain_id: str, sender: str, phase: str) -> None:
    """Increment ``pbft_votes_total`` for one consensus vote.

    ``sender`` is normalized to the EIP-55 form the consensus set and the
    gossip wire use, so checksummed and lowercase spellings of one
    validator cannot split into two series.
    """
    pbft_votes_total.labels(chain=str(chain_id), validator=canonical_address(str(sender)), phase=str(phase)).inc()


# OLDFORM-COUNTER-1: who still signs old-form (unguarded) lock bodies.
# Counted only after the signature verifies, so unauthenticated traffic
# cannot inflate the "live old-form signer" reading. Process-local to the
# rpc worker — resets on an rpc restart and is per host.
replay_guard_requests_total = Counter(
    "blockchain_replay_guard_requests_total",
    "Replay-guarded lock requests by endpoint and body form (process-local; resets on rpc restart)",
    ["endpoint", "form"],
)

# Liveness, as opposed to the counters above. An auth counter only says a peer
# authenticated at some point since this process started; it stays high after
# the peer drops and reads zero for a healthy peer just after an RPC restart.
# These gauges say what is connected right now.
gossip_open_connections = Gauge(
    "blockchain_gossip_open_connections",
    "Currently open gossip websocket connections",
)

gossip_authenticated_connections = Gauge(
    "blockchain_gossip_authenticated_connections",
    "Currently open gossip websocket connections per authenticated validator address",
    ["address"],
)

# Bridge / Escrow Metrics
bridge_pending_transfers = Gauge(
    "blockchain_bridge_pending_transfers",
    "Number of pending cross-chain bridge transfers",
    ["chain_id"],
)

bridge_total_locked_amount = Gauge(
    "blockchain_bridge_total_locked_amount",
    "Total amount locked in bridge escrow (smallest unit integer value, not a float)",
    ["chain_id", "token"],
)

bridge_release_enabled = Gauge(
    "blockchain_bridge_release_enabled",
    "Whether bridge release is enabled (1 = enabled, 0 = disabled)",
    ["chain_id"],
)

bridge_initialized = Gauge(
    "blockchain_bridge_initialized",
    "Whether the bridge is initialized (1 = yes, 0 = no)",
    ["chain_id"],
)

# v11: ESCROW_FEE_SWEEP legs follow a job's final settlement leg. The release
# stays authoritative — a failed sweep is counted here, never rolled back.
escrow_fee_sweep_total = Counter(
    "blockchain_escrow_fee_sweep_total",
    "ESCROW_FEE_SWEEP submission attempts after a job's final settlement leg",
    ["result"],
)

# Periodic fee-residue pass (Task A4): one tick of the sealed-legs sweeper.
# Results: submitted, dry_run, deferred_custody, deferred_unproven,
# deferred_unproven_baseline (#2604 recorded dispositions — excluded from the
# UnprovenRows alerts), deferred_pending, deferred_grace, skipped_floor, error.
escrow_fee_sweep_pass_total = Counter(
    "blockchain_escrow_fee_sweep_pass_total",
    "Periodic escrow fee-residue pass outcomes by result",
    ["result"],
)

# Periodic owed-change pass (Task A6/F1b): pays buyer change deferred by the
# release route, derived from sealed chain legs only. deferred_unproven_baseline
# (#2604) counts recorded dispositions excluded from the UnprovenRows alerts.
escrow_change_pass_total = Counter(
    "blockchain_escrow_change_pass_total",
    "Periodic escrow owed-change pass outcomes by result",
    ["result"],
)

# Periodic orphan tx-only lock refund pass (#2380): refunds full locks for
# sw_job_* escrows that have no job row, no escrow row, and no settlement
# leg — the class the EscrowOpenTxOnlyLock alert watches.
escrow_orphan_refund_pass_total = Counter(
    "blockchain_escrow_orphan_refund_pass_total",
    "Periodic orphan tx-only escrow lock refund pass outcomes by result",
    ["result"],
)

# Phantom-lock void pass (#2390): escrow rows locked against a lock tx that
# never sealed are marked void once the hash resolves nowhere.
escrow_phantom_void_pass_total = Counter(
    "blockchain_escrow_phantom_void_pass_total",
    "Periodic phantom-lock escrow void pass outcomes by result",
    ["result"],
)

# Settlement-signing gate refusals (Task A10/A13): a wrong-routed escrow caller
# otherwise surfaces only in node logs. Label op: create, refund, release.
escrow_settlement_refused_total = Counter(
    "blockchain_escrow_settlement_refused_total",
    "Escrow settlement ops refused because this node cannot sign settlement",
    ["op"],
)
# Pre-instantiate every op child at 0: a child first created by a refusal
# would appear at value 1 with no prior sample, and increase() over such a
# series is 0 — the first refusal would be invisible to the
# EscrowSettlementRefusedOn* alerts until a second one landed.
for _refused_op in ("create", "refund", "release"):
    escrow_settlement_refused_total.labels(op=_refused_op)

# Legacy MetricsRegistry for backward compatibility
import logging  # noqa: E402
import os  # noqa: E402
from dataclasses import dataclass  # noqa: E402
from threading import Lock  # noqa: E402

_logger = logging.getLogger(__name__)

# MEM-METRICS-DYNKEYS-1 (#3824): the registry keys series by plain metric
# name and many call sites build dynamic f-string names embedding suffixes
# (chain ids, proposer ids, reason tokens). Every key used to be permanent,
# so any future user-controlled suffix would be an unbounded memory leak.
# The registry therefore caps the number of distinct keys per kind. The
# tree carries ~257 static literal names plus 25 bounded dynamic families
# (grep ``metrics_registry\.(increment|set_gauge|observe)\(``), so the
# default of 10000 per kind is far above any legitimate cardinality and
# only pathological growth ever hits it. Keys beyond the cap are DROPPED —
# never merged into another series — so no legitimate series can be
# corrupted; drops are observable via a once-logged warning per kind and
# the ``metrics_registry_keys_dropped_total`` series in render_prometheus
# (emitted only when drops occurred, so healthy output is unchanged).
DEFAULT_MAX_KEYS = 10000
MAX_KEYS_ENV = "AITBC_METRICS_REGISTRY_MAX_KEYS"

DROPPED_KEYS_METRIC = "metrics_registry_keys_dropped_total"


def _max_keys_from_env() -> int:
    raw = os.environ.get(MAX_KEYS_ENV, "")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_MAX_KEYS
    return value if value > 0 else DEFAULT_MAX_KEYS


@dataclass
class MetricValue:
    name: str
    value: float


class MetricsRegistry:
    """Bounded legacy metrics registry.

    Distinct keys per kind (counters, gauges, summaries) are capped at
    ``max_keys`` (default: ``AITBC_METRICS_REGISTRY_MAX_KEYS`` env or
    10000). New keys beyond the cap are dropped — never folded into an
    existing series — with a once-logged warning per kind; updates to
    already-registered keys always apply. ``reset()`` clears the drop
    state along with all series.
    """

    def __init__(self, max_keys: int | None = None) -> None:
        self._counters: dict[str, float] = {}
        self._gauges: dict[str, float] = {}
        self._summaries: dict[str, tuple[float, float]] = {}
        self._max_keys = max_keys if max_keys is not None else _max_keys_from_env()
        self._dropped_keys = 0.0
        self._warned_kinds: set[str] = set()
        self._lock = Lock()

    @property
    def max_keys(self) -> int:
        return self._max_keys

    def _drop(self, kind: str, name: str) -> None:
        """Record a dropped key. Caller must hold the lock."""
        self._dropped_keys += 1.0
        if kind not in self._warned_kinds:
            self._warned_kinds.add(kind)
            _logger.warning(
                "metrics registry %s key cap (%d) reached — dropped new series %r; "
                "further %s drops are counted in %s but not logged",
                kind,
                self._max_keys,
                name,
                kind,
                DROPPED_KEYS_METRIC,
            )

    # not-money: a metrics counter increment, in the same units as the counter
    def increment(self, name: str, amount: float = 1.0) -> None:
        with self._lock:
            if name in self._counters:
                self._counters[name] += amount
            elif len(self._counters) < self._max_keys:
                self._counters[name] = amount
            else:
                self._drop("counter", name)

    def set_gauge(self, name: str, value: float) -> None:
        with self._lock:
            if name in self._gauges or len(self._gauges) < self._max_keys:
                self._gauges[name] = value
            else:
                self._drop("gauge", name)

    def observe(self, name: str, value: float) -> None:
        with self._lock:
            if name in self._summaries:
                count, total = self._summaries[name]
                self._summaries[name] = (count + 1.0, total + value)
            elif len(self._summaries) < self._max_keys:
                self._summaries[name] = (1.0, value)
            else:
                self._drop("summary", name)

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()
            self._gauges.clear()
            self._summaries.clear()
            self._dropped_keys = 0.0
            self._warned_kinds.clear()

    def _sanitize_name(self, name: str) -> str:
        """Make a metric name valid for the Prometheus text format."""
        sanitized = re.sub(r"[^a-zA-Z0-9_:]", "_", name).strip("_")
        if sanitized and sanitized[0].isdigit():
            sanitized = "m_" + sanitized
        return sanitized or "invalid_metric_name"

    def render_prometheus(self) -> str:
        with self._lock:
            lines: list[str] = []
            for name, value in sorted(self._counters.items()):
                safe = self._sanitize_name(name)
                lines.append(f"# TYPE {safe} counter")
                lines.append(f"{safe} {value}")
            for name, value in sorted(self._gauges.items()):
                safe = self._sanitize_name(name)
                lines.append(f"# TYPE {safe} gauge")
                lines.append(f"{safe} {value}")
            for name, (count, total) in sorted(self._summaries.items()):
                safe = self._sanitize_name(name)
                lines.append(f"# TYPE {safe} summary")
                lines.append(f"{safe}_count {count}")
                lines.append(f"{safe}_sum {total}")
            if self._dropped_keys:
                lines.append(f"# TYPE {DROPPED_KEYS_METRIC} counter")
                lines.append(f"{DROPPED_KEYS_METRIC} {self._dropped_keys}")
            return "\n".join(lines) + "\n"


metrics_registry = MetricsRegistry()

# Alert-path series must exist from process start: Prometheus treats the
# first sample of a new series as the baseline, so a counter that only
# appears when it fires (increase() over it) never alerts on that event —
# and a rule-referenced series no scrape target exposes fails the
# dead-rule check at boot (#4803). ``preinitialise_alert_path_series``
# materialises counters at 0 and gauges at their healthy default; tests
# call it on a fresh registry so pins do not depend on module-singleton
# state surviving earlier tests' reset() calls.
ALERT_PATH_COUNTERS = (
    "sync_fork_reorg_unsafe_total",
    "sync_fork_reorg_undone_total",
    "sync_fork_orphaned_tx_lost_total",
    "sync_fork_domain_rows_orphaned_total",
    "sync_reorgs_total",
    "sync_divergence_rejected_total",
    # #4803: ChainDivergenceSeen reads increase(sync_divergence_detected_total[15m])
    # and ChainDiverged reads sync_diverged == 1 — divergence is a rare event
    # on a healthy fleet, so both series were absent from /metrics on every
    # node nearly all the time: a structural dead-rule false positive.
    "sync_divergence_detected_total",
    "block_version_stamp_mismatch_total",
    # #4459: exhaustion flips the record to 'failed', dropping it off the
    # confirmed-unsealed gauge — this counter is its only alert surface, so
    # it must exist from process start or the first event cannot fire.
    "bridge_finalizer_release_redrive_exhausted_total",
    # #4474: same lazy-counter class — BridgeFinalizerRefundedSourceRow's
    # increase()[15m] reads dead on every node until the first refunded
    # source row, so the series must exist from process start.
    "bridge_finalizer_refunded_source_row_total",
    # #4659/#4709: abort-requeue double-failure counter feeds the
    # MempoolRequeuePersistFailed increase()[10m] alert — same lazy-counter
    # class, the series must exist from process start or the first (and
    # possibly only) silent-loss event cannot fire it.
    "mempool_requeue_persist_failed_total",
    # #5258: ConsensusStateLoadFailed reads increase()[10m] on the consensus
    # state-row load failure — a validator that stopped voting after a failed
    # load consumes the whole voting reserve in silence. The failure is rare
    # (it has never fired on the fleet), so the lazy series never exists and
    # the done-when proof "the metric arrives from all four validators" is
    # impossible without the zero series.
    "consensus_state_load_failed_total",
)
ALERT_PATH_GAUGES = ("sync_diverged",)


def preinitialise_alert_path_series(registry: MetricsRegistry) -> None:
    """Materialise alert-path counters at 0 and gauges at their healthy value."""
    for name in ALERT_PATH_COUNTERS:
        registry.increment(name, 0.0)
    for name in ALERT_PATH_GAUGES:
        registry.set_gauge(name, 0.0)


preinitialise_alert_path_series(metrics_registry)

# Gossip auth rollout (#1255, #1159 design v2): signatures accepted ONLY via the
# legacy chain-less scope fallback. Sign-on fleet-wide, then wait for this to
# stay at 0 (>= 24 h) before flipping GOSSIP_AUTH_REQUIRE_CHAIN_SCOPE.
gossip_auth_legacy_scope_accepted_total = Counter(
    "gossip_auth_legacy_scope_accepted_total",
    "Gossip auth signatures accepted via the legacy chain-less scope fallback",
)
