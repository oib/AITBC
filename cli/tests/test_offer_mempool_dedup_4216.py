"""#4216 pins — ``_mempool_has_pending_offer`` reads the sender's own
pending entries and treats a full-window no-match as "cannot tell".

The guard used to scan the global top-100 of ``/rpc/mempool`` (fee-desc):
a low-fee pending offer ranked past the window read as absent and the
publish signed a duplicate. It now asks ``sender=`` (limit 500) and
returns ``None`` — abort/retry — when the listing comes back exactly at
the limit without a match.
"""

from __future__ import annotations

import pytest

from aitbc_cli.commands.market import offers as offers_mod

WALLET = "0xProviderWallet0000000000000000000000000001"
SVC = "llm"
MODEL = "test-model"
GPU = "gpu-uuid-1"


def _offer_tx(**over) -> dict:
    tx = {
        "from": WALLET,
        "type": "GPU_MARKET",
        "tx_hash": "0xpending",
        "payload": {"action": "software_offer", "service_type": SVC, "model": MODEL, "gpu_uuid": GPU},
    }
    tx.update(over)
    return tx


class _Client:
    """AITBCHTTPClient stand-in recording the endpoint it was asked for."""

    body: dict = {}
    seen_endpoints: list[str] = []

    def __init__(self, *a, **kw):
        pass

    def get(self, endpoint, **kw):
        type(self).seen_endpoints.append(endpoint)
        return type(self).body


@pytest.fixture
def client(monkeypatch):
    _Client.body = {"success": True, "transactions": [], "count": 0}
    _Client.seen_endpoints = []
    monkeypatch.setattr(offers_mod, "AITBCHTTPClient", _Client)
    return _Client


def _probe():
    return offers_mod._mempool_has_pending_offer("http://hub.test", WALLET, SVC, MODEL, GPU)


def test_pending_match_returns_true(client):
    client.body = {"success": True, "transactions": [_offer_tx()], "count": 1}
    assert _probe() is True


def test_no_match_below_limit_returns_false(client):
    client.body = {
        "success": True,
        "transactions": [{"from": "0xother", "type": "GPU_MARKET", "payload": {}}],
        "count": 1,
    }
    assert _probe() is False


def test_full_window_without_match_returns_none(client):
    """Exactly-at-limit with no match: a duplicate may sit beyond the
    window — the caller must abort/retry, not publish."""
    txs = [{"from": f"0xother{i}", "type": "TRANSFER", "payload": {}} for i in range(offers_mod._OFFER_MEMPOOL_LIMIT)]
    client.body = {"success": True, "transactions": txs, "count": len(txs)}
    assert _probe() is None


def test_probe_is_sender_scoped_at_max_limit(client):
    _probe()
    endpoint = client.seen_endpoints[0]
    assert f"sender={WALLET}" in endpoint
    assert f"limit={offers_mod._OFFER_MEMPOOL_LIMIT}" in endpoint
    assert offers_mod._OFFER_MEMPOOL_LIMIT == 500


def test_probe_failure_stays_fail_open(client, monkeypatch):
    """A probe error keeps the historical best-effort False — the window,
    not the network, was the audited hole."""

    class _Boom(_Client):
        def get(self, endpoint, **kw):
            raise offers_mod.NetworkError("down")

    monkeypatch.setattr(offers_mod, "AITBCHTTPClient", _Boom)
    assert _probe() is False
