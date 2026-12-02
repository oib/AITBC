"""MEM-METRICS-CHAINID-1 (#3906): chain-id metric labels must be bounded.

Chain labels used to take raw caller/DB strings — an attacker-controlled
``chain_id`` on /bridge/* or in a tx payload minted a new Prometheus series
per request (cardinality explosion). These pins lock the bounding:

- ``metric_chain_label`` passes configured chains (``supported_chains`` ∪
  ``bridge_supported_chains`` ∪ ``chain_id``) through and collapses
  everything else to ``"other"``;
- the chain-isolation recorders bucket ``actual_chain``/``source_chain``/
  ``target_chain`` internally, so every call site is covered;
- ``_update_bridge_metrics`` buckets DB-derived chain ids before they reach
  the bridge gauges;
- ``/bridge/ledger/register`` rejects chain ids outside the configured sets
  once ``bridge_supported_chains`` is configured (permissive when unset).
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from aitbc_chain.chain_isolation_metrics import (
    bridge_request_chain_mismatches,
    chain_id_validation_failures,
    cross_chain_transaction_attempts,
    metric_chain_label,
    record_bridge_request_chain_mismatch,
    record_chain_id_validation_failure,
    record_cross_chain_transaction_attempt,
)
from aitbc_chain.config import settings
from aitbc_chain.rpc.bridge import _update_bridge_metrics
from aitbc_chain.rpc.routers.bridge_ledger import (
    LedgerRegisterRequest,
    _validate_ledger_chain_id,
    ledger_register_route,
)


def test_metric_chain_label_passes_configured_chain() -> None:
    # conftest sets chain_id="bc-2.test"; supported_chains carries the test ids.
    assert metric_chain_label("bc-2.test") == "bc-2.test"
    assert metric_chain_label("chain-a") == "chain-a"


def test_metric_chain_label_buckets_unknown() -> None:
    assert metric_chain_label("attacker-controlled-chain-id") == "other"
    assert metric_chain_label("") == "other"
    assert metric_chain_label("x" * 5000) == "other"


def test_metric_chain_label_includes_bridge_peers(monkeypatch) -> None:
    monkeypatch.setattr(settings, "bridge_supported_chains", "peer-chain-x, peer-chain-y")
    assert metric_chain_label("peer-chain-x") == "peer-chain-x"
    assert metric_chain_label("peer-chain-y") == "peer-chain-y"
    assert metric_chain_label("not-a-peer") == "other"


def test_chain_id_validation_failure_buckets_actual_chain() -> None:
    raw = "flood-me-3906"
    record_chain_id_validation_failure(expected_chain="bc-2.test", actual_chain=raw, node="pin")
    bucketed = chain_id_validation_failures.labels(expected_chain="bc-2.test", actual_chain="other", node="pin")._value.get()
    assert bucketed >= 1.0
    # The raw attacker string must never become a label value.
    raw_series = chain_id_validation_failures.labels(expected_chain="bc-2.test", actual_chain=raw, node="pin")._value.get()
    assert raw_series == 0.0


def test_cross_chain_attempt_buckets_source_and_target() -> None:
    record_cross_chain_transaction_attempt(source_chain="evil-src", target_chain="evil-dst", node="pin")
    assert cross_chain_transaction_attempts.labels(source_chain="other", target_chain="other", node="pin")._value.get() >= 1.0


def test_bridge_request_mismatch_buckets_chains() -> None:
    record_bridge_request_chain_mismatch(source_chain="evil-src", target_chain="bc-2.test", node="pin")
    assert (
        bridge_request_chain_mismatches.labels(source_chain="other", target_chain="bc-2.test", node="pin")._value.get() >= 1.0
    )


class _StubTransfer:
    def __init__(self, source_chain: str) -> None:
        self.source_chain = source_chain


class _StubBridge:
    def list_pending_transfers(self):
        return [_StubTransfer("bc-2.test"), _StubTransfer("attacker-chain-1"), _StubTransfer("attacker-chain-2")]

    def get_bridge_balance(self):
        return {"bc-2.test": 5, "attacker-chain-3": 7}


def test_update_bridge_metrics_buckets_db_chain_ids() -> None:
    from aitbc_chain.metrics import bridge_pending_transfers, bridge_total_locked_amount

    _update_bridge_metrics(_StubBridge())

    # Known chain keeps its own series; every attacker id aggregates into "other".
    assert bridge_pending_transfers.labels(chain_id="bc-2.test")._value.get() == 1.0
    assert bridge_pending_transfers.labels(chain_id="other")._value.get() == 2.0
    assert bridge_total_locked_amount.labels(chain_id="bc-2.test", token="default")._value.get() == 5.0
    assert bridge_total_locked_amount.labels(chain_id="other", token="default")._value.get() == 7.0
    # No series may exist under the raw attacker strings.
    assert bridge_pending_transfers.labels(chain_id="attacker-chain-1")._value.get() == 0.0
    assert bridge_total_locked_amount.labels(chain_id="attacker-chain-3", token="default")._value.get() == 0.0


def test_ledger_chain_validation_permissive_when_unconfigured(monkeypatch) -> None:
    monkeypatch.setattr(settings, "bridge_supported_chains", "")
    _validate_ledger_chain_id("anything-at-all", "source_chain")  # no raise


def test_ledger_chain_validation_rejects_unknown_when_configured(monkeypatch) -> None:
    monkeypatch.setattr(settings, "bridge_supported_chains", "peer-chain-x")
    _validate_ledger_chain_id("peer-chain-x", "source_chain")  # peer ok
    _validate_ledger_chain_id("bc-2.test", "target_chain")  # local ok
    with pytest.raises(HTTPException) as exc:
        _validate_ledger_chain_id("attacker-chain", "source_chain")
    assert exc.value.status_code == 400


def test_ledger_register_route_rejects_bad_chain_before_db(monkeypatch) -> None:
    """Route-level: the 400 fires before session_scope is touched."""
    monkeypatch.setattr(settings, "bridge_supported_chains", "peer-chain-x")
    body = LedgerRegisterRequest(
        transfer_id="0xabc",
        source_chain="attacker-chain",
        target_chain="bc-2.test",
        sender="0xS",
        recipient="0xR",
        amount=1,
        asset="native",
        status="pending",
        source_tx_hash="0xabc",
    )
    with pytest.raises(HTTPException) as exc:
        ledger_register_route(None, body)
    assert exc.value.status_code == 400
