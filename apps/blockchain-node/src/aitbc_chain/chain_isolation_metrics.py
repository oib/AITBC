"""
Chain Isolation Metrics for Prometheus
Metrics for monitoring chain isolation violations and cross-chain transaction attempts
"""

from prometheus_client import Counter, Histogram

# Counters for chain isolation violations
chain_isolation_violations_total = Counter(
    "chain_isolation_violations_total",
    "Total number of chain isolation violations detected",
    ["violation_type", "node"],
)

cross_chain_transaction_attempts = Counter(
    "cross_chain_transaction_attempts_total",
    "Total number of cross-chain transaction attempts",
    ["source_chain", "target_chain", "node"],
)

chain_id_validation_failures = Counter(
    "chain_id_validation_failures_total",
    "Total number of chain_id validation failures",
    ["expected_chain", "actual_chain", "node"],
)

bridge_request_chain_mismatches = Counter(
    "bridge_request_chain_mismatches_total",
    "Total number of bridge requests with chain mismatches",
    ["source_chain", "target_chain", "node"],
)

# Histogram for transaction validation time
transaction_validation_duration = Histogram(
    "transaction_validation_duration_seconds",
    "Time spent validating transactions",
    ["chain_id"],
)


def known_chain_ids() -> frozenset[str]:
    """Chain ids this node knows: locally served chains + configured bridge peers.

    ``supported_chains`` covers chains this node produces; ``bridge_supported_chains``
    covers the peer universe the shared ledger/bridge serves — a transfer's
    ``source_chain`` is legitimately a peer chain the node does not produce.
    Read per call so config reloads are honored; the sets are tiny.
    """
    from .config import settings  # lazy: config is heavy; metrics module stays light

    chains = {c.strip() for c in (settings.supported_chains or "").split(",") if c.strip()}
    chains.update(c.strip() for c in (getattr(settings, "bridge_supported_chains", "") or "").split(",") if c.strip())
    if settings.chain_id:
        chains.add(settings.chain_id)
    return frozenset(chains)


def metric_chain_label(chain_id: str) -> str:
    """Bound a chain-id metric label to configured chains; ``"other"`` otherwise.

    MEM-METRICS-CHAINID-1 (#3906): chain labels used to take raw caller/DB
    strings — an attacker-controlled ``chain_id`` on /bridge/* or in a tx
    payload minted a new Prometheus series per request. Everything outside
    the configured chain sets collapses to ``"other"``.
    """
    return chain_id if chain_id in known_chain_ids() else "other"


def record_chain_isolation_violation(violation_type: str, node: str = "unknown") -> None:
    """Record a chain isolation violation"""
    chain_isolation_violations_total.labels(violation_type=violation_type, node=node).inc()


def record_cross_chain_transaction_attempt(source_chain: str, target_chain: str, node: str = "unknown") -> None:
    """Record a cross-chain transaction attempt"""
    cross_chain_transaction_attempts.labels(
        source_chain=metric_chain_label(source_chain),
        target_chain=metric_chain_label(target_chain),
        node=node,
    ).inc()


def record_chain_id_validation_failure(expected_chain: str, actual_chain: str, node: str = "unknown") -> None:
    """Record a chain_id validation failure"""
    chain_id_validation_failures.labels(
        expected_chain=expected_chain, actual_chain=metric_chain_label(actual_chain), node=node
    ).inc()


def record_bridge_request_chain_mismatch(source_chain: str, target_chain: str, node: str = "unknown") -> None:
    """Record a bridge request chain mismatch"""
    bridge_request_chain_mismatches.labels(
        source_chain=metric_chain_label(source_chain),
        target_chain=metric_chain_label(target_chain),
        node=node,
    ).inc()
