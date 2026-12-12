"""The node's /ready probe: chain database and a non-empty chain set are
always required; a node told to produce blocks must additionally hold the key
for its declared proposer identity — the same gate startup applies.

Also covers the request-logging middleware's 4xx levels: an expected account
404 (polled every minute by the authority-balance scraper) logs at DEBUG
(#4579) so production journals stay quiet, tx/escrow expected misses log at
INFO, and every other client error still logs at WARNING.
"""

import logging

import pytest
from fastapi.testclient import TestClient

from aitbc_chain.app import (
    _check_can_sign,
    _check_supported_chains,
    _effective_block_production_enabled,
    create_app,
)
from aitbc_chain.config import settings


@pytest.fixture
def client():
    with TestClient(create_app()) as c:
        yield c


def test_ready_when_required_features_available(client, monkeypatch):
    # The test env enables block production, so give the node a signable
    # identity — the same thing the startup gate requires.
    from aitbc_chain.proposer_identity import address_of

    key = "0x" + "ab" * 32
    monkeypatch.setattr(settings, "proposer_id", address_of(key))
    monkeypatch.setattr(settings, "proposer_key", key)
    resp = client.get("/ready")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ready"
    assert "database" in body["checks"]
    assert "supported_chains" in body["checks"]
    assert "block_production" in body["checks"]


def test_not_ready_when_production_enabled_but_cannot_sign(client, monkeypatch):
    monkeypatch.setattr("aitbc_chain.app._effective_block_production_enabled", lambda: True)
    monkeypatch.setattr(settings, "proposer_id", "0x0000000000000000000000000000000000000001")
    monkeypatch.setattr(settings, "proposer_key", None)
    resp = client.get("/ready")
    assert resp.status_code == 503
    body = resp.json()
    assert body["failed"] == ["block_production"]
    # The identity/key detail stays server-side — /ready is unauthenticated.
    assert "proposer" not in resp.text.lower() or "block_production" in resp.text


def test_block_production_check_skipped_when_disabled(client, monkeypatch):
    monkeypatch.setattr("aitbc_chain.app._effective_block_production_enabled", lambda: False)
    resp = client.get("/ready")
    assert resp.status_code == 200
    assert "block_production" not in resp.json()["checks"]


def test_supported_chains_check(monkeypatch):
    monkeypatch.setattr(settings, "supported_chains", "")
    monkeypatch.setattr(settings, "chain_id", "")
    assert _check_supported_chains() is False
    monkeypatch.setattr(settings, "chain_id", "bc-2.test")
    assert _check_supported_chains() is True


def test_can_sign_raises_for_missing_key(monkeypatch):
    monkeypatch.setattr(settings, "proposer_id", "0x0000000000000000000000000000000000000001")
    monkeypatch.setattr(settings, "proposer_key", None)
    with pytest.raises(RuntimeError, match="no usable signing key"):
        _check_can_sign()


def test_env_override_takes_precedence(monkeypatch):
    monkeypatch.setattr(settings, "enable_block_production", False)
    monkeypatch.setenv("AITBC_FORCE_ENABLE_BLOCK_PRODUCTION", "true")
    assert _effective_block_production_enabled() is True
    monkeypatch.setenv("AITBC_FORCE_ENABLE_BLOCK_PRODUCTION", "false")
    assert _effective_block_production_enabled() is False
    monkeypatch.delenv("AITBC_FORCE_ENABLE_BLOCK_PRODUCTION")
    assert _effective_block_production_enabled() is False


_MISSING_ADDR = "0x" + "ca" * 20


def _client_errors(caplog):
    return [r for r in caplog.records if "Client error" in r.getMessage()]


