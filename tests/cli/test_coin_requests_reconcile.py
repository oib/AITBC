"""Reconciling the coin-request database against the chain (V23-66).

A coin request records its `transaction_hash` in a database the chain knows nothing about. The
two can disagree — the hub's chain was reset on 2026-08-15 and every hash recorded before it
now points at a transaction that does not exist — and nothing detects that on its own. The
database goes on claiming a payout that happened on a chain nobody has any more.

`reconcile` reports the disagreements. `reopen` clears one hash so the request can be paid
again, which is the operation that can pay twice: that hash is the only thing standing between
a request and a second payout, both here and at `/execute`. So the tests that matter here are
the refusals — reopen must not act on a request the chain still has, and must not act when the
chain cannot be reached to say either way. An unreachable node looks exactly like a missing
transaction if you are not careful, and treating the two alike would invite someone to reissue
a payout that was made perfectly well.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import requests
from click.testing import CliRunner

pytest.importorskip("click")

from aitbc.db import agent_db  # noqa: E402
from aitbc.models import CoinRequest, CoinRequestStatus  # noqa: E402
from aitbc_cli.commands.coin_requests import coin_requests  # noqa: E402
from aitbc_cli.utils.error_handling import CLIError  # noqa: E402

PAID_HASH = "0x" + "2d" * 32
LOST_HASH = "0x" + "ab" * 32
RPC = "http://chain.test"


class _Response:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        self.text = "" if status_code == 200 else "not found"

    def json(self):
        # A sealed payout: confirmed with a block height — the tri-state
        # check counts it as paid.
        return {"status": "confirmed", "block_height": 7}


@pytest.fixture
def chain(monkeypatch):
    """A chain that has PAID_HASH and nothing else, unless a test says otherwise."""
    state = {"known": {PAID_HASH}, "error": None, "params": []}

    def _get(url: str, params=None, timeout: int = 10):
        if state["error"]:
            raise state["error"]
        state["params"].append(params)
        return _Response(200 if url.rsplit("/", 1)[-1] in state["known"] else 404)

    monkeypatch.setattr("aitbc_cli.commands.coin_requests.requests.get", _get)
    return state


@pytest.fixture
def db(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "coin_requests.db"))
    monkeypatch.setattr(agent_db, "_engine", None)
    monkeypatch.setattr(agent_db, "_SessionLocal", None)
    agent_db.init_db()

    now = datetime.now(UTC).replace(tzinfo=None)
    with agent_db.get_db_session() as session:
        for request_id, tx_hash in (("req-paid", PAID_HASH), ("req-lost", LOST_HASH)):
            session.add(
                CoinRequest(
                    id=request_id,
                    sender="agent-alpha",
                    recipient="hub-coordinator",
                    amount=100,
                    wallet_address="0xe0383C465aF763F2489B61Ec169bB06E485DAB95",
                    status=CoinRequestStatus.APPROVED,
                    approval_mode="manual",
                    approved_by="cli",
                    created_at=now,
                    expires_at=now + timedelta(days=1),
                    transaction_hash=tx_hash,
                )
            )
    yield
    agent_db._engine = None
    agent_db._SessionLocal = None


def _run(*args):
    return CliRunner().invoke(coin_requests, list(args), catch_exceptions=False)


def _hash_of(request_id: str) -> str | None:
    with agent_db.get_db_session() as session:
        found = session.query(CoinRequest).filter(CoinRequest.id == request_id).first()
        return None if found is None else found.transaction_hash


# --- reconcile --------------------------------------------------------------------------


def test_reconcile_names_the_request_the_chain_has_never_heard_of(db, chain) -> None:
    result = _run("reconcile", "--rpc-url", RPC)

    assert "req-lost" in result.output
    assert LOST_HASH in result.output
    assert "req-paid" not in result.output
    assert "1 checked" not in result.output and "2 checked" in result.output
    assert "1 not on chain" in result.output


def test_reconcile_changes_nothing_without_annotate(db, chain) -> None:
    """Read-only by default: the report is safe to run on a schedule."""
    _run("reconcile", "--rpc-url", RPC)

    assert _hash_of("req-lost") == LOST_HASH


def test_annotate_records_the_discrepancy_but_still_does_not_clear_it(db, chain) -> None:
    """Clearing is `reopen`'s job. Annotating a whole database must not make anything payable."""
    _run("reconcile", "--rpc-url", RPC, "--annotate")

    with agent_db.get_db_session() as session:
        lost = session.query(CoinRequest).filter(CoinRequest.id == "req-lost").first()
        assert "not settled on chain" in (lost.audit_log or "")
        assert lost.transaction_hash == LOST_HASH


def test_an_unreachable_chain_is_counted_apart_from_a_missing_transaction(db, chain) -> None:
    chain["error"] = requests.exceptions.ConnectionError("connection refused")

    result = _run("reconcile", "--rpc-url", RPC)

    assert "2 unverifiable" in result.output
    assert "0 not on chain" in result.output


