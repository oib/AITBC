"""#4412: coin-request reads come from the hub when no local ledger exists.

Coin-request ledgers are per-host sqlite files. On a follower/shop node the
local ``agent_coin_requests.db`` is a stale private copy — ``list``,
``show`` and ``reconcile`` must read the hub's ledger through the new
operator-keyed GET endpoints instead, and ledger *writes* (``approve``,
``reject``, ``reconcile --annotate``) must refuse rather than land in the
private copy.
"""

from __future__ import annotations

import httpx
import pytest
from click.testing import CliRunner

import aitbc_cli.commands.coin_requests as cr

HUB = "https://hub.test/agent"
OPERATOR_KEY = "op-secret-key"


class _Resp:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text

    def json(self):
        return self._payload


@pytest.fixture
def remote_ledger(monkeypatch):
    """No configured local ledger + a hub URL + an operator credential."""
    monkeypatch.setattr("aitbc.db.ledger_is_configured", lambda: False)
    monkeypatch.setenv("HUB_AGENT_URL", HUB)
    monkeypatch.setenv("SECRET_KEY", OPERATOR_KEY)
    monkeypatch.delenv("COORDINATOR_API_KEY", raising=False)
    monkeypatch.delenv("FOLLOWER_API_KEY", raising=False)
    monkeypatch.delenv("AGENT_COORDINATOR_URL", raising=False)
    monkeypatch.delenv("HERMES_COORDINATOR_URL", raising=False)
    calls: list[dict] = []

    def _fake_get(url, params=None, headers=None, timeout=None):
        calls.append({"url": url, "params": params, "headers": headers})
        if url not in _ROUTES:
            return _Resp(404, text="not found")
        return _Resp(200, _ROUTES[url])

    monkeypatch.setattr(httpx, "get", _fake_get)
    return calls


# Route table consulted by _fake_get: collection url -> {"requests": [...]},
# detail url -> the row dict.
_ROUTES: dict = {}


def _seed_routes(monkeypatch, rows=None, show_payload=None):
    base = f"{HUB}/coin-requests"
    _ROUTES.clear()
    _ROUTES[base] = {"requests": rows or [], "count": len(rows or [])}
    if show_payload is not None:
        _ROUTES[f"{base}/req-1"] = show_payload


def _invoke(args, **kwargs):
    return CliRunner().invoke(cr.coin_requests, args, catch_exceptions=True, **kwargs)


def test_list_reads_the_hub_ledger(remote_ledger, monkeypatch):
    _seed_routes(
        monkeypatch,
        rows=[
            {
                "request_id": "req-9",
                "sender": "node2",
                "amount": 3_000_000,
                "status": "approved",
                "created_at": "2026-12-07T10:00:00",
            }
        ],
    )
    result = _invoke(["list"])
    assert result.exit_code == 0, result.output
    assert "req-9" in result.output
    assert "node2" in result.output
    call = remote_ledger[0]
    assert call["url"] == f"{HUB}/coin-requests"
    assert call["headers"]["x-api-key"] == OPERATOR_KEY


def test_list_passes_filters_to_the_hub(remote_ledger, monkeypatch):
    _seed_routes(monkeypatch)
    result = _invoke(["list", "--status", "pending", "--sender", "node2"])
    assert result.exit_code == 0, result.output
    assert remote_ledger[0]["params"] == {"status": "pending", "sender": "node2"}


def test_list_never_sends_the_published_follower_key(remote_ledger, monkeypatch):
    """With only FOLLOWER_API_KEY set the read must refuse, not downgrade."""
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("FOLLOWER_API_KEY", "pub-key")
    _seed_routes(monkeypatch)
    result = _invoke(["list"])
    assert result.exit_code != 0
    assert "operator credential" in result.output
    assert remote_ledger == []  # no request left the process