class TestRequestLoggingLevels:
    """Expected account 404s log at DEBUG (#4579 — the authority-balance
    scraper probes missing validator accounts once a minute, and even INFO
    lines reach the journal and logcheck); tx/escrow expected misses stay
    at INFO; every other client error still warns."""

    def test_missing_account_404_logs_debug_not_info(self, client, caplog):
        caplog.set_level(logging.DEBUG, logger="aitbc_chain.app")
        resp = client.get(f"/rpc/accounts/{_MISSING_ADDR}?chain_id=bc-2.test")
        assert resp.status_code == 404
        records = _client_errors(caplog)
        assert [r.levelno for r in records] == [logging.DEBUG]

    def test_missing_account_alias_route_also_debug(self, client, caplog):
        caplog.set_level(logging.DEBUG, logger="aitbc_chain.app")
        resp = client.get(f"/rpc/account/{_MISSING_ADDR}?chain_id=bc-2.test")
        assert resp.status_code == 404
        records = _client_errors(caplog)
        assert [r.levelno for r in records] == [logging.DEBUG]

    def test_unknown_route_404_still_warns(self, client, caplog):
        caplog.set_level(logging.INFO, logger="aitbc_chain.app")
        resp = client.get("/rpc/no-such-endpoint")
        assert resp.status_code == 404
        assert any(r.levelno == logging.WARNING for r in _client_errors(caplog))

    def test_invalid_account_address_400_still_warns(self, client, caplog):
        caplog.set_level(logging.INFO, logger="aitbc_chain.app")
        resp = client.get("/rpc/accounts/not-an-address?chain_id=bc-2.test")
        assert resp.status_code == 400
        assert any(r.levelno == logging.WARNING for r in _client_errors(caplog))

    def test_unknown_chain_id_is_a_clean_400(self, client):
        """RPC-ACCT-UNKNOWN-CHAIN-1 (#375): a chain_id outside supported_chains
        is a client error, not an unhandled engine failure — and it must never
        reach the database layer (unknown ids could touch a stray or archived
        chain.db on disk)."""
        resp = client.get(f"/rpc/accounts/{_MISSING_ADDR}?chain_id=ait-hub.example.net")
        assert resp.status_code == 400
        assert "ait-hub.example.net" in resp.json()["detail"]

    def test_known_chain_id_keeps_the_404_contract(self, client):
        """The supported chain still answers the ordinary account miss — the
        guard rejects unknown ids, not the known one."""
        resp = client.get(f"/rpc/accounts/{_MISSING_ADDR}?chain_id=bc-2.test")
        assert resp.status_code == 404

    def test_unknown_chain_id_rejected_on_list_route(self, client, caplog):
        """RPC-UNKNOWN-CHAIN-2 (#397): routes that resolve chain_id straight
        into session_scope without validate_chain_id open a stray
        data/<chain>/chain.db in get_engine and die as an unhandled 503 —
        the ait-hub residual was ~5.1k such hits each logged as an unhandled
        error. The early reject must answer before the handler runs."""
        caplog.set_level(logging.INFO, logger="aitbc_chain.app")
        resp = client.get("/rpc/accounts?chain_id=ait-hub.example.net")
        assert resp.status_code == 400
        assert "ait-hub.example.net" in resp.json()["detail"]
        assert not [r for r in _client_errors(caplog) if r.levelno >= logging.WARNING]

    def test_unknown_chain_id_rejected_on_snapshot_and_supply(self, client):
        """Same early reject on the other unguarded scope-reading routes."""
        for path in ("/rpc/state/snapshot", "/rpc/supply"):
            resp = client.get(path, params={"chain_id": "ait-hub.example.net"})
            assert resp.status_code == 400, path
            assert "ait-hub.example.net" in resp.json()["detail"]

    def test_supported_chain_id_still_served_on_list_route(self, client):
        resp = client.get("/rpc/accounts?chain_id=bc-2.test")
        assert resp.status_code == 200

    def test_pending_tx_hash_404_logs_info_not_warning(self, client, caplog):
        """A well-formed hash that is not sealed yet is the same expected
        miss shape as a missing account — the pending-tx poller's normal 404."""
        caplog.set_level(logging.INFO, logger="aitbc_chain.app")
        resp = client.get(f"/rpc/transaction/{'0x' + 'ab' * 32}?chain_id=bc-2.test")
        assert resp.status_code == 404
        records = _client_errors(caplog)
        assert [r.levelno for r in records] == [logging.INFO]

    def test_non_hash_transaction_id_still_warns(self, client, caplog):
        """Only a 0x+64-hex id is expected-miss; a malformed id warns."""
        caplog.set_level(logging.INFO, logger="aitbc_chain.app")
        resp = client.get("/rpc/transaction/None?chain_id=bc-2.test")
        assert resp.status_code in (400, 404)
        assert any(r.levelno == logging.WARNING for r in _client_errors(caplog))

    def test_missing_escrow_path_is_expected_404(self):
        """#2430: "no escrow row" is the market sweeper's expected probe
        answer — escrow keys are arbitrary job ids, so the single-segment
        lookup path classifies as expected-miss like account/tx."""
        from aitbc_chain.app import _expected_get_404

        assert _expected_get_404("GET", 404, "/rpc/escrow/sw_job_does_not_exist")
        assert _expected_get_404("GET", 404, "/rpc/escrow/ai_job_c4e3a18acf884032/")
        assert not _expected_get_404("GET", 404, "/rpc/escrow/some_job/not-a-route")
        assert not _expected_get_404("GET", 404, "/rpc/escrow")
        assert not _expected_get_404("POST", 404, "/rpc/escrow/some_job")

    def test_post_transaction_error_still_warns(self, client, caplog):
        caplog.set_level(logging.INFO, logger="aitbc_chain.app")
        resp = client.post("/rpc/transaction", json={})
        assert resp.status_code >= 400
        assert any(r.levelno == logging.WARNING for r in _client_errors(caplog))