def test_a_request_stranded_mid_execution_is_reported_not_checked(db, chain) -> None:
    """`claiming:` is the execute claim marker, not a hash — asking the chain for it is noise."""
    with agent_db.get_db_session() as session:
        stranded = session.query(CoinRequest).filter(CoinRequest.id == "req-lost").first()
        stranded.transaction_hash = "claiming:2026-08-15T11:12:00+00:00"

    result = _run("reconcile", "--rpc-url", RPC)

    assert "stranded mid-execution" in result.output
    assert "1 checked" in result.output


def test_the_node_is_left_to_say_which_chain_it_serves(db, chain) -> None:
    """No client-side guess at `chain_id`, because a wrong guess 404s every hash.

    That reads as "not one of these payouts happened", which is the state that invites
    reopening requests that were paid. The hub serves `ait-testchain.local` while
    `CHAIN_ID` defaults to `ait-hub`, so the guess is wrong exactly where it is load-bearing.
    """
    _run("reconcile", "--rpc-url", RPC)

    assert chain["params"] == [None, None]


def test_an_explicit_chain_id_is_passed_through(db, chain) -> None:
    """Still available for a node serving several islands — but only when asked for."""
    _run("reconcile", "--rpc-url", RPC, "--chain-id", "ait-island-2")

    assert chain["params"] == [{"chain_id": "ait-island-2"}] * 2


# --- reopen, which is the one that can pay twice ----------------------------------------


def test_reopen_clears_a_hash_the_chain_does_not_have(db, chain) -> None:
    result = _run("reopen", "--request-id", "req-lost", "--rpc-url", RPC)

    assert "Reopened" in result.output
    assert _hash_of("req-lost") is None


def test_reopen_refuses_a_request_the_chain_still_has(db, chain) -> None:
    """The whole point. This hash is what stops `/execute` paying a second time."""
    with pytest.raises(CLIError, match="Refusing to reopen"):
        _run("reopen", "--request-id", "req-paid", "--rpc-url", RPC)

    assert _hash_of("req-paid") == PAID_HASH


def test_reopen_refuses_when_the_chain_cannot_be_reached(db, chain) -> None:
    """An unreachable node must not read as a missing transaction."""
    chain["error"] = requests.exceptions.ConnectionError("connection refused")

    with pytest.raises(CLIError, match="could not confirm"):
        _run("reopen", "--request-id", "req-lost", "--rpc-url", RPC)

    assert _hash_of("req-lost") == LOST_HASH


def test_force_overrides_the_refusal_and_says_so(db, chain) -> None:
    result = _run("reopen", "--request-id", "req-paid", "--rpc-url", RPC, "--force")

    assert "--force given" in result.output
    assert _hash_of("req-paid") is None


def test_reopen_leaves_a_trail(db, chain) -> None:
    _run("reopen", "--request-id", "req-lost", "--rpc-url", RPC)

    with agent_db.get_db_session() as session:
        reopened = session.query(CoinRequest).filter(CoinRequest.id == "req-lost").first()
        assert LOST_HASH in (reopened.audit_log or "")
        assert "Reopened" in (reopened.audit_log or "")


def test_reopening_an_unexecuted_request_is_a_no_op(db, chain) -> None:
    _run("reopen", "--request-id", "req-lost", "--rpc-url", RPC)

    with pytest.raises(CLIError, match="already executable"):
        _run("reopen", "--request-id", "req-lost", "--rpc-url", RPC)


# --- reopen of a claiming: marker (#4389) ---------------------------------------
#
# A claim marker is not a hash: the hub may have signed and submitted a
# payout that never got its hash recorded. Reopen must run the same
# chain/mempool scan the service's claim recovery uses before re-arming
# the request — the old code skipped the check entirely.

GENERATOR = "0xF5A930bBC90c15dB0bbf28f8485D18eEf24c3F43"  # faucet sender
WALLET = "0xe0383C465aF763F2489B61Ec169bB06E485DAB95"  # db fixture recipient
NONCE = 7


def _claim(age_seconds: float, nonce: int | None = NONCE) -> str:
    stamped = (datetime.now(UTC) - timedelta(seconds=age_seconds)).isoformat()
    claim = f"claiming:{stamped}"
    return f"{claim}:nonce={nonce}" if nonce is not None else claim


def _seed_claim(request_id: str, claim: str) -> None:
    with agent_db.get_db_session() as session:
        row = session.query(CoinRequest).filter(CoinRequest.id == request_id).first()
        row.transaction_hash = claim


def _mempool_entry() -> dict:
    """A real /rpc/mempool entry: flat tx body, no tx_hash."""
    return {
        "from": GENERATOR,
        "to": WALLET,
        "amount": 100,
        "fee": 10,
        "nonce": NONCE,
        "type": "TRANSFER",
        "signature": "0xsig",
        "chain_id": "test-chain",
    }