def test_show_reads_one_row_from_the_hub(remote_ledger, monkeypatch):
    _seed_routes(
        monkeypatch,
        show_payload={
            "request_id": "req-1",
            "sender": "node2",
            "recipient": "hub",
            "amount": 3_000_000,
            "wallet_address": "0x" + "ab" * 20,
            "status": "approved",
            "approval_mode": "automatic",
            "approved_by": "coin-request-policy",
            "approved_at": "2026-12-07T09:00:00",
            "rejection_reason": None,
            "created_at": "2026-12-07T08:00:00",
            "expires_at": "2026-12-08T08:00:00",
            "transaction_hash": "0x" + "11" * 32,
            "audit_log": "ok",
        },
    )
    result = _invoke(["show", "--request-id", "req-1"])
    assert result.exit_code == 0, result.output
    assert "req-1" in result.output
    assert "0x" + "11" * 32 in result.output
    assert remote_ledger[0]["url"] == f"{HUB}/coin-requests/req-1"


def test_show_404_aborts(remote_ledger, monkeypatch):
    _seed_routes(monkeypatch)
    result = _invoke(["show", "--request-id", "req-missing"])
    assert result.exit_code != 0
    assert "not found" in result.output.lower()


def test_reconcile_remote_is_read_only(remote_ledger, monkeypatch):
    """Remote reconcile sweeps executed_only rows; --annotate must refuse —
    the audit log lives on the hub."""
    _seed_routes(
        monkeypatch,
        rows=[{"request_id": "req-1", "transaction_hash": "0x" + "11" * 32, "amount": 1, "wallet_address": "0x" + "ab" * 20}],
    )
    # Point the chain probe at a dead URL so the sweep reports unverifiable,
    # not missing — we only pin the fetch + annotate refusal here.
    result = _invoke(["reconcile", "--rpc-url", "http://127.0.0.1:1", "--annotate"])
    assert result.exit_code != 0
    assert "annotate" in result.output.lower() or "ledger" in result.output.lower()
    assert remote_ledger == []  # refused before any fetch


def test_reconcile_remote_fetches_executed_rows(remote_ledger, monkeypatch):
    _seed_routes(
        monkeypatch,
        rows=[{"request_id": "req-1", "transaction_hash": "0x" + "11" * 32, "amount": 1, "wallet_address": "0x" + "ab" * 20}],
    )
    result = _invoke(["reconcile", "--rpc-url", "http://127.0.0.1:1"])
    assert result.exit_code == 0, result.output
    call = remote_ledger[0]
    assert call["url"] == f"{HUB}/coin-requests"
    assert call["params"]["executed_only"] == "true"
    assert "unverifiable" in result.output


def test_approve_refuses_off_ledger(remote_ledger, monkeypatch):
    result = _invoke(["approve", "--request-id", "req-1"])
    assert result.exit_code != 0
    assert "ledger" in result.output.lower() or "hub" in result.output.lower()


def test_reject_refuses_off_ledger(remote_ledger, monkeypatch):
    result = _invoke(["reject", "--request-id", "req-1", "--reason", "no"])
    assert result.exit_code != 0
    assert "ledger" in result.output.lower() or "hub" in result.output.lower()


def test_local_ledger_env_keeps_sqlite_reads(monkeypatch, tmp_path):
    """A configured ledger path means this host IS the ledger holder —
    reads must not leave the process."""
    monkeypatch.setattr("aitbc.db.ledger_is_configured", lambda: True)
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "local.db"))
    monkeypatch.setenv("SECRET_KEY", OPERATOR_KEY)
    # The engine is a module global — drop any engine built for another path.
    from aitbc.db import agent_db

    monkeypatch.setattr(agent_db, "_engine", None)
    monkeypatch.setattr(agent_db, "_SessionLocal", None)
    hit = []
    monkeypatch.setattr(httpx, "get", lambda *a, **k: hit.append((a, k)) or _Resp(500))
    result = _invoke(["list"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "[]"  # suite default output_format is json
    assert hit == []
