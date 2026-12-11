"""#4425 pins: mempool probes must hit ``/rpc/mempool`` sender-scoped.

AUDIT-SWE-MEMPOOL-PROBE-ROOT-PATH-404-1: the grant, bond-slash and faucet
probes called ``<rpc>/mempool`` — a path the node does not route (404), so
every pending-aware nonce and in-flight check silently degraded. The fix
moves them to ``/rpc/mempool`` with ``sender=`` scoping and full-window =
"cannot tell" semantics (the ``stuck_escrow_sweeper`` convention): a page
that fills the limit cannot prove absence.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from coordinator_api.contexts.governance.services.grant_payout import (
    GrantPayoutAmbiguousSubmit,
    GrantPayoutService,
)
from coordinator_api.contexts.market.services.bond_slashing import BondSlashingService

TREASURY = "0x" + "cd" * 20
SIGNER = "0x" + "ab" * 20

_REPO_ROOT = Path(__file__).resolve().parents[3]
_PROBE_FILES = [
    _REPO_ROOT / "aitbc/crypto/transaction_service.py",
    _REPO_ROOT / "apps/coordinator-api/src/coordinator_api/contexts/governance/services/grant_payout.py",
    _REPO_ROOT / "apps/coordinator-api/src/coordinator_api/contexts/market/services/bond_slashing.py",
    _REPO_ROOT / "aitbc/market/blockchain_rpc.py",
]


class _RecordingClient:
    """Stands in for AITBCHTTPClient — records (endpoint, params) per GET."""

    payload: Any = {"transactions": [], "raw_window_size": 0, "raw_window_truncated": False}
    get_error: Exception | None = None
    post_result: Any = {"transaction_hash": "0xabc"}
    calls: list[tuple[str, dict | None]] = []
    posts: list[tuple[str, Any]] = []

    def __init__(self, *a: Any, **kw: Any) -> None:
        pass

    def get(self, endpoint: str, params: dict | None = None, **_kw: Any) -> Any:
        type(self).calls.append((endpoint, params))
        if type(self).get_error is not None:
            raise type(self).get_error
        return type(self).payload

    def get_json(self, url: str, params: dict | None = None, **_kw: Any) -> Any:
        return self.get(url, params=params)

    def post(self, url: str, json: Any = None, **_kw: Any) -> Any:
        type(self).posts.append((url, json))
        return type(self).post_result


@pytest.fixture(autouse=True)
def _reset_client_state():
    _RecordingClient.payload = {"transactions": [], "raw_window_size": 0, "raw_window_truncated": False}
    _RecordingClient.get_error = None
    _RecordingClient.post_result = {"transaction_hash": "0xabc"}
    _RecordingClient.calls = []
    _RecordingClient.posts = []
    yield


def _grant_service() -> GrantPayoutService:
    svc = GrantPayoutService.__new__(GrantPayoutService)
    svc.treasury_address = TREASURY
    svc.blockchain_rpc_url = "http://chain.test"
    svc.chain_id = "test-chain"
    return svc


def _bond_service() -> BondSlashingService:
    svc = BondSlashingService.__new__(BondSlashingService)
    svc.slash_authority = SIGNER
    svc.blockchain_rpc_url = "http://chain.test"
    svc.chain_id = "test-chain"
    return svc


def _patch_grant_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "coordinator_api.contexts.governance.services.grant_payout.AITBCHTTPClient",
        _RecordingClient,
    )


def _patch_bond_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient",
        _RecordingClient,
    )


def _mempool(txs: list[dict], *, raw_window_truncated: bool = False) -> dict:
    """A node mempool answer. Default is the modern complete-window shape:
    raw_window_truncated=False is the only post-#4553 completeness proof
    (#4562) — answers lacking the metadata read as unclassifiable."""
    return {
        "success": True,
        "transactions": txs,
        "count": len(txs),
        "raw_window_size": len(txs),
        "raw_window_truncated": raw_window_truncated,
    }


# --- grant probes -----------------------------------------------------------------


def test_grant_pending_transfer_probe_hits_rpc_mempool_sender_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_grant_client(monkeypatch)
    svc = _grant_service()
    state, _ = svc._pending_transfer_probe(recipient="0xr", units=1, milestone_id="m")
    assert state == "absent"
    endpoint, params = _RecordingClient.calls[-1]
    assert endpoint == "http://chain.test/rpc/mempool"
    assert params["sender"] == TREASURY
    assert params["chain_id"] == "test-chain"
    assert params["limit"] == 100


def test_grant_pending_transfer_probe_full_window_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page that fills the limit cannot prove absence — 'absent' would
    release the reservation and a re-disburse would pay twice."""
    _patch_grant_client(monkeypatch)
    _RecordingClient.payload = _mempool([{"type": "OTHER"}] * 100, raw_window_truncated=True)
    svc = _grant_service()
    state, _ = svc._pending_transfer_probe(recipient="0xr", units=1, milestone_id="m")
    assert state == "unknown"


def test_grant_pending_transfer_probe_shrunk_truncated_window_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#4562 validator regression shape: the node slices before evicting
    sealed entries, so a raw window truncated at the cap can answer a SHORT
    post-eviction page. The old len>=cap check read that as complete and
    'absent' would release the reservation into a double payment."""
    _patch_grant_client(monkeypatch)
    payload = _mempool([{"type": "OTHER"}] * 3, raw_window_truncated=True)
    payload["raw_window_size"] = 100
    _RecordingClient.payload = payload
    svc = _grant_service()
    state, _ = svc._pending_transfer_probe(recipient="0xr", units=1, milestone_id="m")
    assert state == "unknown"


def test_grant_pending_transfer_probe_missing_metadata_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#4562: a node predating the completeness metadata can never prove
    mempool absence for money purposes."""
    _patch_grant_client(monkeypatch)
    _RecordingClient.payload = {"success": True, "transactions": [], "count": 0}
    svc = _grant_service()
    state, _ = svc._pending_transfer_probe(recipient="0xr", units=1, milestone_id="m")
    assert state == "unknown"


def test_grant_pending_mempool_nonce_hits_rpc_mempool_sender_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_grant_client(monkeypatch)
    svc = _grant_service()
    _RecordingClient.payload = _mempool([{"from": TREASURY, "nonce": 4}])
    assert svc._pending_mempool_nonce(TREASURY) == 5
    endpoint, params = _RecordingClient.calls[-1]
    assert endpoint == "http://chain.test/rpc/mempool"
    assert params["sender"] == TREASURY


def test_grant_pending_mempool_nonce_full_window_degrades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_grant_client(monkeypatch)
    _RecordingClient.payload = _mempool([{"from": TREASURY, "nonce": n} for n in range(100)], raw_window_truncated=True)
    svc = _grant_service()
    assert svc._pending_mempool_nonce(TREASURY) is None


@pytest.mark.asyncio
async def test_grant_submit_200_without_hash_is_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 200 carrying no tx hash is post-send ambiguity, not a definite
    failure — it must route through reconcile, never release the hold."""
    _patch_grant_client(monkeypatch)
    _RecordingClient.post_result = {"success": True}
    svc = _grant_service()
    with pytest.raises(GrantPayoutAmbiguousSubmit):
        await svc._submit_tx({"nonce": 0}, "sig")


# --- bond-slash probes -------------------------------------------------------------


def test_bond_nonce_probe_hits_rpc_mempool_sender_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_bond_client(monkeypatch)
    svc = _bond_service()
    _RecordingClient.payload = _mempool([{"from": SIGNER, "nonce": 6}])
    assert svc._pending_mempool_nonce(SIGNER) == 7
    endpoint, params = _RecordingClient.calls[-1]
    assert endpoint == "http://chain.test/rpc/mempool"
    assert params["sender"] == SIGNER


def test_bond_nonce_probe_full_window_degrades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_bond_client(monkeypatch)
    _RecordingClient.payload = _mempool([{"from": SIGNER, "nonce": 1}] * 100, raw_window_truncated=True)
    svc = _bond_service()
    assert svc._pending_mempool_nonce(SIGNER) is None


def _slash_row(**kw: Any) -> Any:
    base = {"id": "ps-1", "bond_id": "bond-1", "slash_amount_units": None}
    base.update(kw)
    return SimpleNamespace(**base)


def test_bond_pending_slash_probe_hits_rpc_mempool_sender_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_bond_client(monkeypatch)
    svc = _bond_service()
    _RecordingClient.payload = _mempool([{"type": "BOND_SLASH", "from": SIGNER, "payload": {"pending_id": "other"}}])
    assert svc._mempool_shows_pending_slash(_slash_row()) is False
    endpoint, params = _RecordingClient.calls[-1]
    assert endpoint == "http://chain.test/rpc/mempool"
    assert params["sender"] == SIGNER


def test_bond_pending_slash_probe_full_window_is_unknown_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail-closed: a full window cannot rule this row's tx out — stay
    executing rather than resubmit."""
    _patch_bond_client(monkeypatch)
    _RecordingClient.payload = _mempool([{"type": "OTHER"}] * 100, raw_window_truncated=True)
    svc = _bond_service()
    assert svc._mempool_shows_pending_slash(_slash_row()) is True


def test_bond_pending_slash_probe_non_list_transactions_is_unknown_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_bond_client(monkeypatch)
    _RecordingClient.payload = {"success": True, "transactions": {"not": "a list"}}
    svc = _bond_service()
    assert svc._mempool_shows_pending_slash(_slash_row()) is True


# --- static guard: no bare /mempool probe paths remain -----------------------------


def test_no_bare_mempool_probe_paths() -> None:
    """The node mounts the mempool route only under /rpc (and /v1); any
    ``<base>/mempool`` literal in a probe file is a silent 404."""
    bare = re.compile(r"(?<!/rpc)/mempool")
    offenders = []
    for path in _PROBE_FILES:
        src = path.read_text()
        for i, line in enumerate(src.splitlines(), 1):
            if bare.search(line) and "/rpc/mempool" not in line:
                offenders.append(f"{path.name}:{i}: {line.strip()}")
    assert not offenders, "bare /mempool probe paths remain:\n" + "\n".join(offenders)