class _FakeTxService:
    genesis_address = GENERATOR
    rpc_url = RPC


@pytest.fixture
def claim_chain(monkeypatch):
    """Point the shared claim scan at a fake faucet service + chain client."""
    state = {"mempool": [], "sealed": [], "error": None}

    class _Client:
        def __init__(self, *_a, **_k) -> None:
            pass

        def get_json(self, path, params=None):
            if state["error"]:
                raise state["error"]
            if path == "/rpc/mempool":
                return {"transactions": list(state["mempool"])}
            if path == "/rpc/transactions":
                return list(state["sealed"])
            return {}

    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", _Client, raising=False)
    monkeypatch.setattr("aitbc.crypto.FaucetTransactionService", _FakeTxService, raising=False)
    return state


def test_reopen_refuses_claim_marker_whose_attempt_is_in_mempool(db, claim_chain) -> None:
    """The claimed nonce+sender+recipient+amount is sitting in the mempool —
    reopening would sign a second payout for the same request."""
    claim_chain["mempool"] = [_mempool_entry()]
    _seed_claim("req-lost", _claim(age_seconds=400))

    with pytest.raises(CLIError, match="Refusing to reopen"):
        _run("reopen", "--request-id", "req-lost", "--rpc-url", RPC)

    assert _hash_of("req-lost") is not None
    assert _hash_of("req-lost").startswith("claiming:")


def test_reopen_force_clears_claim_marker_with_onchain_attempt(db, claim_chain) -> None:
    claim_chain["mempool"] = [_mempool_entry()]
    _seed_claim("req-lost", _claim(age_seconds=400))

    result = _run("reopen", "--request-id", "req-lost", "--rpc-url", RPC, "--force")

    assert "--force given" in result.output
    assert _hash_of("req-lost") is None
    with agent_db.get_db_session() as session:
        row = session.query(CoinRequest).filter(CoinRequest.id == "req-lost").first()
        assert "on-chain attempt" in (row.audit_log or "")


def test_reopen_refuses_claim_marker_when_chain_cannot_be_reached(db, claim_chain) -> None:
    """An unreachable node must not read as 'the attempt never landed'."""
    claim_chain["error"] = RuntimeError("connection refused")
    _seed_claim("req-lost", _claim(age_seconds=400))

    with pytest.raises(CLIError, match="could not confirm"):
        _run("reopen", "--request-id", "req-lost", "--rpc-url", RPC)

    assert _hash_of("req-lost").startswith("claiming:")


def test_reopen_refuses_a_live_claim_marker(db, claim_chain) -> None:
    """A fresh claim may belong to an execute attempt still in flight."""
    _seed_claim("req-lost", _claim(age_seconds=10))

    with pytest.raises(CLIError, match="still live"):
        _run("reopen", "--request-id", "req-lost", "--rpc-url", RPC)

    assert _hash_of("req-lost").startswith("claiming:")


def test_reopen_clears_a_stale_claim_marker_with_empty_chain(db, claim_chain) -> None:
    _seed_claim("req-lost", _claim(age_seconds=400))

    result = _run("reopen", "--request-id", "req-lost", "--rpc-url", RPC)

    assert "Reopened" in result.output
    assert _hash_of("req-lost") is None
    with agent_db.get_db_session() as session:
        row = session.query(CoinRequest).filter(CoinRequest.id == "req-lost").first()
        assert "stale claim marker" in (row.audit_log or "")


def test_reopen_clears_a_stale_bare_claim_marker(db, claim_chain) -> None:
    """A bare claim was written before signing finished — nothing was ever
    submitted, so a stale one is safe to clear without a chain scan."""
    _seed_claim("req-lost", _claim(age_seconds=400, nonce=None))

    result = _run("reopen", "--request-id", "req-lost", "--rpc-url", RPC)

    assert "Reopened" in result.output
    assert _hash_of("req-lost") is None


def test_reopen_refuses_a_live_bare_claim_marker(db, claim_chain) -> None:
    _seed_claim("req-lost", _claim(age_seconds=10, nonce=None))

    with pytest.raises(CLIError, match="still live"):
        _run("reopen", "--request-id", "req-lost", "--rpc-url", RPC)

    assert _hash_of("req-lost").startswith("claiming:")


def test_created_at_default_is_naive_utc() -> None:
    """SHARED-MODELS-UTCNOW-1 (#1443): the default must stay naive-UTC (the
    expiry queries rely on naive string ordering) but must not use the
    deprecated datetime.utcnow."""
    default = CoinRequest.created_at.default
    fn = getattr(default, "arg", default)
    # SQLAlchemy wraps zero-arg callables in a ctx-accepting shim; unwrap to
    # the original callable before invoking it directly.
    fn = getattr(fn, "__wrapped__", fn)
    assert callable(fn)
    value = fn()
    assert value.tzinfo is None
    assert abs((datetime.now(UTC).replace(tzinfo=None) - value).total_seconds()) < 5
